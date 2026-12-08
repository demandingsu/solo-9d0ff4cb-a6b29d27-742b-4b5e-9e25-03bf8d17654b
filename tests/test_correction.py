"""实报更正（第二期）端到端测试。

覆盖题目规则：
* 凭窑号 + 版号 + 正确片单更正；历版实报可查（v1 初版 + 各更正版）；
* 只受理更正功能启用后首次入账的窑次（开关 + 启用时刻门槛）；
* 版号不存在 404、过期/未生效 400 且整笔退回（实报/余量/版本/流水不变）；
* 每釉单独按更正前后片数差调账（破片计入片数）；
* 窑次首次入账后已通过 /api/glazes 盘点的釉，更正不动余量；
  盘点早于首次入账则仍按片数差调账；
* 更正后 /api/schedule/next 按各窑当前实报认定；别窑合格实况保住釉对完成；
* 路径/别名路由与字段别名、422 校验、OpenAPI 暴露。
"""

from __future__ import annotations

from app import db


VALID_PLATE = {
    "plate_no": "PB-OK-01",
    "title": "秋釉标准版",
    "glaze_codes": ["G1", "G2", "G3"],
    "valid_from": "2020-01-01T00:00:00+00:00",
    "expires_at": "2099-12-31T23:59:59+00:00",
}


def glaze_remaining(client) -> dict[str, int]:
    return {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]}


def register_valid_plate(client, plate_no="PB-OK-01", **over) -> dict:
    body = dict(VALID_PLATE)
    body["plate_no"] = plate_no
    body.update(over)
    r = client.post("/api/plates", json=body)
    assert r.status_code == 200, r.text
    return r.json()["plate"]


