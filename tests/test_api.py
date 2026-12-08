"""API 端到端测试：排窑 -> 实报（幂等/扣余量/完成判定）-> 后续排窑 -> 状态。"""


def triangle_payload(remaining=2):
    return {
        "glazes": [
            {"code": "G1", "name": "月白", "remaining": remaining},
            {"code": "G2", "name": "兔毫", "remaining": remaining},
            {"code": "G3", "name": "青瓷", "remaining": remaining},
        ],
        "pairs": [["G1", "G2"], ["G1", "G3"], ["G2", "G3"]],
    }


def test_health_docs_and_home(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/docs")
    assert r.status_code == 200
    assert "swagger" in r.text.lower()

    r = client.get("/")
    assert r.status_code == 200
    assert "试釉排窑" in r.text

    r = client.get("/openapi.json")
    assert r.status_code == 200
    assert "/api/schedule" in r.json()["paths"]


def test_schedule_returns_minimum_plan_and_persists(client):
    r = client.post("/api/schedule", json=triangle_payload(remaining=2))
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "complete"
    assert data["kiln_count"] == 1
    assert data["plan_id"] == 1
    kiln = data["kilns"][0]
    assert kiln["kiln_no"] == "K1"
    assert kiln["seq"] == 1
    assert kiln["zone_1"]["piece_count"] == 3
    assert {p["glaze_code"] for p in kiln["zone_1"]["pieces"]} == {"G1", "G2", "G3"}
    assert kiln["zone_2"]["piece_count"] == 0
    assert len(data["pairs_covered_by_plan"]) == 3
    assert {u["glaze_code"]: u["remaining_after_plan"] for u in data["usage"]} == {
        "G1": 1, "G2": 1, "G3": 1,
    }

    plan = client.get("/api/plans/1").json()
    assert plan["status"] == "complete"
    assert plan["kiln_count"] == 1
    assert len(plan["kilns"][0]["pieces"]) == 3


def test_full_loop_report_idempotent_and_next_schedule(client):
    # 1) 首次排窑：三角三对，每种 2 片 -> 1 窑 K1
    r = client.post("/api/schedule", json=triangle_payload(2))
    assert r.status_code == 200
    assert r.json()["kilns"][0]["kiln_no"] == "K1"

    # 2) 出窑实报：K1 一区三片，G2 破片；分区用 "A" 写法验证归一化
    report_body = {
        "kiln_no": "K1",
        "note": "第一窑",
        "pieces": [
            {"glaze_code": "G1", "zone": "A", "slot": 1, "intact": True},
            {"glaze_code": "G2", "zone": "A", "slot": 2, "intact": False},
            {"glaze_code": "G3", "zone": "A", "slot": 3, "intact": True},
        ],
    }
    r = client.post("/api/reports", json=report_body)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["idempotent_replay"] is False
    assert rep["booked_once"] is True
    assert rep["piece_count"] == 3
    assert rep["intact_count"] == 2
    assert rep["broken_count"] == 1
    # 破片也扣余量：每釉 2 -> 1
    assert {d["glaze_code"]: d["remaining_now"] for d in rep["deductions"]} == {
        "G1": 1, "G2": 1, "G3": 1,
    }
    # 只有同窑同区且都完好的 G1-G3 完成
    assert rep["completed_pairs_after"] == [{"a": "G1", "b": "G3"}]

    # 台账已扣
    glazes = {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]}
    assert glazes == {"G1": 1, "G2": 1, "G3": 1}

    # 3) 同窑号重复提交：幂等，不重复入账
    r = client.post("/api/reports", json=report_body)
    assert r.status_code == 200
    replay = r.json()
    assert replay["idempotent_replay"] is True
    assert replay["booked_once"] is False
    glazes = {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]}
    assert glazes == {"G1": 1, "G2": 1, "G3": 1}

    # 原始实况照存
    from app import db
    with db.connect() as conn:
        raw = db.get_report_row(conn, "K1")["raw_json"]
        assert "G2" in raw and "false" in raw

    # 4) 后续排窑以实报为准：剩余 G1-G2、G2-G3，台账各 1 片 -> 再一窑 K2 三角
    r = client.post("/api/schedule/next", json={"pairs": triangle_payload()["pairs"]})
    assert r.status_code == 200, r.text
    nxt = r.json()
    assert nxt["status"] == "complete"
    assert nxt["kiln_count"] == 1
    assert nxt["pairs_already_completed"] == [{"a": "G1", "b": "G3"}]
    assert nxt["kilns"][0]["kiln_no"] == "K2"  # 全局窑次单调，不与 K1 撞号
    assert {p["glaze_code"] for p in nxt["kilns"][0]["zone_1"]["pieces"]} == {
        "G1", "G2", "G3"
    }

    # 5) K2 全部完好登记 -> 三对全部完成
    r = client.post("/api/reports", json={
        "kiln_no": "K2",
        "plan_id": nxt["plan_id"],
        "pieces": [
            {"glaze_code": "G1", "zone": 1, "intact": True},
            {"glaze_code": "G2", "zone": 1, "intact": True},
            {"glaze_code": "G3", "zone": 1, "intact": True},
        ],
    })
    assert r.status_code == 200
    assert {tuple(sorted(p.values())) for p in r.json()["completed_pairs_after"]} == {
        ("G1", "G2"), ("G1", "G3"), ("G2", "G3"),
    }

    # 6) 再排：无需开窑
    r = client.post("/api/schedule/next", json={"pairs": triangle_payload()["pairs"]})
    assert r.status_code == 200
    done = r.json()
    assert done["status"] == "all_done"
    assert done["kiln_count"] == 0
    assert len(done["pairs_already_completed"]) == 3

    state = client.get("/api/state").json()
    assert state["counts"]["reports"] == 2
    assert state["counts"]["completed_pairs"] == 3
    assert state["counts"]["plans"] == 3
    glazes = {g["code"]: g["remaining"] for g in state["glazes"]}
    assert glazes == {"G1": 0, "G2": 0, "G3": 0}


