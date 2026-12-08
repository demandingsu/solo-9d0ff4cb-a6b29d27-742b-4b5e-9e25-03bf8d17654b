"""试釉排窑核心：合法窑配置枚举 + 0-1 整数规划（SciPy/HiGHS 精确求解）。

领域规则
--------
* 最多 6 种釉，每种釉有非负的余片数 ``remaining``。
* 每个对照是一对无向釉色 ``(a, b)``；只有同一窑、同一区、且两片都完好，
  才算完成对照（完好性在出窑登记阶段由实报数据判定，本模块只做排窑）。
* 每窑分 A(1)、B(2) 两区，每区最多 3 片；同一种釉每窑最多 1 片
  => 同一窑的两个区在釉色集合上必须不相交。
* 一个含 k 种釉的区可同时覆盖其中所有被要求的釉对（k=2 覆盖 1 对，
  k=3 最多覆盖 3 对，三角形可一窑凑齐 3 个对照）。
* 每种釉在所选窑配置中的用量之和不得超过其余片数。

优化模型（规模：釉 <= 6，釉对 M <= 15，窑配置 K <= 约 150）
-----------------------------------------------------------
先枚举所有合法“窑配置” ``k``（一个有用区，或两个釉色不相交的区），
设二元变量 ``x_k`` 表示是否开这一窑；再设 ``y_e`` 表示釉对 e 是否被覆盖。

* 覆盖联动：对每个釉对 e，``Σ_k A[e,k] x_k >= y_e``（A[e,k]=1 表示配置 k
  的某个区把 e 的两种釉放在同区）。
* 余量约束：对每种釉 v，``Σ_k U[v,k] x_k <= stock_v``。
* 第一阶段最大化 ``Σ y_e``（余料不足时得到最大可凑齐对照数 C*）；
* 第二阶段在 ``Σ y_e >= C*`` 下最小化 ``Σ x_k``，即覆盖数最多前提下
  窑次最少。C* == M 即为完整方案，否则 status=partial 并给出尚缺对照。

求解器为 SciPy 自带的 HiGHS（``scipy.optimize.milp``），结果是全局最优。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Iterable, Optional

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Zone:
    """一个区的放片名单（釉色编码按输入顺序排列，长度 2~3）。"""

    codes: tuple[str, ...]
    mask: int  # 该区能覆盖的“待对照釉对”位掩码
    usage: tuple[int, ...]  # 对每种釉的用量（0/1），下标对应 glaze 列表


@dataclass(frozen=True)
class KilnOption:
    """一窑的完整配置：zone_a 必有；zone_b 为 None 表示另一区空。"""

    zone_a: Zone
    zone_b: Optional[Zone]
    mask: int
    usage: tuple[int, ...]


@dataclass
class GlazeInput:
    code: str
    remaining: int
    name: str = ""


@dataclass
class SolveResult:
    status: str  # "complete"（全部对照可排）或 "partial"（余料不足，尽力方案）
    options: list[KilnOption]
    covered_mask: int
    all_mask: int
    usage: tuple[int, ...]
    missing: list[int]
    reasons: dict[int, str] = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)
    stock: tuple[int, ...] = ()
    optimizer: str = "scipy-highs-milp"

    @property
    def kiln_count(self) -> int:
        return len(self.options)


# ---------------------------------------------------------------------------
# 输入规范化
# ---------------------------------------------------------------------------


def normalize_pairs(pairs: Iterable[Iterable[object]]) -> list[tuple[str, str]]:
    """把釉对规范化为去重后的无向对（按编码字典序排序，顺序稳定）。"""
    edges: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in pairs:
        if raw is None:
            continue
        try:
            a_raw, b_raw = raw[0], raw[1]  # type: ignore[index]
        except (TypeError, IndexError) as exc:
            raise ValueError(f"釉对格式无效：{raw!r}，应为 [釉色A, 釉色B]") from exc
        a = str(a_raw).strip()
        b = str(b_raw).strip()
        if not a or not b:
            raise ValueError("釉对中的釉色编码不能为空")
        if a == b:
            raise ValueError(f"对照釉对必须是两种不同的釉，收到重复釉色：{a}")
        key = (a, b) if a < b else (b, a)
        if key not in seen:
            seen.add(key)
            edges.append(key)
    return edges


# ---------------------------------------------------------------------------
# 候选枚举
# ---------------------------------------------------------------------------


def build_options(
    codes: list[str], edges: list[tuple[str, str]]
) -> list[KilnOption]:
    """枚举全部合法窑配置（每配置已满足两区/三片/同釉每窑一片约束）。"""
    n = len(codes)
    index = {code: i for i, code in enumerate(codes)}
    edge_endpoints = [(index[a], index[b]) for a, b in edges]

    zones: list[Zone] = []
    for size in (2, 3):
        for combo in combinations(range(n), size):
            combo_set = set(combo)
            mask = 0
            for ei, (ia, ib) in enumerate(edge_endpoints):
                if ia in combo_set and ib in combo_set:
                    mask |= 1 << ei
            if mask == 0:
                # 区内没有任何被要求的对照：放这片料只会浪费余片。
                continue
            usage = tuple(1 if i in combo_set else 0 for i in range(n))
            zones.append(Zone(tuple(codes[i] for i in combo), mask, usage))

    options: list[KilnOption] = [
        KilnOption(zone, None, zone.mask, zone.usage) for zone in zones
    ]
    for i in range(len(zones)):
        for j in range(i + 1, len(zones)):
            z1, z2 = zones[i], zones[j]
            # 同一种釉每窑最多一片 => 两区釉色必须不相交。
            if any(u1 and u2 for u1, u2 in zip(z1.usage, z2.usage)):
                continue
            # A/B 标签固定按名单字典序，保证输出确定。
            if z1.codes <= z2.codes:
                za, zb = z1, z2
            else:
                za, zb = z2, z1
            usage = tuple(a + b for a, b in zip(za.usage, zb.usage))
            options.append(KilnOption(za, zb, za.mask | zb.mask, usage))
    return options


# ---------------------------------------------------------------------------
# MILP 求解
# ---------------------------------------------------------------------------


def _run_milp(
    codes: list[str],
    edges: list[tuple[str, str]],
    stock: tuple[int, ...],
    options: list[KilnOption],
) -> tuple[list[KilnOption], int, int, tuple[int, ...]]:
    """两阶段 0-1 规划，返回 (选中配置, 最大覆盖数 C*, 覆盖掩码, 各釉用量)。"""
    n = len(codes)
    m = len(edges)
    k = len(options)
    if m == 0:
        return [], 0, 0, tuple(0 for _ in range(n))

    cover = np.zeros((m, k), dtype=float)   # A[e, config]
    usage_mat = np.zeros((n, k), dtype=float)  # U[v, config]
    for ki, opt in enumerate(options):
        for e in range(m):
            if opt.mask & (1 << e):
                cover[e, ki] = 1.0
        for v in range(n):
            usage_mat[v, ki] = float(opt.usage[v])

    # 变量顺序：前 K 个 x_k（窑配置），后 M 个 y_e（釉对是否覆盖），均为 0/1。
    integrality = np.ones(k + m, dtype=float)
    bounds = Bounds(np.zeros(k + m), np.ones(k + m))

    # 联动约束：A x - y >= 0  =>  0 <= A x - y <= inf
    link = np.hstack([cover, -np.eye(m)])
    link_cons = LinearConstraint(link, np.zeros(m), np.full(m, np.inf))
    # 余量约束：U x <= stock
    stock_matrix = np.hstack([usage_mat, np.zeros((n, m))])
    stock_cons = LinearConstraint(
        stock_matrix, -np.full(n, np.inf), np.asarray(stock, dtype=float)
    )
    base_cons = [link_cons, stock_cons]
    solve_opts = {"time_limit": 30.0, "mip_rel_gap": 0.0}

    # 阶段一：最大化覆盖釉对数（最小化 -Σ y）。
    r1 = milp(
        c=np.concatenate([np.zeros(k), -np.ones(m)]),
        constraints=base_cons,
        integrality=integrality,
        bounds=bounds,
        options=solve_opts,
    )
    if not r1.success or r1.x is None:
        raise RuntimeError(f"排窑优化器（HiGHS）求解失败：{r1.message}")
    c_star = int(round(-float(r1.fun)))

    # 阶段二：覆盖数不少于 C* 时最小化窑次 Σ x。
    min_cover_row = np.concatenate([np.zeros(k), np.ones(m)])
    cover_count_cons = LinearConstraint(
        min_cover_row[None, :], float(c_star), np.inf
    )
    r2 = milp(
        c=np.concatenate([np.ones(k), np.zeros(m)]),
        constraints=base_cons + [cover_count_cons],
        integrality=integrality,
        bounds=bounds,
        options=solve_opts,
    )
    if not r2.success or r2.x is None:
        # 极端情况下第二阶段失败，退回阶段一的解（仍为最优覆盖）。
        x_vec = r1.x[:k]
    else:
        x_vec = r2.x[:k]

    chosen_idx = sorted(ki for ki in range(k) if float(x_vec[ki]) > 0.5)
    chosen = [options[ki] for ki in chosen_idx]
    covered_mask = 0
    used = [0] * n
    for ki in chosen_idx:
        opt = options[ki]
        covered_mask |= opt.mask
        for v in range(n):
            used[v] += opt.usage[v]
    return chosen, c_star, covered_mask, tuple(used)


# ---------------------------------------------------------------------------
# 原因分析与总入口
# ---------------------------------------------------------------------------


def _explain_missing(
    edges: list[tuple[str, str]],
    codes: list[str],
    stock: tuple[int, ...],
    missing: list[int],
) -> dict[int, str]:
    reasons: dict[int, str] = {}
    for ei in missing:
        a, b = edges[ei]
        ia, ib = codes.index(a), codes.index(b)
        if stock[ia] <= 0:
            reasons[ei] = f"釉色「{a}」余片为 0，没有可入窑的片子"
            continue
        if stock[ib] <= 0:
            reasons[ei] = f"釉色「{b}」余片为 0，没有可入窑的片子"
            continue
        degree_a = sum(1 for e in edges if a in e)
        degree_b = sum(1 for e in edges if b in e)
        # 一片放在 3 片的区里，最多同时与 2 种釉同区 => 一片最多覆盖 2 个邻接对。
        if degree_a > 2 * stock[ia]:
            reasons[ei] = (
                f"釉色「{a}」有 {degree_a} 个待对照釉对；每片同区最多带 2 种釉，"
                f"{stock[ia]} 片最多覆盖 {2 * stock[ia]} 对，余片不足"
            )
        elif degree_b > 2 * stock[ib]:
            reasons[ei] = (
                f"釉色「{b}」有 {degree_b} 个待对照釉对；每片同区最多带 2 种釉，"
                f"{stock[ib]} 片最多覆盖 {2 * stock[ib]} 对，余片不足"
            )
        else:
            reasons[ei] = (
                "受每窑两区、每区最多 3 片、同釉每窑 1 片及总余片限制，"
                "无法把该釉对安排进同一窑同一区"
            )
    return reasons


def plan_schedule(
    glazes: list[GlazeInput],
    pairs: Iterable[Iterable[object]],
) -> SolveResult:
    """排窑主入口。

    :param glazes: 1~6 种釉，含 code 与 remaining（非负整数）。
    :param pairs: 釉对列表，每项为 ``[code_a, code_b]``。
    :returns: :class:`SolveResult`；complete 时 options 为精确最少窑次方案，
        partial 时为最大覆盖且窑次最少的尽力方案，missing 为尚缺对照边下标。
    """
    if not 1 <= len(glazes) <= 6:
        raise ValueError("釉色数量必须在 1 到 6 种之间")
    codes = [g.code for g in glazes]
    if len(set(codes)) != len(codes):
        raise ValueError("釉色编码重复，请为每种釉使用唯一编码")
    for g in glazes:
        if not str(g.code).strip():
            raise ValueError("釉色编码不能为空")
        if g.remaining < 0:
            raise ValueError(f"釉色「{g.code}」余片数不能为负")

    edges = normalize_pairs(pairs)
    code_set = set(codes)
    for a, b in edges:
        if a not in code_set or b not in code_set:
            raise ValueError(
                f"对照釉对 ({a}, {b}) 引用了釉色列表之外的釉色编码"
            )

    stock = tuple(max(0, int(g.remaining)) for g in glazes)
    all_mask = (1 << len(edges)) - 1

    if not edges:
        return SolveResult(
            status="complete",
            options=[],
            covered_mask=0,
            all_mask=0,
            usage=tuple(0 for _ in codes),
            missing=[],
            edges=edges,
            codes=codes,
            stock=stock,
        )

    options = build_options(codes, edges)
    chosen, c_star, covered_mask, usage = _run_milp(
        codes, edges, stock, options
    )

    if c_star == len(edges):
        return SolveResult(
            status="complete",
            options=chosen,
            covered_mask=all_mask,
            all_mask=all_mask,
            usage=usage,
            missing=[],
            edges=edges,
            codes=codes,
            stock=stock,
        )

    missing = [i for i in range(len(edges)) if not (covered_mask & (1 << i))]
    reasons = _explain_missing(edges, codes, stock, missing)
    return SolveResult(
        status="partial",
        options=chosen,
        covered_mask=covered_mask,
        all_mask=all_mask,
        usage=usage,
        missing=missing,
        reasons=reasons,
        edges=edges,
        codes=codes,
        stock=stock,
    )


def pairs_covered_by(
    option: KilnOption, edges: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """返回单个窑配置实际覆盖的釉对。"""
    return [edges[i] for i in range(len(edges)) if option.mask & (1 << i)]


def pairs_covered_mask(result: SolveResult) -> list[tuple[str, str]]:
    return [
        result.edges[i]
        for i in range(len(result.edges))
        if result.covered_mask & (1 << i)
    ]