def schedule_pair_kiln(client, codes=("G1", "G2"), stock=5, pair=None, prefix="K"):
    pair = pair or [list(codes)]
    payload = {
        "glazes": [{"code": c, "name": f"釉{c}", "remaining": stock} for c in codes],
        "pairs": pair,
        "kiln_prefix": prefix,
    }
    r = client.post("/api/schedule", json=payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["kiln_count"] == 1, data
    return data["kilns"][0]["kiln_no"]


def book(client, kiln_no, pieces, **extra):
    body = {"kiln_no": kiln_no, "pieces": pieces}
    body.update(extra)
    r = client.post("/api/reports", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def correct(client, kiln_no="K1", plate_no="PB-OK-01", pieces=None, path=False, **extra):
    pieces = pieces or []
    body = {"plate_no": plate_no, "pieces": pieces}
    body.update(extra)
    if path:
        return client.post(f"/api/reports/{kiln_no}/correct", json=body)
    body["kiln_no"] = kiln_no
    return client.post("/api/reports/correct", json=body)


# ---------------------------------------------------------------------------
# 功能开关
# ---------------------------------------------------------------------------


def test_feature_default_enabled_and_toggle(client):
    r = client.get("/api/features")
    assert r.status_code == 200
    corr = r.json()["features"]["correction"]
    assert corr["enabled"] is True
    assert corr["enabled_at"]  # 建库即记录启用时刻

    r = client.post("/api/features/correction/disable")
    assert r.status_code == 200
    assert r.json()["features"]["correction"]["enabled"] is False
    assert client.get("/api/features").json()["features"]["correction"]["enabled"] is False

    r = client.post("/api/features/correction/enable", json={})
    assert r.status_code == 200
    assert r.json()["features"]["correction"]["enabled"] is True

    # 通用别名开关
    r = client.post("/api/features/enable", json={"feature": "correction", "enabled": False})
    assert r.status_code == 200
    assert r.json()["features"]["correction"]["enabled"] is False
    r = client.post("/api/features/enable", json={"feature": "correction", "enabled": True})
    assert r.json()["features"]["correction"]["enabled"] is True

    r = client.post("/api/features/enable", json={"feature": "nope", "enabled": True})
    assert r.status_code == 400 and "nope" in r.json()["detail"]


# ---------------------------------------------------------------------------
# 版号
# ---------------------------------------------------------------------------


def test_plate_register_query_status_and_duplicate(client):
    plate = register_valid_plate(client)
    assert plate["status"] == "active" and plate["expired"] is False
    assert plate["glaze_codes"] == ["G1", "G2", "G3"]

    r = client.get("/api/plates")
    assert r.status_code == 200 and r.json()["count"] == 1
    assert r.json()["plates"][0]["plate_no"] == "PB-OK-01"

    assert client.get("/api/plates/PB-OK-01").json()["plate"]["status"] == "active"
    assert client.get("/api/plates/NO-SUCH").status_code == 404

    # 重复登记 -> 400
    r = client.post("/api/plates", json=VALID_PLATE)
    assert r.status_code == 400 and "已登记" in r.json()["detail"]

    # 过期版号状态
    expired = register_valid_plate(
        client, plate_no="PB-OLD", expires_at="2020-01-01T00:00:00+00:00"
    )
    assert expired["status"] == "expired" and expired["expired"] is True
    # 未生效版号
    future = register_valid_plate(
        client, plate_no="PB-FUTURE", valid_from="2099-01-01T00:00:00+00:00",
        expires_at="2099-12-31T23:59:59+00:00",
    )
    assert future["status"] == "not_started"


# ---------------------------------------------------------------------------
# 核心调账
# ---------------------------------------------------------------------------


def test_correction_adjusts_each_glaze_by_piece_diff_and_keeps_versions(client):
    kiln = schedule_pair_kiln(client, ("G1", "G2"), stock=5)
    assert kiln == "K1"
    register_valid_plate(client)

    # 首次实报（抄错后的入账）：G1/G2 各 1 片，均完好 -> 台账 5->4
    rep = book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "slot": 1, "intact": True},
        {"glaze_code": "G2", "zone": "A", "slot": 1, "intact": True},
    ])
    assert rep["current_version"] == 1 and rep["revision_count"] == 1
    assert glaze_remaining(client) == {"G1": 4, "G2": 4}

    # 正确片单（凭 PB-OK-01）：G1 实为 2 片（一好一破），G2 仍 1 片
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "slot": 1, "intact": True},
        {"glaze_code": "G1", "zone": "A", "slot": 2, "intact": False},
        {"glaze_code": "G2", "zone": "A", "slot": 1, "intact": True},
    ], note="G1 片数抄错，1->2")
    assert r.status_code == 200, r.text
    data = r.json()
    corr = data["correction"]
    assert corr["version_no"] == 2 and corr["plate_no"] == "PB-OK-01"
    assert corr["rolled_back"] is False

    adj = {a["glaze_code"]: a for a in corr["adjustments"]}
    assert set(adj) == {"G1", "G2"}
    g1 = adj["G1"]
    assert (g1["old_pieces"], g1["new_pieces"], g1["piece_diff"]) == (1, 2, 1)
    assert g1["adjusted"] is True and g1["balance_delta"] == -1
    assert (g1["balance_before"], g1["balance_after"]) == (4, 3)
    g2 = adj["G2"]
    assert (g2["old_pieces"], g2["new_pieces"]) == (1, 1)
    assert g2["adjusted"] is False and g2["balance_after"] == 4

    # 每釉单独余量：G1 4->3（补扣 1，含破片），G2 不变
    assert glaze_remaining(client) == {"G1": 3, "G2": 4}

    # 当前实报已整体替换为正确片单
    cur = client.get("/api/reports/K1").json()
    assert cur["current_version"] == 2 and cur["revision_count"] == 2
    assert cur["piece_count"] == 3 and cur["broken_count"] == 1
    assert sorted(p["glaze_code"] for p in cur["pieces"]) == ["G1", "G1", "G2"]
    # 当前版推导：同区完好釉色 {G1, G2} -> G1-G2 完成
    assert cur["completed_pairs_after"] == [{"a": "G1", "b": "G2"}]

    # 历版可查：摘要
    versions = client.get("/api/reports/K1/versions").json()
    assert versions["current_version"] == 2 and versions["revision_count"] == 2
    v1, v2 = versions["versions"]
    assert (v1["version_no"], v1["kind"], v1["plate_no"], v1["piece_count"]) == (1, "initial", None, 2)
    assert (v2["version_no"], v2["kind"], v2["plate_no"], v2["piece_count"]) == (2, "correction", "PB-OK-01", 3)

    # 初版原文与片单仍是抄错时的样子
    old = client.get("/api/reports/K1/versions/1").json()
    assert old["kind"] == "initial"
    assert sorted(p["glaze_code"] for p in old["pieces"]) == ["G1", "G2"]
    assert old["raw_request"]["pieces"][0]["glaze_code"] == "G1"
    new = client.get("/api/reports/K1/versions/2").json()
    assert len(new["adjustments"]) == 2
    assert new["adjustments"][0]["glaze_code"] in {"G1", "G2"}

    assert client.get("/api/reports/K1/versions/3").status_code == 404

    # 流水：首入账每片 -1（2 条 booking），更正 1 条 correction(-1, G1)
    with db.connect() as conn:
        booking = conn.execute(
            "SELECT glaze_code, delta FROM stock_movement WHERE event_type='booking' ORDER BY id"
        ).fetchall()
        correction_rows = conn.execute(
            "SELECT glaze_code, delta, revision_id FROM stock_movement "
            "WHERE event_type='correction'"
        ).fetchall()
        rev_count = conn.execute(
            "SELECT COUNT(*) c FROM firing_report_revision WHERE kiln_no='K1'"
        ).fetchone()["c"]
    assert [(r["glaze_code"], r["delta"]) for r in booking] == [("G1", -1), ("G2", -1)]
    assert [dict(r) for r in correction_rows] == [
        {"glaze_code": "G1", "delta": -1, "revision_id": corr["revision_id"]}
    ]
    assert rev_count == 2


