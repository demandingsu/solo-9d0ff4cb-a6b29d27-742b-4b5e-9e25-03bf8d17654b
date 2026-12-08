"""求解器测试：手算用例 + 独立 BFS/DFS 预言机随机交叉验证。"""

from collections import deque
import random

import pytest

from app.solver import GlazeInput, build_options, plan_schedule


def glaze_inputs(codes, stocks=None):
    stocks = stocks or [1] * len(codes)
    return [GlazeInput(code=c, remaining=s) for c, s in zip(codes, stocks)]


def assert_plan_legal(result, stocks):
    """校验返回方案满足全部硬约束且不超余量。"""
    used = {c: 0 for c in stocks}
    for opt in result.options:
        a = set(opt.zone_a.codes)
        b = set(opt.zone_b.codes) if opt.zone_b else set()
        assert 2 <= len(opt.zone_a.codes) <= 3
        if opt.zone_b is not None:
            assert 2 <= len(opt.zone_b.codes) <= 3
        assert not (a & b), "同一窑两区出现了同一种釉"
        for code in a | b:
            used[code] += 1
            assert used[code] <= stocks[code], f"{code} 超余量"
    return used


# ---------------------------------------------------------------------------
# 手算关键用例
# ---------------------------------------------------------------------------


def test_single_pair_one_kiln():
    r = plan_schedule(glaze_inputs(["G1", "G2"], [1, 1]), [["G1", "G2"]])
    assert r.status == "complete"
    assert r.kiln_count == 1
    assert r.options[0].zone_a.codes == ("G1", "G2")
    assert r.options[0].zone_b is None


def test_triangle_three_pairs_one_zone():
    pairs = [["G1", "G2"], ["G1", "G3"], ["G2", "G3"]]
    r = plan_schedule(glaze_inputs(["G1", "G2", "G3"], [1, 1, 1]), pairs)
    assert r.status == "complete"
    assert r.kiln_count == 1  # 一个三区同时凑齐三对
    assert set(r.options[0].zone_a.codes) == {"G1", "G2", "G3"}
    assert r.options[0].zone_b is None


def test_star_center_stock2_short_one_pair():
    codes = ["G1"] + [f"G{i}" for i in range(2, 7)]
    pairs = [["G1", f"G{i}"] for i in range(2, 7)]
    r = plan_schedule(glaze_inputs(codes, [2, 1, 1, 1, 1, 1]), pairs)
    assert r.status == "partial"
    assert r.covered_mask.bit_count() == 4  # 两片 G1 各最多同区带 2 种釉
    assert len(r.missing) == 1
    missing_pair = r.edges[r.missing[0]]
    assert missing_pair[0] == "G1" and missing_pair[1].startswith("G")
    assert r.reasons[r.missing[0]]
    assert_plan_legal(r, dict(zip(codes, [2, 1, 1, 1, 1, 1])))


def test_star_center_stock3_needs_three_kilns():
    codes = ["G1"] + [f"G{i}" for i in range(2, 7)]
    pairs = [["G1", f"G{i}"] for i in range(2, 7)]
    r = plan_schedule(glaze_inputs(codes, [3, 1, 1, 1, 1, 1]), pairs)
    assert r.status == "complete"
    assert r.kiln_count == 3  # 每窑 G1 至多一片、每片最多覆盖 2 对
    assert_plan_legal(r, dict(zip(codes, [3, 1, 1, 1, 1, 1])))


def test_k6_complete_graph_stock3_is_six_kilns():
    codes = [f"G{i}" for i in range(1, 7)]
    pairs = [[codes[i], codes[j]] for i in range(6) for j in range(i + 1, 6)]
    r = plan_schedule(glaze_inputs(codes, [3] * 6), pairs)
    assert r.status == "complete"
    assert r.kiln_count == 6  # 覆盖设计下界与 MILP/独立搜索一致
    assert_plan_legal(r, {c: 3 for c in codes})


def test_k6_stock2_max_coverage_twelve():
    codes = [f"G{i}" for i in range(1, 7)]
    pairs = [[codes[i], codes[j]] for i in range(6) for j in range(i + 1, 6)]
    r = plan_schedule(glaze_inputs(codes, [2] * 6), pairs)
    assert r.status == "partial"
    assert r.covered_mask.bit_count() == 12
    assert r.kiln_count == 4


