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

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n自测结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    if failed:
        print("失败项：", [name for name, _, _ in failed])
        return 1
    print("全部关键流程自测通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