# ---------------------------------------------------------------------------
# 过期/未知版号整笔退回
# ---------------------------------------------------------------------------


def test_expired_plate_rolls_back_entire_transaction(client):
    schedule_pair_kiln(client, ("G1", "G2"), stock=5)
    register_valid_plate(client, plate_no="PB-EXPIRED", expires_at="2020-01-01T00:00:00+00:00")
    book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    before_glazes = glaze_remaining(client)
    before_versions = client.get("/api/reports/K1/versions").json()["revision_count"]

    r = correct(client, plate_no="PB-EXPIRED", pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "过期" in detail and "整笔退回" in detail

    # 实报仍是 v1
    cur = client.get("/api/reports/K1").json()
    assert cur["current_version"] == 1 and cur["piece_count"] == 2
    assert {p["glaze_code"] for p in cur["pieces"]} == {"G1", "G2"}
    # 余量不动
    assert glaze_remaining(client) == before_glazes == {"G1": 4, "G2": 4}
    # 版本不增、无更正流水
    assert client.get("/api/reports/K1/versions").json()["revision_count"] == before_versions == 1
    with db.connect() as conn:
        n_corr = conn.execute(
            "SELECT COUNT(*) c FROM stock_movement WHERE event_type='correction'"
        ).fetchone()["c"]
        n_rev = conn.execute(
            "SELECT COUNT(*) c FROM firing_report_revision"
        ).fetchone()["c"]
    assert n_corr == 0 and n_rev == 1

    # 未知版号 / 未知窑号 -> 404；未生效版号 -> 400
    assert correct(client, plate_no="PB-GHOST", pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True}]).status_code == 404
    assert correct(client, kiln_no="K-NOPE", plate_no="PB-OK-01", pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True}]).status_code == 404
    register_valid_plate(client, plate_no="PB-FUTURE",
                         valid_from="2099-01-01T00:00:00+00:00",
                         expires_at="2099-12-31T23:59:59+00:00")
    r = correct(client, plate_no="PB-FUTURE", pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True}])
    assert r.status_code == 400 and "尚未生效" in r.json()["detail"]


# ---------------------------------------------------------------------------
# 功能启用门槛
# ---------------------------------------------------------------------------


def test_correction_requires_enabled_feature(client):
    schedule_pair_kiln(client, ("G1", "G2"), stock=5)
    register_valid_plate(client)
    book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])

    client.post("/api/features/correction/disable")
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 400 and "尚未启用" in r.json()["detail"]
    assert client.get("/api/reports/K1").json()["current_version"] == 1

    client.post("/api/features/correction/enable", json={})
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 200, r.text
    assert r.json()["correction"]["version_no"] == 2


def test_kiln_booked_before_feature_enablement_is_rejected(client):
    schedule_pair_kiln(client, ("G1", "G2"), stock=5)
    register_valid_plate(client)
    book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])

    # 把启用时刻拨到未来 => 现有 K1 的首次入账早于启用时刻
    r = client.post("/api/features/correction/enable",
                    json={"enabled_at": "2099-01-01T00:00:00+00:00"})
    assert r.status_code == 200
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 400
    assert "早于更正功能启用时间" in r.json()["detail"]
    assert client.get("/api/reports/K1").json()["current_version"] == 1
    assert glaze_remaining(client) == {"G1": 4, "G2": 4}

    # 启用时刻拨回过去 => K1 重新满足受理条件，更正成功
    r = client.post("/api/features/correction/enable",
                   json={"enabled_at": "2000-01-01T00:00:00+00:00"})
    assert r.status_code == 200
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 200, r.text
    assert r.json()["correction"]["version_no"] == 2