def test_shortage_listed_when_stock_insufficient(client):
    payload = {
        "glazes": [{"code": "G1", "remaining": 2}]
        + [{"code": f"G{i}", "remaining": 1} for i in range(2, 7)],
        "pairs": [["G1", f"G{i}"] for i in range(2, 7)],
    }
    r = client.post("/api/schedule", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "partial"
    assert data["kiln_count"] == 2
    assert len(data["pairs_missing"]) == 1
    missing = data["pairs_missing"][0]
    assert missing["a"] == "G1"
    assert missing["b"] in {f"G{i}" for i in range(2, 7)}
    assert missing["reason"]
    # 方案内用量不超余量
    for u in data["usage"]:
        assert u["planned_pieces"] <= u["stock_before"]


def test_actual_zones_govern_completion_and_warn_on_violation(client):
    # 两对独立釉：最优一窑两区 A={G1,G2} B={G3,G4}
    payload = {
        "glazes": [
            {"code": "G1", "remaining": 2}, {"code": "G2", "remaining": 2},
            {"code": "G3", "remaining": 2}, {"code": "G4", "remaining": 2},
        ],
        "pairs": [["G1", "G2"], ["G3", "G4"]],
    }
    plan = client.post("/api/schedule", json=payload).json()
    assert plan["kiln_count"] == 1

    # 实际把 4 片都放进 A 区（超过每区 3 片，实况照存并告警），全部完好
    r = client.post("/api/reports", json={
        "kiln_no": "K1",
        "pieces": [
            {"glaze_code": "G1", "zone": "A", "intact": True},
            {"glaze_code": "G2", "zone": "A", "intact": True},
            {"glaze_code": "G3", "zone": "A", "intact": True},
            {"glaze_code": "G4", "zone": "A", "intact": True},
        ],
    })
    assert r.status_code == 200
    rep = r.json()
    assert any("超过每区最多 3 片" in w for w in rep["warnings"])
    done = {tuple(sorted((p["a"], p["b"]))) for p in rep["completed_pairs_after"]}
    assert ("G1", "G2") in done and ("G3", "G4") in done

    nxt = client.post("/api/schedule/next", json={"pairs": payload["pairs"]}).json()
    assert nxt["status"] == "all_done"


def test_report_validation_and_404(client):
    r = client.post("/api/reports", json={
        "kiln_no": "KX",
        "pieces": [{"glaze_code": "G1", "zone": "C", "intact": True}],
    })
    assert r.status_code == 422

    r = client.post("/api/reports", json={"kiln_no": "KX", "pieces": []})
    assert r.status_code == 422

    r = client.get("/api/reports/NOPE")
    assert r.status_code == 404


def test_schedule_validation_errors(client):
    # 超过 6 种釉
    r = client.post("/api/schedule", json={
        "glazes": [{"code": f"G{i}", "remaining": 1} for i in range(7)],
        "pairs": [],
    })
    assert r.status_code == 422

    # 釉对引用未提供的釉 -> 400 中文错误
    r = client.post("/api/schedule", json={
        "glazes": [{"code": "G1", "remaining": 1}, {"code": "G2", "remaining": 1}],
        "pairs": [["G1", "G9"]],
    })
    assert r.status_code == 400
    assert "G9" in r.json()["detail"]

    # 同釉对
    r = client.post("/api/schedule", json={
        "glazes": [{"code": "G1", "remaining": 1}],
        "pairs": [["G1", "G1"]],
    })
    assert r.status_code == 400

    # 负余量
    r = client.post("/api/schedule", json={
        "glazes": [{"code": "G1", "remaining": -1}],
        "pairs": [],
    })
    assert r.status_code == 422


def test_pair_input_shapes_and_inventory_reset(client):
    # 字符串釉对 + 对象釉对混用
    r = client.post("/api/schedule", json={
        "glazes": [
            {"code": "G1", "name": "A", "remaining": 1},
            {"code": "G2", "name": "B", "remaining": 1},
            {"code": "G3", "name": "C", "remaining": 1},
        ],
        "pairs": ["G1-G2", {"a": "G2", "b": "G3"}],
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "complete"
    assert data["kiln_count"] == 1  # 必须同一区三角才能在一窑内覆盖两对
    assert {p["glaze_code"] for p in data["kilns"][0]["zone_1"]["pieces"]} == {
        "G1", "G2", "G3"
    }

    # 库存登记接口
    r = client.post("/api/glazes", json={"glazes": [
        {"code": "I1", "name": "釉一", "remaining": 5},
        {"code": "I2", "name": "釉二", "remaining": 0},
    ]})
    assert r.status_code == 200
    glazes = {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]}
    assert glazes["I1"] == 5 and glazes["I2"] == 0

    # 重置
    r = client.post("/api/reset")
    assert r.status_code == 200
    assert r.json()["reset"] is True
    state = client.get("/api/state").json()
    assert state["counts"] == {
        "glazes": 0, "reports": 0, "completed_pairs": 0, "plans": 0
    }
