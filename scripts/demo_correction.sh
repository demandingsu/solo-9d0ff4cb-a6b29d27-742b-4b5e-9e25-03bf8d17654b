#!/usr/bin/env bash
# 实报更正功能的 curl 端到端演示 + 关键断言（对运行中的服务执行）。
#
# 用法：
#   docker compose up --build          # 或：uvicorn app.main:app --port 8000
#   bash scripts/demo_correction.sh [BASE_URL]
#
# 覆盖：健康检查 -> 重置 -> 功能开关 -> 版号登记（有效/过期）->
#   场景A 片数抄错按差调账 + 历版可查 -> 过期版号整笔退回 ->
#   场景B 首次入账后盘点锁定釉量 -> 场景C 别窑合格实况保住釉对完成 ->
#   后续排窑按当前实报认定 -> 停用开关拒绝更正 -> 总状态。
# 任何断言失败立即以非零码退出。
set -euo pipefail

BASE_URL="${1:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"
TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD"' EXIT

PASS_N=0
FAIL_N=0

# req METHOD PATH [JSON_BODY] -> 响应体写入 $TMPD/last.json，stdout 输出 HTTP 状态码
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -o "$TMPD/last.json" -w '%{http_code}' -X "$method" \
      "$BASE_URL$path" -H 'Content-Type: application/json' -d "$body"
  else
    curl -sS -o "$TMPD/last.json" -w '%{http_code}' -X "$method" "$BASE_URL$path"
  fi
}

# pyeval "python 表达式（d 为 last.json）"
pyeval() {
  "$PY" -c 'import json,sys
d=json.load(open(sys.argv[1], encoding="utf-8"))
print(eval(sys.argv[2], {"d": d}))' "$TMPD/last.json" "$1"
}

check_eq() { # 描述 表达式 期望值
  local desc="$1" expr="$2" expected="$3" val
  val="$(pyeval "$expr" 2>/dev/null || true)"
  if [ "$val" = "$expected" ]; then
    echo "[PASS] $desc => $val"; PASS_N=$((PASS_N + 1))
  else
    echo "[FAIL] $desc: 期望 [$expected]，实际 [$val]"
    echo "       响应：$(head -c 600 "$TMPD/last.json")"
    FAIL_N=$((FAIL_N + 1)); exit 1
  fi
}

check_code() { # 描述 期望状态码 实际码
  local desc="$1" expected="$2" actual="$3"
  if [ "$actual" = "$expected" ]; then
    echo "[PASS] $desc => HTTP $actual"; PASS_N=$((PASS_N + 1))
  else
    echo "[FAIL] $desc: 期望 HTTP $expected，实际 HTTP $actual"
    echo "       响应：$(head -c 600 "$TMPD/last.json")"
    FAIL_N=$((FAIL_N + 1)); exit 1
  fi
}

pp() { "$PY" -m json.tool "$TMPD/last.json" 2>/dev/null | head -60 || cat "$TMPD/last.json"; }

echo "### 0. 健康检查 $BASE_URL/health"
code="$(req GET /health)"; check_code "健康检查" 200 "$code"
pp

echo; echo "### 1. 重置演示数据 POST /api/reset"
code="$(req POST /api/reset)"; check_code "重置" 200 "$code"

echo; echo "### 2. 功能开关 GET /api/features（新库默认启用，记录启用时刻）"
code="$(req GET /api/features)"; check_code "功能状态" 200 "$code"
check_eq "更正功能默认启用" "d['features']['correction']['enabled']" "True"
check_eq "启用时刻已记录" "bool(d['features']['correction']['enabled_at'])" "True"

echo; echo "### 3. 登记版号：有效 PB-DEMO-OK 与过期 PB-DEMO-OLD"
code="$(req POST /api/plates '{
  "plate_no":"PB-DEMO-OK","title":"秋釉演示版","glaze_codes":["C1","C2"],
  "valid_from":"2020-01-01T00:00:00+00:00","expires_at":"2099-12-31T23:59:59+00:00",
  "note":"demo"
}')"
check_code "登记有效版号" 200 "$code"
check_eq "有效版号 status=active" "d['plate']['status']" "active"

code="$(req POST /api/plates '{
  "plate_no":"PB-DEMO-OLD","title":"过期旧版","expires_at":"2020-01-01T00:00:00+00:00"
}')"
check_code "登记过期版号" 200 "$code"
check_eq "过期版号 status=expired" "d['plate']['status']" "expired"