# ---------------------------------------------------------------------------
# 盘点锁定规则
# ---------------------------------------------------------------------------


def test_inventory_count_after_first_booking_locks_that_glaze(client):
    schedule_pair_kiln(client, ("Z1", "Z2"), stock=5)
    register_valid_plate(client, plate_no="PB-Z")
    book(client, "K1", [
        {"glaze_code": "Z1", "zone": "A", "intact": True},
        {"glaze_code": "Z2", "zone": "A", "intact": True},
    ])
    assert glaze_remaining(client) == {"Z1": 4, "Z2": 4}

    # 该窑首次入账后做盘点：Z1 实点 2 片（台账 4 -> 2）
    r = client.post("/api/glazes", json={"glazes": [
        {"code": "Z1", "name": "釉Z1", "remaining": 2},
    ]})
    assert r.status_code == 200, r.text
    counts = r.json()["inventory_counts"]
    assert len(counts) == 1
    assert counts[0]["glaze_code"] == "Z1"
    assert (counts[0]["before_remaining"], counts[0]["counted_remaining"], counts[0]["delta"]) == (4, 2, -2)
    assert glaze_remaining(client)["Z1"] == 2

    # 更正：Z1 片数 1->2（已盘点，锁定不动）；Z2 片数 1->2（未盘点，按差补扣）
    r = correct(client, plate_no="PB-Z", pieces=[
        {"glaze_code": "Z1", "zone": "A", "slot": 1, "intact": True},
        {"glaze_code": "Z1", "zone": "A", "slot": 2, "intact": False},
        {"glaze_code": "Z2", "zone": "A", "slot": 3, "intact": True},
        {"glaze_code": "Z2", "zone": "B", "slot": 1, "intact": True},
    ])
    assert r.status_code == 200, r.text
    adj = {a["glaze_code"]: a for a in r.json()["correction"]["adjustments"]}

    z1 = adj["Z1"]
    assert (z1["old_pieces"], z1["new_pieces"]) == (1, 2)
    assert z1["adjusted"] is False and z1["balance_delta"] == 0
    assert (z1["balance_before"], z1["balance_after"]) == (2, 2)
    assert z1["locked_by_inventory_count"]["counted_remaining"] == 2
    assert "盘点" in z1["reason"]

    z2 = adj["Z2"]
    assert (z2["old_pieces"], z2["new_pieces"]) == (1, 2)
    assert z2["adjusted"] is True and z2["balance_delta"] == -1
    assert (z2["balance_before"], z2["balance_after"]) == (4, 3)

    # 关键：盘点过的 Z1 余量不被更正挪动（仍为盘点值 2）；Z2 按差调账 4->3
    assert glaze_remaining(client) == {"Z1": 2, "Z2": 3}
    # 实报本身照常更新
    cur = client.get("/api/reports/K1").json()
    assert cur["piece_count"] == 4


def test_inventory_count_before_first_booking_does_not_lock(client):
    # 先盘点建档（早于 K1 首次入账）：Z1/Z2 各 10 片
    r = client.post("/api/glazes", json={"glazes": [
        {"code": "Z1", "name": "釉Z1", "remaining": 10},
        {"code": "Z2", "name": "釉Z2", "remaining": 10},
    ]})
    assert r.status_code == 200

    # 排窑（请求余片仅用于求解；已存在台账不被排窑覆盖）
    r = client.post("/api/schedule", json={
        "glazes": [{"code": "Z1", "remaining": 5}, {"code": "Z2", "remaining": 5}],
        "pairs": [["Z1", "Z2"]],
    })
    assert r.status_code == 200 and r.json()["kiln_count"] == 1
    register_valid_plate(client, plate_no="PB-Z2")

    # K1 入账各 1 片 -> 台账 10 -> 9
    book(client, "K1", [
        {"glaze_code": "Z1", "zone": "A", "intact": True},
        {"glaze_code": "Z2", "zone": "A", "intact": True},
    ])
    assert glaze_remaining(client) == {"Z1": 9, "Z2": 9}

    # 更正 Z1 1->2：盘点事件序早于首次入账事件序 => 不锁定，按差补扣
    r = correct(client, plate_no="PB-Z2", pieces=[
        {"glaze_code": "Z1", "zone": "A", "intact": True},
        {"glaze_code": "Z1", "zone": "A", "intact": True},
        {"glaze_code": "Z2", "zone": "A", "intact": True},
    ])
    assert r.status_code == 200, r.text
    adj = {a["glaze_code"]: a for a in r.json()["correction"]["adjustments"]}
    assert adj["Z1"]["adjusted"] is True and adj["Z1"]["balance_after"] == 8
    assert adj["Z2"]["adjusted"] is False
    assert glaze_remaining(client) == {"Z1": 8, "Z2": 9}


