# 陶艺坊 · 试釉排窑 API（FastAPI + SQLite + Docker Compose）

陶艺坊想**少开几窑**，同时把要比较的釉色凑齐。本服务把“釉色余片 + 对照釉对”
变成精确的排窑方案：给出**最少窑次**和每窑 A/B 两区的放片名单；出窑后登记
**实际分区与完好情况**（破片也扣余量、同一窑号只入账一次）；后续排窑以实报
台账为准，余料排不齐时明确列出**尚缺的对照**。

第二期新增**出窑实报更正**：出窑时把釉号或片数抄错，可凭**窑号 + 查到的版号
（带有效期）+ 正确片单**更正；只受理更正功能启用后首次入账的窑次，**历版实报
可查**；每种釉单独按更正前后片数差调账，若该釉在窑次首入账后已通过
`/api/glazes` 登记盘点实点数则余量锁定不动；版号过期整笔退回，实报与余量
同一事务更新；后续排窑按各窑当前实报认定，别窑仍有合格实况的釉对继续算完成。

- 框架：FastAPI（自动生成 `/docs` Swagger 交互文档，含「实报更正」「版号与功能」标签）
- 存储：SQLite（记录计划、名单、实报、**历版更正快照**、盘点、扣减流水、版号；Docker 命名卷持久化；旧库自动迁移补版）
- 求解：枚举全部合法窑配置 → 0-1 整数规划，SciPy/HiGHS 求全局最优
- 编排：Docker Compose 一键启动

---

## 1. 业务规则（与需求逐条对应）

1. 一次排窑输入 **最多 6 种釉**的余片数 `remaining` 和若干**对照釉对**。
2. 每窑分 **A(1)、B(2) 两区**，每区**最多 3 片**。
3. **同一种釉每窑最多放 1 片**（因此同一窑两个区的釉色集合不相交）。
4. 只有**同窑、同区、且两片都完好**的釉对才算完成对照（完成情况由出窑实报推导）。
5. 排窑输出**做完剩余对照所需的最少窑次**与各区放片名单；一个 3 片的区
   可同时凑齐最多 3 对（例如 G1/G2/G3 同区，一窑完成三角形三对）。
6. 出窑后 `POST /api/reports` 登记实际分区与 `intact`；**每片（含破片）扣 1
   余量**；`kiln_no` 为主键，**同一窑号重复提交幂等**，只入账一次。
7. `POST /api/schedule/next` 以 SQLite 实报为准：自动剔除已完成对照、使用扣减
   后的余量；余料排不齐时返回 `pairs_missing`（含原因），已报实况原样保存。

## 2. 快速启动

### 方式 A：Docker Compose（推荐，交付方式）

```bash
docker compose up --build
# 服务：http://localhost:8000
# 交互文档：http://localhost:8000/docs
# 健康检查：http://localhost:8000/health
```

- SQLite 文件在容器内 `/data/kiln.db`，由命名卷 `glaze-kiln-data` 持久化，
  重建容器不丢记录。
- 想清空演示数据：`curl -X POST http://localhost:8000/api/reset`
  （演示/自测用，会清空全部表）。