echo; echo "### 4. 场景A：排 C1/C2 各 5 片一对（重置后首个计划窑应为 K1）"
code="$(req POST /api/schedule '{
  "glazes":[{"code":"C1","name":"瓷一","remaining":5},{"code":"C2","name":"瓷二","remaining":5}],
  "pairs":[["C1","C2"]]
}')"
check_code "排窑" 200 "$code"
K1="$(pyeval "d['kilns'][0]['kiln_no']")"
check_eq "生成窑号 K1" "d['kilns'][0]['kiln_no']" "K1"
echo ">> 窑号：$K1"

echo; echo "### 5. K1 首次实报（抄错：C1 只记 1 片）"
code="$(req POST /api/reports "{
  \"kiln_no\":\"$K1\",
  \"pieces\":[
    {\"glaze_code\":\"C1\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"C2\",\"zone\":\"A\",\"intact\":true}
  ]
}")"
check_code "首版实报入账" 200 "$code"
code="$(req GET /api/glazes)"
check_eq "首扣后 C1=4" "{g['code']:g['remaining'] for g in d['glazes']}['C1']" "4"
check_eq "首扣后 C2=4" "{g['code']:g['remaining'] for g in d['glazes']}['C2']" "4"

echo; echo "### 6. 凭窑号+有效版号+正确片单更正：C1 实为 2 片（一好一破）"
code="$(req POST /api/reports/correct "{
  \"kiln_no\":\"$K1\",\"plate_no\":\"PB-DEMO-OK\",\"note\":\"出窑抄错 C1 片数 1->2\",
  \"pieces\":[
    {\"glaze_code\":\"C1\",\"zone\":\"A\",\"slot\":1,\"intact\":true},
    {\"glaze_code\":\"C1\",\"zone\":\"A\",\"slot\":2,\"intact\":false},
    {\"glaze_code\":\"C2\",\"zone\":\"A\",\"slot\":1,\"intact\":true}
  ]
}")"
check_code "更正成功" 200 "$code"
check_eq "更正后版本号=2" "d['correction']['version_no']" "2"
check_eq "C1 调账 delta=-1（4->3）" \
  "[a for a in d['correction']['adjustments'] if a['glaze_code']=='C1'][0]['balance_delta']" "-1"
check_eq "C1 调后余量=3" \
  "[a for a in d['correction']['adjustments'] if a['glaze_code']=='C1'][0]['balance_after']" "3"
check_eq "C2 片数未变不调账" \
  "[a for a in d['correction']['adjustments'] if a['glaze_code']=='C2'][0]['adjusted']" "False"
code="$(req GET /api/glazes)"
check_eq "台账 C1=3" "{g['code']:g['remaining'] for g in d['glazes']}['C1']" "3"
check_eq "台账 C2=4" "{g['code']:g['remaining'] for g in d['glazes']}['C2']" "4"

echo; echo "### 7. 历版实报可查：versions 摘要 + v1 原始片单"
code="$(req GET "/api/reports/$K1/versions")"; check_code "版本列表" 200 "$code"
check_eq "版本数=2" "d['revision_count']" "2"
check_eq "v1 为 initial" "d['versions'][0]['kind']" "initial"
check_eq "v2 凭版号 PB-DEMO-OK" "d['versions'][1]['plate_no']" "PB-DEMO-OK"
code="$(req GET "/api/reports/$K1/versions/1")"; check_code "v1 明细" 200 "$code"
check_eq "v1 仍是抄错片单 C1/C2 各 1" \
  "sorted(p['glaze_code'] for p in d['pieces'])" "['C1', 'C2']"

echo; echo "### 8. 过期版号更正 -> 400 整笔退回（实报仍 v2，余量不变）"
code="$(req POST /api/reports/correct "{
  \"kiln_no\":\"$K1\",\"plate_no\":\"PB-DEMO-OLD\",
  \"pieces\":[{\"glaze_code\":\"C1\",\"zone\":\"A\",\"intact\":true}]
}")"
check_code "过期版号被拒" 400 "$code"
if pyeval "'过期' in d['detail'] and '整笔退回' in d['detail']"; then
  echo "[PASS] 错误信息含「过期 / 整笔退回」：$(pyeval "d['detail']")"; PASS_N=$((PASS_N+1))
else
  echo "[FAIL] 错误信息不符合预期：$(cat "$TMPD/last.json")"; exit 1
fi
code="$(req GET "/api/reports/$K1")"
check_eq "退回后当前版本仍为 2" "d['current_version']" "2"
code="$(req GET /api/glazes)"
check_eq "退回后 C1 仍=3" "{g['code']:g['remaining'] for g in d['glazes']}['C1']" "3"

echo; echo "### 9. 场景B：D1/D2 排 K2 -> 入账 -> 对 D1 盘点 -> 更正（D1 锁定，D2 调账）"
code="$(req POST /api/schedule '{
  "glazes":[{"code":"D1","name":"瓷丁一","remaining":5},{"code":"D2","name":"瓷丁二","remaining":5}],
  "pairs":[["D1","D2"]]
}')"
check_code "D 组排窑" 200 "$code"
K2="$(pyeval "d['kilns'][0]['kiln_no']")"
check_eq "生成窑号 K2" "d['kilns'][0]['kiln_no']" "K2"
code="$(req POST /api/reports "{
  \"kiln_no\":\"$K2\",
  \"pieces\":[
    {\"glaze_code\":\"D1\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"D2\",\"zone\":\"A\",\"intact\":true}
  ]
}")"; check_code "K2 首版入账" 200 "$code"
code="$(req POST /api/glazes '{"glazes":[{"code":"D1","name":"瓷丁一","remaining":2}]}')"
check_code "D1 盘点实点数登记" 200 "$code"
check_eq "盘点流水前值=4" "d['inventory_counts'][0]['before_remaining']" "4"
check_eq "盘点实点数=2" "d['inventory_counts'][0]['counted_remaining']" "2"

code="$(req POST /api/reports/correct "{
  \"kiln_no\":\"$K2\",\"plate_no\":\"PB-DEMO-OK\",
  \"pieces\":[
    {\"glaze_code\":\"D1\",\"zone\":\"A\",\"slot\":1,\"intact\":true},
    {\"glaze_code\":\"D1\",\"zone\":\"A\",\"slot\":2,\"intact\":false},
    {\"glaze_code\":\"D2\",\"zone\":\"A\",\"slot\":1,\"intact\":true},
    {\"glaze_code\":\"D2\",\"zone\":\"B\",\"slot\":1,\"intact\":true}
  ]
}")"
check_code "K2 更正成功" 200 "$code"
check_eq "D1 已盘点 -> 不调账（after=2）" \
  "[a for a in d['correction']['adjustments'] if a['glaze_code']=='D1'][0]['balance_after']" "2"
check_eq "D1 锁定标记存在" \
  "bool([a for a in d['correction']['adjustments'] if a['glaze_code']=='D1'][0].get('locked_by_inventory_count'))" "True"
check_eq "D2 未盘点 -> 调账 -1（4->3）" \
  "[a for a in d['correction']['adjustments'] if a['glaze_code']=='D2'][0]['balance_after']" "3"
code="$(req GET /api/glazes)"
check_eq "终态 D1=2（盘点值不动）" "{g['code']:g['remaining'] for g in d['glazes']}['D1']" "2"
check_eq "终态 D2=3（片数差调账）" "{g['code']:g['remaining'] for g in d['glazes']}['D2']" "3"

echo; echo "### 10. 场景C：三角 E1/E2/E3 排 K3 全完好；别窑 K9 保住 E1-E2；更正 K3 使 E2 破片"
code="$(req POST /api/schedule '{
  "glazes":[
    {"code":"E1","name":"釉E1","remaining":3},
    {"code":"E2","name":"釉E2","remaining":3},
    {"code":"E3","name":"釉E3","remaining":3}
  ],
  "pairs":[["E1","E2"],["E1","E3"],["E2","E3"]]
}')"
check_code "三角排窑" 200 "$code"
K3="$(pyeval "d['kilns'][0]['kiln_no']")"
check_eq "生成窑号 K3" "d['kilns'][0]['kiln_no']" "K3"
code="$(req POST /api/reports "{
  \"kiln_no\":\"$K3\",
  \"pieces\":[
    {\"glaze_code\":\"E1\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"E2\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"E3\",\"zone\":\"A\",\"intact\":true}
  ]
}")"; check_code "K3 全完好入账" 200 "$code"
code="$(req POST /api/reports '{
  "kiln_no":"K9",
  "pieces":[
    {"glaze_code":"E1","zone":"B","intact":true},
    {"glaze_code":"E2","zone":"B","intact":true}
  ]
}')"; check_code "别窑 K9 合格实况入账" 200 "$code"

code="$(req POST /api/reports/correct "{
  \"kiln_no\":\"$K3\",\"plate_no\":\"PB-DEMO-OK\",\"note\":\"E2 出窑实为破片\",
  \"pieces\":[
    {\"glaze_code\":\"E1\",\"zone\":\"A\",\"intact\":true},
    {\"glaze_code\":\"E2\",\"zone\":\"A\",\"intact\":false},
    {\"glaze_code\":\"E3\",\"zone\":\"A\",\"intact\":true}
  ]
}")"
check_code "K3 更正为 E2 破片" 200 "$code"
check_eq "更正后完成对含 E1-E2（别窑 K9 续算）" \
  "any(p['a']=='E1' and p['b']=='E2' for p in d['completed_pairs_after'])" "True"
check_eq "更正后完成对含 E1-E3（K3 当前版）" \
  "any(p['a']=='E1' and p['b']=='E3' for p in d['completed_pairs_after'])" "True"
check_eq "E2-E3 不再由 K3 完成" \
  "any(p['a']=='E2' and p['b']=='E3' for p in d['completed_pairs_after'])" "False"

echo; echo "### 11. 后续排窑按各窑当前实报认定"
code="$(req POST /api/schedule/next '{
  "pairs":[["E1","E2"],["E1","E3"],["E2","E3"]]
}')"
check_code "schedule/next" 200 "$code"
check_eq "已完成含 E1-E2" \
  "any(p['a']=='E1' and p['b']=='E2' for p in d['pairs_already_completed'])" "True"
check_eq "已完成含 E1-E3" \
  "any(p['a']=='E1' and p['b']=='E3' for p in d['pairs_already_completed'])" "True"
check_eq "仅剩 E2-E3 待排（1 窑）" "d['kiln_count']" "1"

echo; echo "### 12. 停用更正开关后更正被拒，再启用恢复"
code="$(req POST /api/features/correction/disable)"; check_code "停用开关" 200 "$code"
code="$(req POST /api/reports/correct "{
  \"kiln_no\":\"$K1\",\"plate_no\":\"PB-DEMO-OK\",
  \"pieces\":[{\"glaze_code\":\"C1\",\"zone\":\"A\",\"intact\":true}]
}")"
check_code "停用后更正 400" 400 "$code"
code="$(req POST /api/features/correction/enable '{}')"; check_code "重新启用" 200 "$code"

echo; echo "### 13. 总状态 GET /api/state"
code="$(req GET /api/state)"; check_code "状态" 200 "$code"
"$PY" - "$TMPD/last.json" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print("counts =", d["counts"])
print("revision_total =", d["revision_count_total"],
      "| plates =", [(p["plate_no"], p["status"]) for p in d.get("plates", [])])
print("completed =", d["completed_pairs"])
PYEOF

echo; echo "### 14. 复数子资源别名：POST/GET /api/reports/$K2/corrections 与 GET /api/corrections"
code="$(req POST "/api/reports/$K2/corrections" '{
  "plate_no":"PB-DEMO-OK",
  "pieces":[
    {"glaze_code":"D1","zone":"A","slot":1,"intact":true},
    {"glaze_code":"D1","zone":"A","slot":2,"intact":false},
    {"glaze_code":"D2","zone":"A","slot":1,"intact":true},
    {"glaze_code":"D2","zone":"B","slot":1,"intact":true}
  ]
}')"
check_code "复数路径提交更正" 200 "$code"
check_eq "别名更正版本号=3" "d['correction']['version_no']" "3"
code="$(req GET "/api/reports/$K2/corrections")"; check_code "窑级更正列表" 200 "$code"
check_eq "K2 更正记录数=2（v2、v3）" "d['count']" "2"
code="$(req GET /api/corrections)"; check_code "全局更正列表" 200 "$code"
check_eq "全局更正记录数=4（K1/K3 各 1 + K2 两条）" "d['count']" "4"

echo
echo "========================================================"
echo "demo_correction 断言通过：$PASS_N 项 PASS，$FAIL_N 项 FAIL"
echo "交互式文档：$BASE_URL/docs （标签「实报更正」「版号与功能」）"
echo "========================================================"