# ---------------------------------------------------------------------------
# 后续排窑按当前实报 + 别窑合格实况续算完成
# ---------------------------------------------------------------------------


def test_next_schedule_uses_corrected_reports_and_other_kiln_evidence(client):
    # 三角三对，每种 3 片 -> K1 一窑 A 区三片
    r = client.post("/api/schedule", json={
        "glazes": [
            {"code": "G1", "name": "月白", "remaining": 3},
            {"code": "G2", "name": "兔毫", "remaining": 3},
            {"code": "G3", "name": "青瓷", "remaining": 3},
        ],
        "pairs": [["G1", "G2"], ["G1", "G3"], ["G2", "G3"]],
    })
    assert r.status_code == 200 and r.json()["kilns"][0]["kiln_no"] == "K1"
    register_valid_plate(client)

    # K1 首版：三片全完好 -> 三对全完成
    book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
        {"glaze_code": "G3", "zone": "A", "intact": True},
    ])
    # 别窑 K9 仍有 G1/G2 同区完好的合格实况
    book(client, "K9", [
        {"glaze_code": "G1", "zone": "B", "intact": True},
        {"glaze_code": "G2", "zone": "B", "intact": True},
    ])
    assert {tuple(sorted((p["a"], p["b"]))) for p in client.get("/api/state").json()["completed_pairs"]} == {
        ("G1", "G2"), ("G1", "G3"), ("G2", "G3"),
    }

    # 更正 K1（凭版号）：正确片单里 G2 是破片 -> K1 不再完成 G1-G2 / G2-G3，
    # 但 G1-G2 仍由别窑 K9 的合格实况保住；G1-G3 由 K1 保住。
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": False},
        {"glaze_code": "G3", "zone": "A", "intact": True},
    ], note="G2 实为破片，更正完好情况")
    assert r.status_code == 200, r.text
    done_after_corr = {
        tuple(sorted((p["a"], p["b"]))) for p in r.json()["completed_pairs_after"]
    }
    assert done_after_corr == {("G1", "G2"), ("G1", "G3")}

    # 后续排窑按各窑当前实报认定：已完成集合同样是这两对
    nxt = client.post("/api/schedule/next", json={
        "pairs": [["G1", "G2"], ["G1", "G3"], ["G2", "G3"]]
    }).json()
    already = {tuple(sorted((p["a"], p["b"]))) for p in nxt["pairs_already_completed"]}
    assert already == {("G1", "G2"), ("G1", "G3")}
    # 仅剩 G2-G3 待排；全量台账：K1 三片 + K9 两片扣减后 G1=1/G2=1/G3=2
    assert glaze_remaining(client) == {"G1": 1, "G2": 1, "G3": 2}
    # next 响应只带待排釉色（G2/G3）
    assert {g["code"]: g["remaining"] for g in nxt["glazes"]} == {"G2": 1, "G3": 2}
    assert nxt["status"] == "complete" and nxt["kiln_count"] == 1
    assert nxt["kilns"][0]["kiln_no"] == "K2"  # 手工 K9 不占计划窑次序号

    # 再次更正 K1 恢复 G2 完好（v3）-> 三对全部恢复完成（K1 当前版 + K9 佐证）
    r = correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
        {"glaze_code": "G3", "zone": "A", "intact": True},
    ])
    assert r.status_code == 200
    assert r.json()["correction"]["version_no"] == 3
    done = {tuple(sorted((p["a"], p["b"]))) for p in r.json()["completed_pairs_after"]}
    assert done == {("G1", "G2"), ("G1", "G3"), ("G2", "G3")}
    versions = client.get("/api/reports/K1/versions").json()
    assert [v["version_no"] for v in versions["versions"]] == [1, 2, 3]
    assert [v["kind"] for v in versions["versions"]] == ["initial", "correction", "correction"]
    assert versions["versions"][1]["plate_no"] == "PB-OK-01"


# ---------------------------------------------------------------------------
# 路由别名 / 字段别名 / 校验 / OpenAPI
# ---------------------------------------------------------------------------


