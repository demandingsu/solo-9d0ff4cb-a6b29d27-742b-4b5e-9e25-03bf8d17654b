"""业务编排：把求解器与 SQLite 存储串成排窑 / 实报 / 后续排窑流程。"""

from __future__ import annotations

import json
from contextlib import closing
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
from .schemas import NextScheduleRequest, ReportRequest, ScheduleRequest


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
    return {
        "kiln_no": kiln_no,
        "plan_id": row["plan_id"],
        "note": row["note"],
        "recorded_at": row["created_at"],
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
    items = [g.model_dump(mode="json") for g in req.glazes]
    with closing(db.connect()) as conn:
        glazes = db.upsert_inventory(conn, items)
        conn.commit()
    return {"glazes": glazes, "count": len(glazes)}


def state_overview() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        glazes = db.list_glazes(conn)
        reports = db.list_reports(conn)
        completed = sorted(db.completed_pairs(conn))
        plans = db.list_plans(conn)
    return {
        "glazes": glazes,
        "reports": reports,
        "completed_pairs": [_pair_view(p) for p in completed],
        "plans": plans,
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
