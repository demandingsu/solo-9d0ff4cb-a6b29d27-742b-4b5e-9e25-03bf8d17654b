"""业务编排：把求解器与 SQLite 存储串成排窑 / 实报 / 更正 / 后续排窑流程。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Optional

from . import db
from .solver import (
    GlazeInput,
    SolveResult,
    normalize_pairs,
    pairs_covered_by,
    pairs_covered_mask,
    plan_schedule,
)
from .schemas import (
    CorrectionRequest,
    CorrectionPathRequest,
    FeatureEnableRequest,
    FeatureToggleRequest,
    NextScheduleRequest,
    PlateCreateRequest,
    ReportRequest,
    ScheduleRequest,
)


class NotFoundError(Exception):
    """资源不存在；路由层映射为 404。"""

    def __init__(self, kind: str, key: str):
        self.kind = kind
        self.key = key
        labels = {"kiln": "窑号", "plate": "版号", "version": "实报版本"}
        super().__init__(f"未找到{labels.get(kind, kind)}：{key}")


# ---------------------------------------------------------------------------
# 时间 / 片单辅助
# ---------------------------------------------------------------------------


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _count_pieces(pieces: list[dict[str, Any]]) -> dict[str, int]:
    """按釉号汇总片数（破片也计入用料）。"""
    counts: dict[str, int] = {}
    for p in pieces:
        code = str(p["glaze_code"])
        counts[code] = counts.get(code, 0) + 1
    return counts


def plate_view(row: Any) -> dict[str, Any]:
    """版号行 -> 响应视图，附带按当前时间计算的有效期状态。"""
    data = dict(row)
    try:
        data["glaze_codes"] = json.loads(data.get("glaze_codes") or "[]")
    except json.JSONDecodeError:
        data["glaze_codes"] = []
    now = datetime.now(timezone.utc)
    valid_from = _parse_iso(data.get("valid_from"))
    expires_at = _parse_iso(data.get("expires_at"))
    if expires_at is not None and now > expires_at:
        status = "expired"
    elif valid_from is not None and now < valid_from:
        status = "not_started"
    else:
        status = "active"
    data["status"] = status
    data["expired"] = status == "expired"
    return data


# ---------------------------------------------------------------------------
# 响应组装
# ---------------------------------------------------------------------------


def _pair_view(pair: tuple[str, str]) -> dict[str, str]:
    return {"a": pair[0], "b": pair[1]}


def _zone_view(zone: Any, zone_no: int, names: dict[str, str]) -> dict[str, Any]:
    label = "A" if zone_no == 1 else "B"
    if zone is None:
        return {
            "zone": zone_no,
            "label": label,
            "capacity": 3,
            "piece_count": 0,
            "pieces": [],
        }
    pieces = [
        {
            "slot": idx + 1,
            "zone": zone_no,
            "glaze_code": code,
            "glaze_name": names.get(code) or code,
        }
        for idx, code in enumerate(zone.codes)
    ]
    return {
        "zone": zone_no,
        "label": label,
        "capacity": 3,
        "piece_count": len(pieces),
        "pieces": pieces,
    }


def _kiln_view(
    seq: int,
    kiln_seq: int,
    kiln_no: str,
    option: Any,
    edges: list[tuple[str, str]],
    names: dict[str, str],
) -> dict[str, Any]:
    return {
        "seq": seq,
        "kiln_seq": kiln_seq,
        "kiln_no": kiln_no,
        "zone_1": _zone_view(option.zone_a, 1, names),
        "zone_2": _zone_view(option.zone_b, 2, names),
        "covers_pairs": [_pair_view(p) for p in pairs_covered_by(option, edges)],
    }


def _usage_views(
    outcome: SolveResult, names: dict[str, str]
) -> list[dict[str, Any]]:
    return [
        {
            "glaze_code": code,
            "glaze_name": names.get(code) or code,
            "stock_before": int(outcome.stock[i]),
            "planned_pieces": int(outcome.usage[i]),
            "remaining_after_plan": int(outcome.stock[i] - outcome.usage[i]),
        }
        for i, code in enumerate(outcome.codes)
    ]


def _save_plan(
    *,
    mode: str,
    prefix: str,
    request_dict: dict[str, Any],
    response: dict[str, Any],
    kiln_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """计划与窑/片名单落库，并把 plan_id 回填到响应。"""
    with closing(db.connect()) as conn:
        try:
            plan_id = db.insert_plan(
                conn,
                mode=mode,
                kiln_prefix=prefix,
                status=response["status"],
                kiln_count=len(kiln_rows),
                request_json=json.dumps(request_dict, ensure_ascii=False),
                result_json=json.dumps(response, ensure_ascii=False),
            )
            db.insert_plan_kilns(conn, plan_id, kiln_rows)
            response["plan_id"] = plan_id
            conn.execute(
                "UPDATE plan SET result_json = ? WHERE id = ?",
                (json.dumps(response, ensure_ascii=False), plan_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return response


def _persist_outcome(
    *,
    mode: str,
    request_model: Any,
    outcome: SolveResult,
    prefix: str,
    already_completed: list[tuple[str, str]],
    requested_pairs: list[tuple[str, str]],
    names: dict[str, str],
) -> dict[str, Any]:
    # 全局窑次序号的“取 MAX -> 插入”在同一把进程锁内完成，避免并发排窑撞号。
    with db.PLAN_LOCK:
        base_seq = 0
        if outcome.kiln_count:
            with closing(db.connect()) as conn:
                base_seq = db.allocate_kiln_seq(conn, outcome.kiln_count)

        kiln_views: list[dict[str, Any]] = []
        kiln_rows: list[dict[str, Any]] = []
        for k, option in enumerate(outcome.options):
            gseq = base_seq + k
            kiln_no = f"{prefix}{gseq}"
            view = _kiln_view(
                seq=k + 1,
                kiln_seq=gseq,
                kiln_no=kiln_no,
                option=option,
                edges=outcome.edges,
                names=names,
            )
            kiln_views.append(view)
            kiln_rows.append(
                {
                    "seq": k + 1,
                    "kiln_seq": gseq,
                    "kiln_no": kiln_no,
                    "zone_1": view["zone_1"],
                    "zone_2": view["zone_2"],
                }
            )

        status = outcome.status
        notes: list[str] = []
        if mode == "next":
            notes.append("后续排窑以 SQLite 中历次出窑实报为准（完成对照与余量均已按实报更新）")
        if status == "partial":
            notes.append(
                "余料无法凑齐全部对照：已给出覆盖釉对最多、窑次最少的方案；"
                "pairs_missing 为尚缺的对照及原因"
            )

        response: dict[str, Any] = {
            "mode": mode,
            "status": status,
            "plan_id": None,
            "kiln_count": len(kiln_views),
            "kilns": kiln_views,
            "pairs_requested": [_pair_view(p) for p in requested_pairs],
            "pairs_already_completed": [_pair_view(p) for p in already_completed],
            "pairs_covered_by_plan": [
                _pair_view(p) for p in pairs_covered_mask(outcome)
            ],
            "pairs_missing": [
                {
                    "a": outcome.edges[i][0],
                    "b": outcome.edges[i][1],
                    "reason": outcome.reasons.get(i, "无法在现有余料与窑区约束内排齐"),
                }
                for i in outcome.missing
            ],
            "glazes": [
                {
                    "code": code,
                    "name": names.get(code) or code,
                    "remaining": int(outcome.stock[i]),
                }
                for i, code in enumerate(outcome.codes)
            ],
            "usage": _usage_views(outcome, names),
            "notes": notes,
        }
        return _save_plan(
            mode=mode,
            prefix=prefix,
            request_dict=request_model.model_dump(mode="json"),
            response=response,
            kiln_rows=kiln_rows,
        )


# ---------------------------------------------------------------------------
# 对外用例
# ---------------------------------------------------------------------------


def schedule_explicit(req: ScheduleRequest) -> dict[str, Any]:
    """POST /api/schedule：按请求给出的余片数与釉对精确排窑。"""
    glazes = [
        GlazeInput(code=g.code, remaining=g.remaining, name=g.name or "")
        for g in req.glazes
    ]
    outcome = plan_schedule(glazes, req.pairs)  # ValueError -> 路由转 400

    # 登记釉色主数据：新釉用请求余片建档；已存在台账保留实报扣减后的余量。
    reg_items = [
        {"code": g.code, "name": g.name or "", "remaining": g.remaining}
        for g in req.glazes
    ]
    with closing(db.connect()) as conn:
        db.ensure_glazes_for_plan(conn, reg_items)
        conn.commit()
        names = {g["code"]: (g["name"] or g["code"]) for g in db.list_glazes(conn)}

    return _persist_outcome(
        mode="explicit",
        request_model=req,
        outcome=outcome,
        prefix=req.kiln_prefix,
        already_completed=[],
        requested_pairs=outcome.edges,
        names=names,
    )


def schedule_next(req: NextScheduleRequest) -> dict[str, Any]:
    """POST /api/schedule/next：以实报台账推导剩余对照与当前余量再排窑。"""
    requested = normalize_pairs(req.pairs)
    with closing(db.connect()) as conn:
        glaze_map = db.get_glaze_map(conn)
        done_set = db.completed_pairs(conn)

    already = [p for p in requested if p in done_set]
    pending = [p for p in requested if p not in done_set]

    name_overrides = {g.code: (g.name or "") for g in req.glazes}
    codes_order: list[str] = []
    for a, b in pending:
        for code in (a, b):
            if code not in codes_order:
                codes_order.append(code)
    for g in req.glazes:
        if g.code not in codes_order:
            codes_order.append(g.code)

    glazes: list[GlazeInput] = []
    names: dict[str, str] = {}
    for code in codes_order:
        row = glaze_map.get(code)
        ledger_remaining = int(row["remaining"]) if row else 0
        effective = max(0, ledger_remaining)
        name = name_overrides.get(code) or (row["name"] if row else "") or code
        names[code] = name
        glazes.append(GlazeInput(code=code, remaining=effective, name=name))

    base_request = req.model_dump(mode="json")

    if not pending:
        response: dict[str, Any] = {
            "mode": "next",
            "status": "all_done",
            "plan_id": None,
            "kiln_count": 0,
            "kilns": [],
            "pairs_requested": [_pair_view(p) for p in requested],
            "pairs_already_completed": [_pair_view(p) for p in already],
            "pairs_covered_by_plan": [],
            "pairs_missing": [],
            "glazes": [
                {"code": c, "name": names.get(c, c), "remaining": max(
                    0, int(glaze_map[c]["remaining"]) if c in glaze_map else 0
                )}
                for c in codes_order
            ],
            "usage": [],
            "notes": [
                "目标釉对均已由同窑同区且完好的实报片子完成，无需再开窑",
            ],
        }
        return _save_plan(
            mode="next",
            prefix=req.kiln_prefix,
            request_dict=base_request,
            response=response,
            kiln_rows=[],
        )

    outcome = plan_schedule(glazes, pending)
    return _persist_outcome(
        mode="next",
        request_model=req,
        outcome=outcome,
        prefix=req.kiln_prefix,
        already_completed=already,
        requested_pairs=requested,
        names=names,
    )


def _report_warnings(pieces: list[dict[str, Any]], glaze_map: dict[str, dict]) -> list[str]:
    warnings: list[str] = []
    zone_counts: dict[int, int] = {}
    kiln_glaze_counts: dict[str, int] = {}
    for p in pieces:
        zone_counts[int(p["zone"])] = zone_counts.get(int(p["zone"]), 0) + 1
        kiln_glaze_counts[p["glaze_code"]] = (
            kiln_glaze_counts.get(p["glaze_code"], 0) + 1
        )
    for zone, count in sorted(zone_counts.items()):
        if count > 3:
            warnings.append(
                f"第 {zone} 区实报 {count} 片，超过每区最多 3 片的排窑约束；实况已照存"
            )
    for code, count in kiln_glaze_counts.items():
        if count > 1:
            warnings.append(
                f"釉色「{code}」在同一窑号内实报 {count} 片，"
                "不符合同釉每窑最多一片的排窑约束；实况已照存"
            )
    for code, row in glaze_map.items():
        if int(row["remaining"]) < 0:
            warnings.append(
                f"釉色「{code}」台账余量为 {row['remaining']}，"
                "实报片数（含破片）超过登记余片，已如实扣成负数"
            )
    return warnings


def build_report_view(conn: Any, kiln_no: str, *, replay: bool) -> dict[str, Any]:
    row = db.get_report_row(conn, kiln_no)
    if row is None:
        raise KeyError(kiln_no)
    pieces = db.get_report_pieces(conn, kiln_no)
    glaze_map = db.get_glaze_map(conn)

    piece_views = [
        {
            "glaze_code": p["glaze_code"],
            "glaze_name": (glaze_map.get(p["glaze_code"]) or {}).get("name")
            or p["glaze_code"],
            "zone": p["zone"],
            "zone_label": "A" if int(p["zone"]) == 1 else "B",
            "slot": p["slot"],
            "intact": bool(p["intact"]),
        }
        for p in pieces
    ]
    agg: dict[str, int] = {}
    for p in pieces:
        agg[p["glaze_code"]] = agg.get(p["glaze_code"], 0) + 1
    deductions = [
        {
            "glaze_code": code,
            "glaze_name": (glaze_map.get(code) or {}).get("name") or code,
            "pieces_reported": count,
            "deducted": count,  # 每片（含破片）扣 1
            "remaining_now": int(glaze_map.get(code, {}).get("remaining", 0)),
        }
        for code, count in sorted(agg.items())
    ]
    completed = sorted(db.completed_pairs(conn))
    revision_count = conn.execute(
        "SELECT COUNT(*) AS c FROM firing_report_revision WHERE kiln_no = ?",
        (kiln_no,),
    ).fetchone()["c"]
    return {
        "kiln_no": kiln_no,
        "plan_id": row["plan_id"],
        "note": row["note"],
        "recorded_at": row["created_at"],
        "first_booked_at": row["created_at"],
        "current_version": int(row["current_version"] or 1),
        "revision_count": int(revision_count),
        "idempotent_replay": replay,
        "booked_once": not replay,
        "piece_count": len(pieces),
        "intact_count": sum(1 for p in pieces if p["intact"]),
        "broken_count": sum(1 for p in pieces if not p["intact"]),
        "pieces": piece_views,
        "deductions": deductions,
        "completed_pairs_after": [_pair_view(p) for p in completed],
        "warnings": _report_warnings(pieces, glaze_map),
    }


def book_report(raw_body: str, req: ReportRequest) -> dict[str, Any]:
    """登记出窑实况；同一 kiln_no 首次入账，重复提交原样返回已存记录。"""
    with db.BOOKING_LOCK:
        with closing(db.connect()) as conn:
            existing = db.get_report_row(conn, req.kiln_no)
            if existing is not None:
                conn.commit()
                return build_report_view(conn, req.kiln_no, replay=True)

            piece_dicts = [p.model_dump(mode="json") for p in req.pieces]
            db.insert_report(
                conn,
                kiln_no=req.kiln_no,
                plan_id=req.plan_id,
                note=req.note or "",
                raw_json=raw_body,
                pieces=piece_dicts,
            )
            # 首版实报快照（version_no=1），更正历史从这里开始可查。
            db.insert_revision(
                conn,
                kiln_no=req.kiln_no,
                version_no=1,
                kind="initial",
                plate_no=None,
                note=req.note or "",
                raw_json=raw_body,
                pieces=piece_dicts,
                adjustments=[],
            )
            db.add_ledger_event(
                conn, kind="report_initial", kiln_no=req.kiln_no
            )
            for piece in req.pieces:
                db.deduct_piece(conn, piece.glaze_code, req.kiln_no)
            conn.commit()
            return build_report_view(conn, req.kiln_no, replay=False)


def get_report(kiln_no: str) -> Optional[dict[str, Any]]:
    with closing(db.connect()) as conn:
        if db.get_report_row(conn, kiln_no) is None:
            return None
        return build_report_view(conn, kiln_no, replay=False)


def register_inventory(req: Any) -> dict[str, Any]:
    """``POST /api/glazes``：登记/覆盖余量台账，同时作为“盘点实点数”入账。

    每条釉的盘点都会落 ``inventory_count`` 与全局顺序事件；之后对该窑的
    更正若发生在盘点之后，该釉余量以盘点数为准、不再按片数差调账。
    """
    items = [g.model_dump(mode="json") for g in req.glazes]
    with db.BOOKING_LOCK, closing(db.connect()) as conn:
        glazes, counts = db.register_inventory_counts(conn, items)
        conn.commit()
    return {
        "glazes": glazes,
        "count": len(glazes),
        "inventory_counts": counts,
        "message": "盘点实点数已登记；此后涉及这些釉的窑次更正不再改动其台账余量",
    }


def state_overview() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        glazes = db.list_glazes(conn)
        reports = db.list_reports(conn)
        completed = sorted(db.completed_pairs(conn))
        plans = db.list_plans(conn)
        features = db.get_feature_state(conn)
        plates = [plate_view(r) for r in db.list_plate_rows(conn)]
        revision_total = conn.execute(
            "SELECT COUNT(*) AS c FROM firing_report_revision"
        ).fetchone()["c"]
        inventory_count_total = conn.execute(
            "SELECT COUNT(*) AS c FROM inventory_count"
        ).fetchone()["c"]
    return {
        "glazes": glazes,
        "reports": reports,
        "completed_pairs": [_pair_view(p) for p in completed],
        "plans": plans,
        "features": features,
        "plates": plates,
        "revision_count_total": int(revision_total),
        "inventory_count_total": int(inventory_count_total),
        "counts": {
            "glazes": len(glazes),
            "reports": len(reports),
            "completed_pairs": len(completed),
            "plans": len(plans),
        },
    }


def reset_all() -> dict[str, Any]:
    with db.BOOKING_LOCK, db.PLAN_LOCK:
        with closing(db.connect()) as conn:
            cleared = db.reset_all(conn)
            conn.commit()
    return {"reset": True, "cleared": cleared}


def get_plan(plan_id: int) -> Optional[dict[str, Any]]:
    with closing(db.connect()) as conn:
        return db.get_plan(conn, plan_id)


def list_plans() -> list[dict[str, Any]]:
    with closing(db.connect()) as conn:
        return db.list_plans(conn, limit=100)


# ---------------------------------------------------------------------------
# 更正功能开关
# ---------------------------------------------------------------------------


def get_features() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        state = db.get_feature_state(conn)
    state["server_time"] = db.now_iso()
    return {"features": state}


def enable_correction(req: Optional[FeatureEnableRequest] = None) -> dict[str, Any]:
    enabled_at = req.enabled_at.isoformat() if req is not None and req.enabled_at else None
    with db.BOOKING_LOCK, closing(db.connect()) as conn:
        state = db.set_correction_feature(conn, True, enabled_at)
        conn.commit()
    return {"features": state}


def disable_correction() -> dict[str, Any]:
    with db.BOOKING_LOCK, closing(db.connect()) as conn:
        state = db.set_correction_feature(conn, False)
        conn.commit()
    return {"features": state}


def toggle_feature(req: FeatureToggleRequest) -> dict[str, Any]:
    if req.feature != "correction":
        raise ValueError(f"未知功能开关「{req.feature}」：当前仅支持 correction（实报更正）")
    enabled_at = req.enabled_at.isoformat() if req.enabled_at else None
    with db.BOOKING_LOCK, closing(db.connect()) as conn:
        state = db.set_correction_feature(conn, bool(req.enabled), enabled_at)
        conn.commit()
    return {"features": state}


# ---------------------------------------------------------------------------
# 版号登记与查询
# ---------------------------------------------------------------------------


def register_plate(req: PlateCreateRequest) -> dict[str, Any]:
    with db.BOOKING_LOCK, closing(db.connect()) as conn:
        if db.get_plate_row(conn, req.plate_no) is not None:
            raise ValueError(
                f"版号「{req.plate_no}」已登记；版号不可重复登记，"
                "请使用新版号，或调用 POST /api/reset 清空演示数据"
            )
        row = db.insert_plate(
            conn,
            plate_no=req.plate_no.strip(),
            title=req.title or "",
            glaze_codes=list(req.glaze_codes),
            valid_from=req.valid_from.isoformat() if req.valid_from else None,
            expires_at=req.expires_at.isoformat() if req.expires_at else None,
            note=req.note or "",
        )
        conn.commit()
        return {"plate": plate_view(row)}


def list_plates() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        plates = [plate_view(row) for row in db.list_plate_rows(conn)]
    return {"plates": plates, "count": len(plates)}


def get_plate(plate_no: str) -> Optional[dict[str, Any]]:
    with closing(db.connect()) as conn:
        row = db.get_plate_row(conn, plate_no)
        return plate_view(row) if row is not None else None


# ---------------------------------------------------------------------------
# 历版实报查询
# ---------------------------------------------------------------------------


def _revision_piece_views(
    conn: Any, pieces: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    glaze_map = db.get_glaze_map(conn)
    views = []
    for p in pieces:
        code = p["glaze_code"]
        views.append(
            {
                "glaze_code": code,
                "glaze_name": (glaze_map.get(code) or {}).get("name") or code,
                "zone": int(p["zone"]),
                "zone_label": "A" if int(p["zone"]) == 1 else "B",
                "slot": p.get("slot"),
                "intact": bool(p["intact"]),
            }
        )
    return views


def revision_detail_view(conn: Any, row: Any) -> dict[str, Any]:
    pieces = json.loads(row["pieces_json"] or "[]")
    adjustments = json.loads(row["adjustments_json"] or "[]")
    raw = None
    if row["raw_json"]:
        try:
            raw = json.loads(row["raw_json"])
        except json.JSONDecodeError:
            raw = row["raw_json"]
    return {
        "kiln_no": row["kiln_no"],
        "version_no": int(row["version_no"]),
        "kind": row["kind"],
        "plate_no": row["plate_no"],
        "note": row["note"],
        "created_at": row["created_at"],
        "piece_count": int(row["piece_count"]),
        "intact_count": sum(1 for p in pieces if p.get("intact")),
        "broken_count": sum(1 for p in pieces if not p.get("intact")),
        "pieces": _revision_piece_views(conn, pieces),
        "adjustments": adjustments,
        "raw_request": raw,
    }


def list_report_versions(kiln_no: str) -> Optional[dict[str, Any]]:
    with closing(db.connect()) as conn:
        report = db.get_report_row(conn, kiln_no)
        if report is None:
            return None
        versions = [
            {
                "version_no": int(r["version_no"]),
                "kind": r["kind"],
                "plate_no": r["plate_no"],
                "note": r["note"],
                "piece_count": int(r["piece_count"]),
                "created_at": r["created_at"],
            }
            for r in db.list_revision_rows(conn, kiln_no)
        ]
        return {
            "kiln_no": kiln_no,
            "current_version": int(report["current_version"] or 1),
            "revision_count": len(versions),
            "versions": versions,
        }


def get_report_version(kiln_no: str, version_no: int) -> Optional[dict[str, Any]]:
    with closing(db.connect()) as conn:
        row = db.get_revision_row(conn, kiln_no, version_no)
        if row is None:
            return None
        return revision_detail_view(conn, row)


def list_corrections(kiln_no: Optional[str] = None) -> dict[str, Any]:
    """列出更正记录（仅 kind=correction 的版本摘要）；可按窑号过滤。"""
    with closing(db.connect()) as conn:
        rows = db.list_correction_rows(conn, kiln_no)
        corrections = [dict(r) for r in rows]
        if kiln_no is not None and db.get_report_row(conn, kiln_no) is None:
            return None  # type: ignore[return-value]
    return {"kiln_no": kiln_no, "corrections": corrections, "count": len(corrections)}


# ---------------------------------------------------------------------------
# 实报更正
# ---------------------------------------------------------------------------


def correct_report(raw_body: str, req: CorrectionRequest) -> dict[str, Any]:
    """凭 ``窑号 + 查到的版号 + 正确片单`` 更正某窑当前实报。

    业务规则（对应题目）：

    1. 只受理**更正功能启用后首次入账**的窑次；功能关闭或首入账早于启用
       时刻 -> 400，不做任何写入。
    2. 版号必须存在且处于有效期；版号过期（或未生效）-> 400，**整笔退回**。
    3. 每个釉单独汇总片数（破片也算用料），按更正前后片数差调余量：
       ``balance_delta = 旧片数 - 新片数``（正冲回、负补扣）。
    4. 该釉若在**该窑首次入账之后**已通过 ``POST /api/glazes`` 登记过盘点
       实点数，则本次更正**不动它的余量**（盘点数为权威现值），只更新实报
       与完成对照推导；否则按片数差调账。
    5. 盘点与更正按全局 ``ledger_event.seq`` 的入账顺序判定。
    6. 版本快照、当前片单替换、余量调整、流水在同一事务提交；任何异常
       rollback，保证“实报和余量一起更新 / 过期整笔退回”。
    """
    with db.BOOKING_LOCK:
        with closing(db.connect()) as conn:
            try:
                # ---- 门槛 1：功能开关 ----
                feature = db.get_feature_state(conn)["correction"]
                if not feature["enabled"]:
                    raise ValueError(
                        "实报更正功能尚未启用；请先调用 "
                        "POST /api/features/correction/enable 启用后再更正"
                    )

                # ---- 门槛 2：窑次存在且首次入账晚于功能启用 ----
                report_row = db.get_report_row(conn, req.kiln_no)
                if report_row is None:
                    raise NotFoundError("kiln", req.kiln_no)

                first_booked_at = _parse_iso(report_row["created_at"])
                enabled_at = _parse_iso(feature["enabled_at"])
                if (
                    enabled_at is not None
                    and first_booked_at is not None
                    and first_booked_at < enabled_at
                ):
                    raise ValueError(
                        f"窑号「{req.kiln_no}」首次入账时间 {report_row['created_at']} "
                        f"早于更正功能启用时间 {feature['enabled_at']}；"
                        "按规则只受理功能启用后首次入账的窑次，本次更正整笔退回"
                    )

                # ---- 门槛 3：版号存在且有效（过期整笔退回）----
                plate_row = db.get_plate_row(conn, req.plate_no)
                if plate_row is None:
                    raise NotFoundError("plate", req.plate_no)
                plate = plate_view(plate_row)
                if plate["status"] == "expired":
                    raise ValueError(
                        f"版号「{req.plate_no}」已过期（有效期至 {plate['expires_at']}）；"
                        "版号过期就整笔退回：实报版本、当前片单与釉量均不更新"
                    )
                if plate["status"] == "not_started":
                    raise ValueError(
                        f"版号「{req.plate_no}」尚未生效（生效时间 {plate['valid_from']}）；"
                        "不能凭未生效版号更正实报"
                    )

                # ---- 更正前后片数（每釉单独算，破片计入）----
                old_pieces = db.get_report_pieces(conn, req.kiln_no)
                old_counts = _count_pieces(old_pieces)
                new_dicts = [p.model_dump(mode="json") for p in req.pieces]
                new_counts = _count_pieces(new_dicts)

                initial_seq = db.get_initial_event_seq(conn, req.kiln_no)
                version_no = db.next_version_no(conn, req.kiln_no)
                names = {g["code"]: (g["name"] or g["code"]) for g in db.list_glazes(conn)}

                # ---- 先落更正版本快照（adjustments 稍后回填），取得 revision_id ----
                revision_id = db.insert_revision(
                    conn,
                    kiln_no=req.kiln_no,
                    version_no=version_no,
                    kind="correction",
                    plate_no=req.plate_no,
                    note=req.note or "",
                    raw_json=raw_body,
                    pieces=new_dicts,
                    adjustments=[],
                )

                # ---- 逐釉决定调账 or 盘点锁定 ----
                adjustments: list[dict[str, Any]] = []
                for code in sorted(set(old_counts) | set(new_counts)):
                    old_n = int(old_counts.get(code, 0))
                    new_n = int(new_counts.get(code, 0))
                    piece_diff = new_n - old_n
                    balance_before = db.get_glaze_remaining(conn, code)
                    lock = db.get_count_event_after(conn, code, initial_seq)
                    item: dict[str, Any] = {
                        "glaze_code": code,
                        "glaze_name": names.get(code) or code,
                        "old_pieces": old_n,
                        "new_pieces": new_n,
                        "piece_diff": piece_diff,
                        "balance_before": balance_before,
                    }
                    if lock is not None:
                        # 该釉在窑次首次入账后已盘点：余量以盘点实点数为准，更正不动账。
                        item.update(
                            {
                                "adjusted": False,
                                "balance_delta": 0,
                                "balance_after": balance_before,
                                "locked_by_inventory_count": {
                                    "inventory_count_id": int(lock["id"]),
                                    "counted_remaining": int(lock["counted_remaining"]),
                                    "registered_at": lock["created_at"],
                                    "event_seq": int(lock["event_seq"]),
                                },
                                "reason": (
                                    f"釉色「{code}」在该窑首次入账（入账事件序 {initial_seq}）"
                                    f"之后，已于 {lock['created_at']} 通过 /api/glazes "
                                    f"登记盘点实点数 {int(lock['counted_remaining'])} 片；"
                                    "盘点余量为权威现值，本次更正不动其余量"
                                ),
                            }
                        )
                    else:
                        balance_delta = old_n - new_n
                        if balance_delta != 0:
                            balance_after = db.apply_correction_adjustment(
                                conn,
                                kiln_no=req.kiln_no,
                                glaze_code=code,
                                balance_delta=balance_delta,
                                revision_id=revision_id,
                            )
                            reason = "该釉无首次入账后的盘点记录，按更正前后片数差调账"
                            if balance_delta > 0:
                                reason += "（原多记，冲回余量）"
                            else:
                                reason += "（原少记，补扣余量）"
                        else:
                            balance_after = balance_before
                            reason = "更正前后该釉片数相同，余量不变"
                        item.update(
                            {
                                "adjusted": balance_delta != 0,
                                "balance_delta": int(balance_delta),
                                "balance_after": int(balance_after),
                                "reason": reason,
                            }
                        )
                    adjustments.append(item)

                conn.execute(
                    "UPDATE firing_report_revision SET adjustments_json = ? WHERE id = ?",
                    (json.dumps(adjustments, ensure_ascii=False), revision_id),
                )

                # ---- 当前版片单整体替换 + 报告头指向新版本 ----
                db.replace_report_pieces(conn, req.kiln_no, new_dicts)
                kept_note = req.note if req.note is not None and req.note.strip() else (
                    report_row["note"] or ""
                )
                db.update_report_current(
                    conn,
                    kiln_no=req.kiln_no,
                    raw_json=raw_body,
                    note=kept_note,
                    current_version=version_no,
                )
                db.add_ledger_event(
                    conn,
                    kind="report_correction",
                    kiln_no=req.kiln_no,
                    ref_id=revision_id,
                )
                conn.commit()

                rev_row = db.get_revision_row(conn, req.kiln_no, version_no)
                view = build_report_view(conn, req.kiln_no, replay=False)
                view["correction"] = {
                    "revision_id": revision_id,
                    "version_no": version_no,
                    "kind": "correction",
                    "plate_no": req.plate_no,
                    "plate_status": plate["status"],
                    "created_at": rev_row["created_at"] if rev_row is not None else db.now_iso(),
                    "note": req.note or "",
                    "adjustments": adjustments,
                    "rolled_back": False,
                    "message": (
                        "更正已入账：当前实报已更新为正确片单，历版实报可通过 "
                        f"GET /api/reports/{req.kiln_no}/versions 查询；"
                        "余量按“盘点锁定 / 片数差调账”规则同步"
                    ),
                }
                return view
            except Exception:
                conn.rollback()
                raise


def correct_report_path(
    raw_body: str, kiln_no: str, body: CorrectionPathRequest
) -> dict[str, Any]:
    """路径窑号路由：把路径窑号与请求体组装成统一更正请求。"""
    req = CorrectionRequest(
        kiln_no=kiln_no,
        plate_no=body.plate_no,
        note=body.note,
        pieces=list(body.pieces),
    )
    return correct_report(raw_body, req)
