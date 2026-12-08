#!/usr/bin/env bash
# 对正在运行的服务做 curl 端到端演示。
# 用法：
#   1) 启动服务：docker compose up --build   或   uvicorn app.main:app --port 8000
#   2) bash scripts/demo_flow.sh [BASE_URL]
set -euo pipefail

BASE_URL="${1:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"
CURL="curl -sS --fail-with-body"

pp() { "$PY" -m json.tool; }

echo "### 0. 健康检查 $BASE_URL/health"
$CURL "$BASE_URL/health" | pp

echo; echo "### 1. 清空历史演示数据（POST /api/reset）"
$CURL -X POST "$BASE_URL/api/reset" | pp

echo; echo "### 2. 排窑：G1/G2/G3 各 2 片，三对三角对照（期望 1 窑，一区三片）"
SCHED=$($CURL -X POST "$BASE_URL/api/schedule" -H 'Content-Type: application/json' -d '{
  "glazes": [
    {"code":"G1","name":"月白","remaining":2},
    {"code":"G2","name":"兔毫","remaining":2},
    {"code":"G3","name":"青瓷","remaining":2}
  ],
  "pairs": [["G1","G2"],["G1","G3"],["G2","G3"]]
}')
echo "$SCHED" | pp
K1_NO=$(echo "$SCHED" | "$PY" -c 'import sys,json;print(json.load(sys.stdin)["kilns"][0]["kiln_no"])')
echo ">> 生成窑号：$K1_NO"

echo; echo "### 3. 出窑实报 $K1_NO：G2 破片（破片也扣余量）"
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' -d "{
  \"kiln_no\": \"$K1_NO\",
  \"pieces\": [
    {\"glaze_code\":\"G1\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"G2\",\"zone\":\"A\",\"intact\":false},
    {\"glaze_code\":\"G3\",\"zone\":\"A\",\"intact\":true}
  ]
}" | pp

echo; echo "### 4. 同一窑号重复提交（期望幂等，余量不再扣减）"
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' -d "{
  \"kiln_no\": \"$K1_NO\",
  \"pieces\": [
    {\"glaze_code\":\"G1\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"G2\",\"zone\":\"A\",\"intact\":false},
    {\"glaze_code\":\"G3\",\"zone\":\"A\",\"intact\":true}
  ]
}" | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print("idempotent_replay =", d["idempotent_replay"])'

echo; echo "### 5. 以实报为准排剩余对照（期望 K2 一窑补齐 G1-G2/G2-G3，已完成 G1-G3）"
$CURL -X POST "$BASE_URL/api/schedule/next" -H 'Content-Type: application/json' -d '{
  "pairs": [["G1","G2"],["G1","G3"],["G2","G3"]]
}' | pp

echo; echo "### 6. 登记 K2 全部完好"
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' -d '{
  "kiln_no":"K2",
  "pieces":[
    {"glaze_code":"G1","zone":1,"intact":true},
    {"glaze_code":"G2","zone":1,"intact":true},
    {"glaze_code":"G3","zone":1,"intact":true}
  ]
}' | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print("completed_pairs_after =", d["completed_pairs_after"])'

echo; echo "### 7. 再次后续排窑（期望 all_done，0 窑）"
$CURL -X POST "$BASE_URL/api/schedule/next" -H 'Content-Type: application/json' -d '{
  "pairs": [["G1","G2"],["G1","G3"],["G2","G3"]]
}' | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print("status =", d["status"], "| kiln_count =", d["kiln_count"])'

echo; echo "### 8. 余料不足场景：G1 仅 2 片却要对照 5 种釉（期望 partial + pairs_missing）"
$CURL -X POST "$BASE_URL/api/schedule" -H 'Content-Type: application/json' -d '{
  "glazes": [
    {"code":"G1","remaining":2},
    {"code":"G2","remaining":1},{"code":"G3","remaining":1},
    {"code":"G4","remaining":1},{"code":"G5","remaining":1},{"code":"G6","remaining":1}
  ],
  "pairs": [["G1","G2"],["G1","G3"],["G1","G4"],["G1","G5"],["G1","G6"]]
}' | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print("status =",d["status"],"| kilns =",d["kiln_count"],"| missing =",[(m["a"],m["b"]) for m in d["pairs_missing"]]); print("reason:", d["pairs_missing"][0]["reason"] if d["pairs_missing"] else "-")'

echo; echo "### 9. 总状态 GET /api/state"
$CURL "$BASE_URL/api/state" | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps(d["counts"], ensure_ascii=False)); print("glazes:", [(g["code"],g["remaining"]) for g in d["glazes"]])'

echo; echo "演示完成。交互式文档：$BASE_URL/docs"