def test_path_and_alias_routes_and_validation(client):
    schedule_pair_kiln(client, ("G1", "G2"), stock=5)
    register_valid_plate(client)
    book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])

    # 路径窑号写法
    r = client.post("/api/reports/K1/correct", json={
        "plate_no": "PB-OK-01",
        "pieces": [
            {"glaze_code": "G1", "zone": "A", "intact": True},
            {"glaze_code": "G2", "zone": "A", "intact": True},
        ],
    })
    assert r.status_code == 200, r.text
    assert r.json()["correction"]["version_no"] == 2

    # /api/corrections 别名 + 字段别名（version_no->plate_no, piece_list->pieces）
    r = client.post("/api/corrections", json={
        "kiln_no": "K1",
        "version_no": "PB-OK-01",
        "piece_list": [
            {"glaze_code": "G1", "zone": "A", "intact": True},
            {"glaze_code": "G2", "zone": "A", "intact": True},
        ],
    })
    assert r.status_code == 200, r.text
    assert r.json()["correction"]["version_no"] == 3
    assert r.json()["correction"]["plate_no"] == "PB-OK-01"

    # /revisions 别名与 /versions 一致
    assert client.get("/api/reports/K1/revisions").json()["revision_count"] == 3

    # 复数子资源别名：GET 窑级更正列表 / POST 复数路径 / GET 全局更正列表
    r = client.get("/api/reports/K1/corrections")
    assert r.status_code == 200
    assert r.json()["count"] == 2  # v2（路径 /correct）与 v3（/api/corrections 别名）
    r = client.post("/api/reports/K1/corrections", json={
        "plate_no": "PB-OK-01",
        "pieces": [
            {"glaze_code": "G1", "zone": "A", "intact": True},
            {"glaze_code": "G2", "zone": "A", "intact": True},
        ],
    })
    assert r.status_code == 200, r.text
    assert r.json()["correction"]["version_no"] == 4
    all_corr = client.get("/api/corrections").json()
    assert all_corr["count"] >= 3
    assert all(c["kind"] == "correction" for c in all_corr["corrections"])
    assert client.get("/api/reports/K-NOPE/corrections").status_code == 404

    # 校验失败 -> 422
    assert client.post("/api/reports/correct", json={
        "kiln_no": "K1", "plate_no": "PB-OK-01", "pieces": []
    }).status_code == 422
    assert client.post("/api/reports/correct", json={
        "kiln_no": "K1", "pieces": [{"glaze_code": "G1", "zone": "A", "intact": True}]
    }).status_code == 422
    assert client.post("/api/reports/correct", json={
        "kiln_no": "K1", "plate_no": "PB-OK-01",
        "pieces": [{"glaze_code": "G1", "zone": "C", "intact": True}],
    }).status_code == 422
    assert client.post("/api/reports/correct", json={
        "plate_no": "PB-OK-01",
        "pieces": [{"glaze_code": "G1", "zone": "A", "intact": True}],
    }).status_code == 422
    assert client.post("/api/plates", json={"plate_no": ""}).status_code == 422

    # OpenAPI 暴露新路径
    spec = client.get("/openapi.json").json()["paths"]
    for path in [
        "/api/reports/correct", "/api/reports/{kiln_no}/correct",
        "/api/reports/{kiln_no}/corrections",
        "/api/corrections", "/api/reports/{kiln_no}/versions",
        "/api/plates", "/api/features",
        "/api/features/correction/enable",
    ]:
        assert path in spec, path
    assert client.get("/docs").status_code == 200


def test_reset_clears_correction_data_and_reseeds_feature(client):
    schedule_pair_kiln(client, ("G1", "G2"), stock=5)
    register_valid_plate(client)
    book(client, "K1", [
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    correct(client, pieces=[
        {"glaze_code": "G1", "zone": "A", "intact": True},
        {"glaze_code": "G2", "zone": "A", "intact": True},
    ])
    assert client.get("/api/state").json()["revision_count_total"] == 2

    r = client.post("/api/reset")
    assert r.status_code == 200 and r.json()["reset"] is True
    state = client.get("/api/state").json()
    assert state["counts"] == {"glazes": 0, "reports": 0, "completed_pairs": 0, "plans": 0}
    assert state["revision_count_total"] == 0
    assert state["plates"] == []
    # 重置后功能恢复默认启用（新的启用时刻），可直接开始新一轮演示
    assert state["features"]["correction"]["enabled"] is True
    # 旧窑号查询 404
    assert client.get("/api/reports/K1").status_code == 404
