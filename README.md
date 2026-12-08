# 陶艺坊 · 试釉排窑 API（FastAPI + SQLite + Docker Compose）

陶艺坊想**少开几窑**，同时把要比较的釉色凑齐。本服务把“釉色余片 + 对照釉对”
变成精确的排窑方案：给出**最少窑次**和每窑 A/B 两区的放片名单；出窑后登记
**实际分区与完好情况**（破片也扣余量、同一窑号只入账一次）；后续排窑以实报
台账为准，余料排不齐时明确列出**尚缺的对照**。

- 框架：FastAPI（自动生成 `/docs` Swagger 交互文档）
- 存储：SQLite（记录计划、名单、实报、扣减流水；Docker 命名卷持久化）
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

## 4. API 一览

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/` | 中文首页与流程说明 |
| GET | `/health` | 健康检查（含当前 DB 路径） |
| POST | `/api/schedule` | **主排窑接口**：body 含 `glazes`(≤6, 带 remaining) 与 `pairs`；返回最少窑次、各区名单、覆盖/缺失釉对、用量、计划 id |
| POST | `/api/schedule/next` | 以 SQLite 实报为准的后续排窑（body 只需目标 `pairs`，可选 `glazes` 补名称） |
| POST | `/api/reports` | 登记出窑实况；同 `kiln_no` 幂等；扣余量、推导完成对、返回告警 |
| GET | `/api/reports` / `/api/reports/{kiln_no}` | 实报列表 / 单窑实报（含片子明细） |
| POST | `/api/glazes` | 直接登记/覆盖釉色余量台账（≤6） |
| GET | `/api/glazes` | 余量台账 |
| GET | `/api/plans` / `/api/plans/{plan_id}` | 已保存计划列表 / 明细（含落库名单） |
| GET | `/api/state` | 工作室总状态：釉量、实报、已完成对、计划与计数 |
| POST | `/api/reset` | 清空全部记录（演示/自测） |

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
| `glaze` | 釉色编码主键、名称、`remaining` 当前余量台账 |
| `plan` | 每次排窑的模式、状态、窑数、原始请求 JSON、完整响应 JSON |
| `plan_kiln` | 计划内窑次 `seq`、全局唯一 `kiln_seq`、对外 `kiln_no` |
| `plan_piece` | 计划片子：窑、区(1/2)、位序、釉色 |
| `firing_report` | **`kiln_no` 主键**（同窑号只入账一次）、可选 plan_id、原始报文 `raw_json`、时间 |
| `firing_piece` | 每条实报片子：实际区、位序、釉色、`intact`、原始 JSON |
| `stock_movement` | 每片一条 `-1` 扣减流水（破片同样扣） |

已完成对照不单独落表，而由 `firing_piece` 实时推导
（同 `kiln_no`+`zone` 内 `intact=1` 的釉色两两成对），保证“以实报为准”。

## 7. 测试与自测

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -v
# 或不依赖 pytest 的端到端自测（TestClient + 临时 SQLite）：
python scripts/selftest.py
# 对已启动的服务做 curl 全流程演示：
bash scripts/demo_flow.sh
```

当前实测：**pytest 58 项全部通过**（求解器手算/40 组预言机随机交叉 +
8 组 API 端到端），`scripts/selftest.py` **21/21 项检查通过**，
`scripts/demo_flow.sh` 对真实 uvicorn 运行退出码 0。详见
[`DELIVERY.md`](./DELIVERY.md) 的实测记录与待补事项。

## 8. 目录结构

```
app/
  main.py      # FastAPI 路由、异常处理、/docs 与首页
  schemas.py   # Pydantic 模型与釉对/分区宽松归一
  solver.py    # 合法窑配置枚举 + SciPy/HiGHS MILP 精确求解
  db.py        # SQLite schema、台账、计划、实报、幂等入账
  service.py   # 业务编排与响应组装
tests/         # pytest：test_solver.py / test_api.py / conftest.py
scripts/
  selftest.py      # 21 项关键流程自测（无需 pytest）
  demo_flow.sh     # 对运行中服务的 curl 演示脚本
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt
```

## 9. 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `APP_DB` | `data/kiln.db`（相对工作目录） | SQLite 文件路径；Docker 中设为 `/data/kiln.db` |

服务默认监听 `0.0.0.0:8000`（Docker 暴露同端口）。
