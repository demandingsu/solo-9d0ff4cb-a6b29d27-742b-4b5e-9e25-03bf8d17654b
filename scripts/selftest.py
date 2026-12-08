#!/usr/bin/env python3
"""关键流程自测脚本（不依赖 pytest）。

用法（依赖已安装时）：
    PYTHONPATH=/tmp/pydeps:/workspace python3 scripts/selftest.py
或在装好 requirements.txt 的环境中：
    python3 scripts/selftest.py

它会在临时 SQLite 库上用 FastAPI TestClient 跑完整业务闭环，
逐步打印结果；任何断言失败都会以非零码退出。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在导入 app 之前指定独立临时库
_TMP = tempfile.mkdtemp(prefix="kiln-selftest-")
os.environ["APP_DB"] = os.path.join(_TMP, "selftest.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail else ""))


def show(title: str, payload: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:2400])


def main() -> int:
    with TestClient(app) as client:
        # 0. 健康与文档
        r = client.get("/health")
        check("GET /health 200", r.status_code == 200 and r.json()["status"] == "ok", r.text)
        check("GET /docs 可访问", client.get("/docs").status_code == 200)

        # 1. 三角对照 + 每种 2 片：1 窑一个三区
        body = {
            "glazes": [
                {"code": "G1", "name": "月白", "remaining": 2},
                {"code": "G2", "name": "兔毫", "remaining": 2},
                {"code": "G3", "name": "青瓷", "remaining": 2},
            ],
            "pairs": [["G1", "G2"], ["G1", "G3"], ["G2", "G3"]],
        }
        r = client.post("/api/schedule", json=body)
        plan = r.json()
        show("POST /api/schedule 三角三对（每种余片2）", plan)
        check("首次排窑 200", r.status_code == 200, r.text)
        check("最少窑次=1", plan["kiln_count"] == 1, f"kiln_count={plan['kiln_count']}")
        k1 = plan["kilns"][0]
        check("K1 一区三片且为 G1/G2/G3",
              k1["kiln_no"] == "K1" and k1["zone_1"]["piece_count"] == 3
              and {p["glaze_code"] for p in k1["zone_1"]["pieces"]} == {"G1", "G2", "G3"},
              k1["kiln_no"])
        check("K1 二区为空", k1["zone_2"]["piece_count"] == 0)

        # 2. K1 实报：G2 破片
        report1 = {
            "kiln_no": "K1",
            "pieces": [
                {"glaze_code": "G1", "zone": "A", "intact": True},
                {"glaze_code": "G2", "zone": "A", "intact": False},
                {"glaze_code": "G3", "zone": "A", "intact": True},
            ],
        }
        r = client.post("/api/reports", json=report1)
        rep1 = r.json()
        show("POST /api/reports K1（G2 破片）", rep1)
        check("实报首次入账", r.status_code == 200 and rep1["idempotent_replay"] is False)
        check("破片也扣余量：各釉 2->1",
              {d["glaze_code"]: d["remaining_now"] for d in rep1["deductions"]}
              == {"G1": 1, "G2": 1, "G3": 1})
        check("仅 G1-G3 完成（同区且完好）",
              rep1["completed_pairs_after"] == [{"a": "G1", "b": "G3"}],
              str(rep1["completed_pairs_after"]))

        # 3. 同窑号重复提交
        r = client.post("/api/reports", json=report1)
        replay = r.json()
        glazes = {g["code"]: g["remaining"] for g in client.get("/api/glazes").json()["glazes"]}
        check("同窑号幂等：replay=True", replay["idempotent_replay"] is True)
        check("幂等不重复扣余量（仍各 1）", glazes == {"G1": 1, "G2": 1, "G3": 1}, str(glazes))

        # 4. 后续排窑
        r = client.post("/api/schedule/next", json={"pairs": body["pairs"]})
        nxt = r.json()
        show("POST /api/schedule/next（实报后剩余两对）", nxt)
        check("后续排窑识别已完成 G1-G3",
              nxt["pairs_already_completed"] == [{"a": "G1", "b": "G3"}])
        check("剩余两对再排 1 窑且窑号 K2",
              nxt["status"] == "complete" and nxt["kiln_count"] == 1
              and nxt["kilns"][0]["kiln_no"] == "K2",
              f"status={nxt['status']} kiln_no={nxt['kilns'][0]['kiln_no'] if nxt['kilns'] else None}")

        # 5. K2 全完好 -> 全部完成
        r = client.post("/api/reports", json={
            "kiln_no": "K2",
            "pieces": [
                {"glaze_code": "G1", "zone": 1, "intact": True},
                {"glaze_code": "G2", "zone": 1, "intact": True},
                {"glaze_code": "G3", "zone": 1, "intact": True},
            ],
        })
        check("K2 实报 200", r.status_code == 200, r.text)
        r = client.post("/api/schedule/next", json={"pairs": body["pairs"]})
        final = r.json()
        check("第三次排窑 all_done / 0 窑",
              final["status"] == "all_done" and final["kiln_count"] == 0, final["status"])
        state = client.get("/api/state").json()
        check("状态汇总：2 报告 / 3 完成对 / 3 计划",
              state["counts"] == {"glazes": 3, "reports": 2, "completed_pairs": 3, "plans": 3},
              str(state["counts"]))
        check("终态余量全 0",
              {g["code"]: g["remaining"] for g in state["glazes"]}
              == {"G1": 0, "G2": 0, "G3": 0})

        # 6. 余料排不齐 -> 列出尚缺对照
        shortage = {
            "glazes": [{"code": "G1", "remaining": 2}]
            + [{"code": f"G{i}", "remaining": 1} for i in range(2, 7)],
            "pairs": [["G1", f"G{i}"] for i in range(2, 7)],
        }
        r = client.post("/api/schedule", json=shortage)
        miss = r.json()
        show("余料不足场景（G1 仅 2 片 vs 5 个对照）", miss)
        check("余料不足 status=partial 且列出 1 个尚缺对照",
              miss["status"] == "partial" and len(miss["pairs_missing"]) == 1
              and bool(miss["pairs_missing"][0]["reason"]),
              str(miss["pairs_missing"]))

        # 7. 错误输入
        check("未知釉对引用返回 400",
              client.post("/api/schedule", json={
                  "glazes": [{"code": "G1", "remaining": 1}],
                  "pairs": [["G1", "X"]]}).status_code == 400)
        check("非法分区返回 422",
              client.post("/api/reports", json={
                  "kiln_no": "K9", "pieces": [{"glaze_code": "G1", "zone": "C", "intact": True}]
              }).status_code == 422)
        check("未知窑号查询 404", client.get("/api/reports/nope").status_code == 404)

        # 8. 实报更正：功能开关 / 版号 / 调账 / 历版 / 过期退回 / 盘点锁定
        feat = client.get("/api/features").json()["features"]["correction"]
        check("更正功能默认启用且记录启用时刻",
              feat["enabled"] is True and bool(feat["enabled_at"]), str(feat))

        r = client.post("/api/plates", json={
            "plate_no": "PB-SELF-OK", "title": "自测有效版",
            "valid_from": "2020-01-01T00:00:00+00:00",
            "expires_at": "2099-12-31T23:59:59+00:00",
            "glaze_codes": ["C1", "C2"],
        })
        check("登记有效版号 200 / status=active",
              r.status_code == 200 and r.json()["plate"]["status"] == "active", r.text[:200])
        r = client.post("/api/plates", json={
            "plate_no": "PB-SELF-OLD", "expires_at": "2020-01-01T00:00:00+00:00",
        })
        check("登记过期版号并识别 status=expired",
              r.status_code == 200 and r.json()["plate"]["status"] == "expired")
        check("查询未知版号 404", client.get("/api/plates/NOPE").status_code == 404)

        # C1/C2 各 5 片一对 -> 一个新窑
        r = client.post("/api/schedule", json={
            "glazes": [
                {"code": "C1", "name": "瓷一", "remaining": 5},
                {"code": "C2", "name": "瓷二", "remaining": 5},
            ],
            "pairs": [["C1", "C2"]],
        })
        cs = r.json()
        ckiln = cs["kilns"][0]["kiln_no"] if r.status_code == 200 and cs.get("kilns") else None
        check("更正场景排窑成功（1 窑）", r.status_code == 200 and cs["kiln_count"] == 1 and bool(ckiln),
              f"kiln={ckiln}")

        r = client.post("/api/reports", json={
            "kiln_no": ckiln,
            "pieces": [
                {"glaze_code": "C1", "zone": "A", "intact": True},
                {"glaze_code": "C2", "zone": "A", "intact": True},
            ],
        })
        check("更正前首版实报入账", r.status_code == 200 and r.json()["current_version"] == 1)
        cglazes = {g["code"]: g["remaining"]
                   for g in client.get("/api/glazes").json()["glazes"] if g["code"] in ("C1", "C2")}
        check("首版扣减后 C1/C2 各 4", cglazes == {"C1": 4, "C2": 4}, str(cglazes))

        # 凭有效版号更正：C1 片数 1->2（一好一破），C2 仍 1
        r = client.post("/api/reports/correct", json={
            "kiln_no": ckiln, "plate_no": "PB-SELF-OK", "note": "C1 片数抄错",
            "pieces": [
                {"glaze_code": "C1", "zone": "A", "slot": 1, "intact": True},
                {"glaze_code": "C1", "zone": "A", "slot": 2, "intact": False},
                {"glaze_code": "C2", "zone": "A", "slot": 1, "intact": True},
            ],
        })
        corr = r.json() if r.status_code == 200 else {}
        show("POST /api/reports/correct（C1 1->2）", corr)
        cadj = {a["glaze_code"]: a for a in corr.get("correction", {}).get("adjustments", [])}
        check("更正 200 且版本号=2", r.status_code == 200 and corr.get("correction", {}).get("version_no") == 2,
              r.text[:300])
        check("C1 按片数差调账 -1（4->3，破片计入）",
              cadj.get("C1", {}).get("balance_delta") == -1
              and cadj["C1"].get("balance_after") == 3, str(cadj.get("C1")))
        check("C2 片数未变不调账（仍 4）",
              cadj.get("C2", {}).get("adjusted") is False and cadj["C2"].get("balance_after") == 4)
        cglazes = {g["code"]: g["remaining"]
                   for g in client.get("/api/glazes").json()["glazes"] if g["code"] in ("C1", "C2")}
        check("更正后台账 C1=3 / C2=4（每釉单独算）", cglazes == {"C1": 3, "C2": 4}, str(cglazes))
        cur = client.get(f"/api/reports/{ckiln}").json()
        check("当前实报替换为正确片单（3 片含 1 破，version=2）",
              cur["piece_count"] == 3 and cur["broken_count"] == 1 and cur["current_version"] == 2)
        vers = client.get(f"/api/reports/{ckiln}/versions").json()
        check("历版可查：v1 初版 + v2 更正",
              [v["version_no"] for v in vers["versions"]] == [1, 2]
              and vers["versions"][0]["kind"] == "initial"
              and vers["versions"][1]["plate_no"] == "PB-SELF-OK", str(vers))
        v1 = client.get(f"/api/reports/{ckiln}/versions/1").json()
        check("v1 保留抄错时原始片单（C1/C2 各 1）",
              sorted(p["glaze_code"] for p in v1["pieces"]) == ["C1", "C2"])

        # 过期版号更正 -> 400 整笔退回（当前仍是 v2，余量不变）
        r = client.post("/api/reports/correct", json={
            "kiln_no": ckiln, "plate_no": "PB-SELF-OLD",
            "pieces": [{"glaze_code": "C1", "zone": "A", "intact": True}],
        })
        check("过期版号更正返回 400 且提示整笔退回",
              r.status_code == 400 and "过期" in r.json().get("detail", "")
              and "整笔退回" in r.json().get("detail", ""), r.text[:200])
        cur = client.get(f"/api/reports/{ckiln}").json()
        cglazes = {g["code"]: g["remaining"]
                   for g in client.get("/api/glazes").json()["glazes"] if g["code"] in ("C1", "C2")}
        check("过期退回后实报仍 v2 / 余量 C1=3 C2=4",
              cur["current_version"] == 2 and cglazes == {"C1": 3, "C2": 4},
              f"v={cur['current_version']} glazes={cglazes}")

        # 盘点锁定：D1 首入账后经 /api/glazes 盘点 -> 更正不动 D1 余量；D2 照常调账
        r = client.post("/api/schedule", json={
            "glazes": [{"code": "D1", "name": "瓷丁一", "remaining": 5},
                       {"code": "D2", "name": "瓷丁二", "remaining": 5}],
            "pairs": [["D1", "D2"]],
        })
        dkiln = r.json()["kilns"][0]["kiln_no"]
        client.post("/api/reports", json={"kiln_no": dkiln, "pieces": [
            {"glaze_code": "D1", "zone": "A", "intact": True},
            {"glaze_code": "D2", "zone": "A", "intact": True},
        ]})
        r = client.post("/api/glazes", json={"glazes": [
            {"code": "D1", "name": "瓷丁一", "remaining": 2}]})
        check("盘点实点数登记成功（D1 4->2）",
              r.status_code == 200 and r.json()["inventory_counts"][0]["counted_remaining"] == 2)
        r = client.post("/api/reports/correct", json={
            "kiln_no": dkiln, "plate_no": "PB-SELF-OK",
            "pieces": [
                {"glaze_code": "D1", "zone": "A", "intact": True},
                {"glaze_code": "D1", "zone": "A", "intact": False},
                {"glaze_code": "D2", "zone": "A", "intact": True},
                {"glaze_code": "D2", "zone": "B", "intact": True},
            ],
        })
        dcorr = r.json() if r.status_code == 200 else {}
        dadj = {a["glaze_code"]: a for a in dcorr.get("correction", {}).get("adjustments", [])}
        check("盘点过的 D1 更正不动余量（锁定 2）",
              r.status_code == 200 and dadj.get("D1", {}).get("adjusted") is False
              and dadj["D1"].get("balance_after") == 2
              and bool(dadj["D1"].get("locked_by_inventory_count")), str(dadj.get("D1")))
        check("未盘点的 D2 按片数差调账（4->3）",
              dadj.get("D2", {}).get("adjusted") is True and dadj["D2"].get("balance_after") == 3,
              str(dadj.get("D2")))
        dglazes = {g["code"]: g["remaining"]
                   for g in client.get("/api/glazes").json()["glazes"] if g["code"] in ("D1", "D2")}
        check("锁定规则终态 D1=2 / D2=3", dglazes == {"D1": 2, "D2": 3}, str(dglazes))

        # 停用更正功能后更正被拒
        client.post("/api/features/correction/disable")
        r = client.post("/api/reports/correct", json={
            "kiln_no": ckiln, "plate_no": "PB-SELF-OK",
            "pieces": [{"glaze_code": "C1", "zone": "A", "intact": True}],
        })
        check("功能停用后更正 400", r.status_code == 400 and "尚未启用" in r.json().get("detail", ""))
        client.post("/api/features/correction/enable", json={})

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n自测结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    if failed:
        print("失败项：", [name for name, _, _ in failed])
        return 1
    print("全部关键流程自测通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