### 方式 B：本地直接运行

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://localhost:8000/docs
```

> 本仓库开发与实测环境为 Python 3.11.2 + Linux x86_64；`requirements.txt`
> 锁定了实测版本（fastapi 0.165.2 / pydantic 2.14.4 / uvicorn 0.56.0 /
> scipy 1.17.1）。

## 3. /docs 演示脚本（三步闭环）

在 <http://localhost:8000/docs> 找到 `POST /api/schedule` → “Try it out”，
用下面的示例（G1/G2/G3 各 2 片，三角形三对）：

```json
{
  "glazes": [
    {"code": "G1", "name": "月白", "remaining": 2},
    {"code": "G2", "name": "兔毫", "remaining": 2},
    {"code": "G3", "name": "青瓷", "remaining": 2}
  ],
  "pairs": [["G1", "G2"], ["G1", "G3"], ["G2", "G3"]]
}
```

返回 `kiln_count: 1`，`K1` 的 A 区放 G1/G2/G3 三片、B 区空。

出窑后登记（假设 G2 破片；`zone` 也接受 `"A"/"B"`、`"甲"/"乙"`）：

```bash
curl -s localhost:8000/api/reports -H 'Content-Type: application/json' -d '{
  "kiln_no": "K1",
  "pieces": [
    {"glaze_code": "G1", "zone": "A", "intact": true},
    {"glaze_code": "G2", "zone": "A", "intact": false},
    {"glaze_code": "G3", "zone": "A", "intact": true}
  ]
}'
```

响应中 `deductions` 显示每釉余量 2→1；`completed_pairs_after` 只有
`G1-G3`（G2 破了，G1-G2/G2-G3 都不算完成）。

再以实报排剩余：

```bash
curl -s localhost:8000/api/schedule/next -H 'Content-Type: application/json' -d '{
  "pairs": [["G1","G2"],["G1","G3"],["G2","G3"]]
}'
```

会得到第二窑 `K2`（A 区仍为 G1/G2/G3，台账各剩 1 片），其
`pairs_already_completed` 含 G1-G3。登记 K2 全完好后再次调用
`/api/schedule/next`，返回 `status: "all_done", kiln_count: 0`。

一键 curl 演示（需先启动服务）：

```bash
bash scripts/demo_flow.sh http://127.0.0.1:8000
```

脚本覆盖：健康检查 → 重置 → 首排 → 破片实报 → 幂等重报 → 后续排窑 →
全完好 → all_done → 余料不足列缺 → 总状态。

### 3.1 实报更正闭环（第二期，`/docs` 标签「实报更正」「版号与功能」）

业务场景：出窑时把**釉号或片数抄错**了。更正必须凭三样东西：**窑号**、
**查到的版号**（`plate_no`，在版号台账里登记且在有效期内）、**正确片单**。

```bash
# 0) 更正功能默认启用（新库/重置后启用时刻为建库/重置时刻）；可查/可开关
curl -s localhost:8000/api/features | python3 -m json.tool
#   {"features":{"correction":{"enabled":true,"enabled_at":"2026-12-08T..."}}}

# 1) 登记版号（带有效期；过期版号不能用于更正）
curl -s localhost:8000/api/plates -H 'Content-Type: application/json' -d '{
  "plate_no":"PB-2026-001","title":"秋釉版一","glaze_codes":["G1","G2","G3"],
  "valid_from":"2026-01-01T00:00:00+00:00",
  "expires_at":"2099-12-31T23:59:59+00:00"
}'

# 2) 更正 K1：把正确片单整体提交（字段与 /api/reports 的 pieces 相同）
curl -s localhost:8000/api/reports/correct -H 'Content-Type: application/json' -d '{
  "kiln_no":"K1","plate_no":"PB-2026-001","note":"G2 片数抄错，按正确片单更正",
  "pieces":[
    {"glaze_code":"G1","zone":"A","slot":1,"intact":true},
    {"glaze_code":"G2","zone":"A","slot":2,"intact":true},
    {"glaze_code":"G3","zone":"A","slot":3,"intact":true}
  ]}'