def test_zero_stock_marks_all_missing():
    r = plan_schedule(
        glaze_inputs(["G1", "G2"], [0, 2]), [["G1", "G2"]]
    )
    assert r.status == "partial"
    assert r.kiln_count == 0
    assert len(r.missing) == 1
    assert "G1" in r.reasons[r.missing[0]]


def test_empty_pairs_means_zero_kilns():
    r = plan_schedule(glaze_inputs(["G1", "G2"]), [])
    assert r.status == "complete"
    assert r.kiln_count == 0


def test_duplicate_pairs_dedup():
    r = plan_schedule(
        glaze_inputs(["G1", "G2"]),
        [["G1", "G2"], ["G2", "G1"], ["G1", "G2"]],
    )
    assert len(r.edges) == 1
    assert r.kiln_count == 1


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        plan_schedule(glaze_inputs(["G1", "G2"]), [["G1", "G3"]])  # 未知釉
    with pytest.raises(ValueError):
        plan_schedule(glaze_inputs(["G1", "G1"]), [["G1", "G1"]])  # 重复编码
    with pytest.raises(ValueError):
        plan_schedule(glaze_inputs(["G1", "G2"]), [["G1", "G1"]])  # 同釉对
    with pytest.raises(ValueError):
        plan_schedule([] , [])  # 至少一种釉


# ---------------------------------------------------------------------------
# 独立预言机：BFS 求最少窑次 / DFS 枚举最大覆盖（与 MILP 搜索独立）
# ---------------------------------------------------------------------------


def oracle_min_kilns(n, edges, stock, options):
    all_mask = (1 << len(edges)) - 1
    zero = (0,) * n
    seen = {(0, zero)}
    q = deque([(0, zero, 0)])
    while q:
        mask, used, dist = q.popleft()
        if mask == all_mask:
            return dist
        for opt in options:
            nu = tuple(used[i] + opt.usage[i] for i in range(n))
            if any(nu[i] > stock[i] for i in range(n)):
                continue
            state = (mask | opt.mask, nu)
            if state not in seen:
                seen.add(state)
                q.append((state[0], state[1], dist + 1))
    return None


def oracle_max_coverage(n, edges, stock, options):
    zero = (0,) * n
    seen = {(0, zero)}
    stack = [(0, zero)]
    best = 0
    while stack:
        mask, used = stack.pop()
        best = max(best, mask.bit_count())
        for opt in options:
            if opt.mask & ~mask == 0:
                continue
            nu = tuple(used[i] + opt.usage[i] for i in range(n))
            if any(nu[i] > stock[i] for i in range(n)):
                continue
            state = (mask | opt.mask, nu)
            if state not in seen:
                seen.add(state)
                stack.append(state)
    return best


@pytest.mark.parametrize("seed", list(range(40)))
def test_milp_matches_independent_oracle_random(seed):
    random.seed(seed)
    n = random.randint(2, 4)
    cs = [f"G{i}" for i in range(1, n + 1)]
    all_edges = [(cs[i], cs[j]) for i in range(n) for j in range(i + 1, n)]
    m = random.randint(1, len(all_edges))
    edges = random.sample(all_edges, m)
    stocks = tuple(random.choice([0, 1, 1, 2, 2, 3]) for _ in range(n))

    r = plan_schedule(glaze_inputs(cs, list(stocks)), edges)
    options = build_options(cs, edges)

    if r.status == "complete":
        oracle_k = oracle_min_kilns(n, edges, stocks, options)
        assert oracle_k == r.kiln_count, (seed, edges, stocks, oracle_k, r.kiln_count)
        assert_plan_legal(r, dict(zip(cs, stocks)))
    else:
        best_cov = oracle_max_coverage(n, edges, stocks, options)
        assert r.covered_mask.bit_count() == best_cov, (
            seed, edges, stocks, r.covered_mask.bit_count(), best_cov
        )
        assert_plan_legal(r, dict(zip(cs, stocks)))