```

更正响应 = 更新后的当前实报视图 + `correction` 块，其中
`correction.adjustments[]` 逐釉给出 `old_pieces/new_pieces/piece_diff`、
`balance_delta`（= 旧片数−新片数）、`balance_before/after`、`adjusted`
与锁定原因。关键规则：

- **受理门槛**：功能关闭 → 400；窑次 `firing_report.created_at`（首次入账
  时间，更正不覆盖）早于功能启用时刻 `correction_enabled_at` → 400。
  启用时刻可用 `POST /api/features/correction/enable` 的 `enabled_at`
  回填（运维/测试用）。
- **版号校验**：版号不存在 → 404；`expires_at` 已过或 `valid_from` 未到
  → 400。任何门槛/校验失败都在同一事务内回滚：**实报版本、当前片单、
  余量、流水全部不变**（“版号过期就整笔退回，实报和余量一起更新”）。
- **每釉单独算余量，破片也算用料**：更正按该釉更正前后片数差调账，
  写 `stock_movement(event_type='correction', delta=旧-新)`（正冲回、负补扣）。
- **盘点锁定**：若该釉在**该窑首次入账事件之后**已通过
  `POST /api/glazes` 登记过盘点实点数（落 `inventory_count` + 全局
  `ledger_event` 顺序），则本次更正**不动它的余量**——盘点数是权威现值；
  盘点早于首次入账则不锁定，仍按片数差调账。盘点与更正按
  `ledger_event.seq` 的入账顺序判定。
- **历版可查**：首次入账存为 `version_no=1, kind=initial` 快照，每次更正
  追加 `v2/v3…`（含当时原文、片单、调账明细、所用版号）；
  `GET /api/reports/K1/versions` 列摘要，
  `GET /api/reports/K1/versions/2` 看整版。`firing_piece` 只保留当前版，
  所以完成对照始终按**各窑当前实报**推导。
- **别窑续算**：某窑更正后不再合格的釉对，若**别的窑**仍有同窑同区且
  两片完好的当前实报，`completed_pairs` 与 `/api/schedule/next` 的
  `pairs_already_completed` 继续包含该对。

别名路由（同一服务实现，便于不同调用方）：
`POST /api/reports/{kiln_no}/correct`、`POST /api/reports/{kiln_no}/corrections`、
`POST /api/corrections`；查询别名 `GET /api/reports/{kiln_no}/revisions`、
`GET /api/reports/{kiln_no}/corrections`、`GET /api/corrections`；
版号 `GET /api/plates/{plate_no}`；开关 `POST /api/features/correction/disable`
与 `POST /api/features/enable`（body `{"feature":"correction","enabled":true}`）。

一键 curl + 断言演示（对已启动服务，退出码非 0 即有断言失败）：

```bash
bash scripts/demo_correction.sh http://127.0.0.1:8000
# 实测：65 项断言全部 PASS（调账/锁定/过期退回/历版/别窑续算/开关/别名）
```

## 4. API 一览

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/` | 中文首页与流程说明（含更正流程卡片） |
| GET | `/health` | 健康检查（含当前 DB 路径） |
| POST | `/api/schedule` | **主排窑接口**：body 含 `glazes`(≤6, 带 remaining) 与 `pairs`；返回最少窑次、各区名单、覆盖/缺失釉对、用量、计划 id |
| POST | `/api/schedule/next` | 以 SQLite 实报为准的后续排窑（body 只需目标 `pairs`，可选 `glazes` 补名称） |
| POST | `/api/reports` | 登记出窑实况；同 `kiln_no` 幂等；扣余量、推导完成对、返回告警；首版自动入版本史 |
| GET | `/api/reports` / `/api/reports/{kiln_no}` | 实报列表 / 单窑**当前版**实报（含片子明细、`current_version`、`revision_count`） |
| POST | `/api/reports/correct` | **更正实报主入口**：body 含 `kiln_no`、`plate_no`、正确 `pieces`；校验功能门槛/窑次时间/版号有效期，事务内更新当前版 + 追加历版 + 按规则调账 |
| POST | `/api/reports/{kiln_no}/correct`、`/api/reports/{kiln_no}/corrections`、`POST /api/corrections` | 更正接口的路径窑号 / 复数 / 集合别名（同一实现；`/api/corrections` 另支持 GET 列表） |
| GET | `/api/reports/{kiln_no}/versions`（或 `/revisions`） | 某窑历版实报摘要（v1 初版 + 各更正版：版号、片数、时间） |
| GET | `/api/reports/{kiln_no}/versions/{version_no}` | 指定版本完整片单、原始报文与调账明细 |
| GET | `/api/reports/{kiln_no}/corrections`、`GET /api/corrections` | 窑级 / 全局更正记录列表（仅 correction 版） |
| POST | `/api/glazes` | 登记/覆盖釉色余量台账（≤6）；**同时作为盘点实点数入账**（落 `inventory_count` 与顺序事件，决定更正是否锁定该釉余量） |
| GET | `/api/glazes` | 余量台账（响应另含本次 `inventory_counts` 盘点记录） |
| POST | `/api/plates` | 登记版号（`plate_no`、名称、相关釉、`valid_from/expires_at`） |
| GET | `/api/plates` / `/api/plates/{plate_no}` | 版号列表 / 详情（含 `status`: active/expired/not_started 与 `expired`） |
| GET | `/api/features` | 功能开关与更正功能启用时刻 |
| POST | `/api/features/correction/enable`（可选 `enabled_at`）/ `/disable`；`POST /api/features/enable` | 更正功能开关（通用别名 body `{"feature":"correction","enabled":true}`） |
| GET | `/api/plans` / `/api/plans/{plan_id}` | 已保存计划列表 / 明细（含落库名单） |
| GET | `/api/state` | 工作室总状态：釉量、实报（含版本数）、已完成对、计划、**功能开关、版号、版本/盘点计数** |
| POST | `/api/reset` | 清空全部记录（演示/自测）；同时重置更正功能为默认启用并刷新启用时刻 |

输入宽容约定：

- 釉对支持 `["G1","G2"]`、`{"a":"G1","b":"G2"}`、`"G1-G2"`（也兼容 `/`、
  `,`、`—` 等分隔）；重复釉对自动去重并按字典序规范化。
- 分区支持 `1/2`、`"1"/"2"`、`"A"/"B"`、`"甲"/"乙"`，统一归一为 1/2。
- 业务校验错误（釉对引用未知釉、同釉对、重复釉编码等）返回 **400** 中文
  `detail`；Pydantic 格式错误返回 **422**；查无窑号/计划返回 **404**。

### 响应关键字段

`POST /api/schedule` 响应：

```jsonc
{
  "plan_id": 1,
  "mode": "explicit",            // explicit | next
  "status": "complete",          // complete | partial | all_done
  "kiln_count": 1,               // 精确最少窑次
  "kilns": [{
    "seq": 1, "kiln_no": "K1",  // 窑号 = 前缀 + 全局窑次序号（跨计划单调）
    "zone_1": {"zone": 1, "label": "A", "piece_count": 3,
               "pieces": [{"slot": 1, "glaze_code": "G1", "glaze_name": "月白"}]},
    "zone_2": {"zone": 2, "label": "B", "piece_count": 0, "pieces": []},
    "covers_pairs": [{"a": "G1", "b": "G2"}, ...]
  }],
  "pairs_requested": [...],
  "pairs_covered_by_plan": [...],
  "pairs_missing": [{"a": "G1", "b": "G6", "reason": "釉色「G1」…余片不足"}],
  "usage": [{"glaze_code": "G1", "stock_before": 2,
             "planned_pieces": 1, "remaining_after_plan": 1}],
  "notes": ["…"]
}
```

`POST /api/reports` 响应含 `idempotent_replay`、`booked_once`、
`intact_count/broken_count`、`deductions[].remaining_now`、
`completed_pairs_after`（全局已完成对照）与 `warnings`
（实际某区超 3 片、同釉同窑多片、余量扣成负数等，**实况仍照存**）。

## 5. 排窑求解模型

1. **枚举区**：从 ≤6 种釉取 2~3 种的组合，且至少覆盖一个被要求釉对；
   每个区带覆盖边掩码与每釉 0/1 用量。
2. **枚举窑配置**：单个有用区（另一区空），或两个釉色不相交的区
   （保证同釉每窑一片）。窑配置总数上限约 150。
3. **0-1 整数规划**（`app/solver.py`，SciPy HiGHS）：
   - `x_k∈{0,1}`：是否启用窑配置 k；`y_e∈{0,1}`：釉对 e 是否被覆盖；
   - 联动 `Σ_k A[e,k]·x_k ≥ y_e`；
   - 余量 `Σ_k U[v,k]·x_k ≤ remaining_v`；
   - 一阶段最大化 `Σ y_e`（最大可凑齐对照数 C*），
     二阶段在 `Σ y_e ≥ C*` 下最小化 `Σ x_k`（覆盖最多、窑次最少）。
4. C*=釉对数 → `complete`，`kiln_count` 即全局最优最少窑次；否则
   `partial`，方案为最大覆盖下的最少窑次，未覆盖边进入 `pairs_missing`
   并附余量/容量原因。

> 已用独立 BFS（最少窑次）与 DFS 枚举（最大覆盖）预言机做随机交叉验证：
> 40 组小规模参数化测试全部一致；另在开发期对 500 组随机实例比较 MILP 与
> 自研精确搜索，结果 0 分歧。

## 6. SQLite 数据模型（`app/db.py`）

| 表 | 说明 |
|---|---|
| `app_config` | 键值配置：`correction_enabled`（开关）、`correction_enabled_at`（功能启用时刻，建库/重置时写入） |
| `glaze` | 釉色编码主键、名称、`remaining` 当前余量台账 |
| `plan` | 每次排窑的模式、状态、窑数、原始请求 JSON、完整响应 JSON |
| `plan_kiln` | 计划内窑次 `seq`、全局唯一 `kiln_seq`、对外 `kiln_no` |
| `plan_piece` | 计划片子：窑、区(1/2)、位序、釉色 |
| `firing_report` | **`kiln_no` 主键**（同窑号只入账一次）、可选 plan_id、当前版报文 `raw_json`、`current_version`、**首次入账 `created_at`（更正不覆盖，门槛依据）** |
| `firing_piece` | **当前版**每条实报片子：实际区、位序、釉色、`intact`、原始 JSON；更正时整体替换 |
| `firing_report_revision` | **历版实报快照**：`(kiln_no, version_no)` 唯一、`kind=initial/correction`、所用 `plate_no`、该版原文/片单/`adjustments_json` 调账明细 |
| `stock_movement` | 流水：入账每片 `-1`（`event_type='booking'`）；更正按片数差写带符号 delta（`event_type='correction'`，关联 `revision_id`） |
| `inventory_count` | 每次 `POST /api/glazes` 的盘点实点数：盘点值、盘前台账、delta、时间（“该釉已盘点”凭据） |
| `plate` | 版号主键、名称、相关釉 JSON、`valid_from/expires_at`、备注；过期判定依据 |
| `ledger_event` | 跨表全局入账顺序 `seq`：`report_initial` / `inventory_count` / `report_correction` 等；盘点与更正按此顺序判定锁定 |

已完成对照不单独落表，而由**当前版** `firing_piece` 实时推导
（同 `kiln_no`+`zone` 内 `intact=1` 的釉色两两成对），保证“各窑当前实报
为准”；更正只替换当前版、旧版留在 `firing_report_revision`。旧版本库启动时
自动加列（`current_version`、`event_type` 等）并把历史窑次回填为 v1 快照。

## 7. 测试与自测

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -v
# 或不依赖 pytest 的端到端自测（TestClient + 临时 SQLite）：
python scripts/selftest.py
# 对已启动的服务做 curl 全流程演示：
bash scripts/demo_flow.sh            # 基线三步闭环（9 步）
bash scripts/demo_correction.sh      # 实报更正闭环（14 组、65 项断言）
```

当前实测（2026-12-08，Python 3.11.2 + 锁定依赖）：**pytest 69 项全部通过**
（`test_solver.py` 求解器/40 组预言机交叉、`test_api.py` 8 组基线端到端、
新增 `test_correction.py` 11 组更正规则端到端）；`scripts/selftest.py`
**42/42 项检查通过**（含 21 项更正检查）；`scripts/demo_flow.sh` 与
`scripts/demo_correction.sh` 对真实 uvicorn 运行均退出码 0（后者 65/65 断言）；
旧版 schema 库迁移与跨重启持久化另经脚本/实服验证。详见
[`DELIVERY.md`](./DELIVERY.md) 的实测记录与待补事项。

## 8. 目录结构

```
app/
  main.py      # FastAPI 路由（23 个路径）、异常处理、/docs 与中文首页
  schemas.py   # Pydantic 模型与釉对/分区/版号字段宽容归一
  solver.py    # 合法窑配置枚举 + SciPy/HiGHS MILP 精确求解
  db.py        # SQLite schema/迁移、台账、计划、实报、版本快照、盘点、版号、顺序事件
  service.py   # 业务编排：排窑/实报/更正调账/盘点锁定/版本查询/状态组装
tests/         # pytest：test_solver.py / test_api.py / test_correction.py / conftest.py
scripts/
  selftest.py         # 42 项关键流程自测（无需 pytest，含更正全规则）
  demo_flow.sh        # 基线流程 curl 演示脚本（9 步）
  demo_correction.sh  # 更正流程 curl + 65 项断言脚本（14 组场景）
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt
```

## 9. 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `APP_DB` | `data/kiln.db`（相对工作目录） | SQLite 文件路径；Docker 中设为 `/data/kiln.db` |

服务默认监听 `0.0.0.0:8000`（Docker 暴露同端口）。
