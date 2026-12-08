# 交付报告：陶艺坊试釉排窑接口

交付时间：2026-12-07　分支：`main`（工作区新增文件，未自动提交 git）

## 一、做成的功能（对照需求逐条核对）

| # | 需求 | 实现位置 | 状态 |
|---|---|---|---|
| 1 | FastAPI 试釉排窑接口，`/docs` 演示 | `app/main.py`（标题/说明中文，Swagger `/docs`、ReDoc `/redoc`）；首页 `/` 含三步流程与 curl 示例 | ✅ 已实测 `/docs` HTTP 200 |
| 2 | 输入最多 6 种釉的余片数 + 对照釉对 | `POST /api/schedule`；`GlazeIn` 1~6 个、`remaining≥0`；釉对多种写法归一、去重、校验端点存在 | ✅ 测试覆盖 |
| 3 | 每窑两区、每区最多 3 片、同釉每窑最多 1 片 | 求解器只枚举满足约束的区（2~3 种釉）与“两区釉色不相交”的窑配置；响应含 A/B 区与 slot | ✅ 所有方案经结构断言 |
| 4 | 同窑同区且都完好才算完成对照 | 完成对由 `firing_piece` 按 `(kiln_no, zone)` 内 `intact=1` 的釉色两两推导（`db.completed_pairs`） | ✅ 破片场景实测只完成 G1-G3 |
| 5 | 列出最少窑次与各区放片名单 | MILP 两阶段求“全覆盖下最少窑次”；响应 `kiln_count` + 每窑 `zone_1/zone_2.pieces`（含 slot、釉名），计划与名单落 SQLite | ✅ 三角=1 窑、K6 等用例验证 |
| 6 | 余料排不齐就列出尚缺对照 | 一阶段最大化覆盖；`status=partial` + `pairs_missing[].reason`（余片为 0 / 单片容量上限 / 包装冲突） | ✅ G1 两片对 5 对实测缺 G1-G6 |
| 7 | 出窑登记实际分区与完好情况 | `POST /api/reports`，分区接受 1/2、A/B、甲/乙；实际偏离计划也照存（`raw_json` 原文 + `firing_piece`），并给 `warnings` | ✅ 实测 4 片塞 A 区触发超限告警且照存 |
| 8 | 破片也扣余量 | 每条实报片子（无论 intact）写一条 `stock_movement(-1)` 并 `glaze.remaining-1` | ✅ K1 三片（含 1 破）每釉 2→1；流水 6 条 |
| 9 | 同一窑号只入账一次 | `firing_report.kiln_no` 主键 + 进程锁 + 入账前查重；重复提交返回原记录与 `idempotent_replay=true`，不产生新流水 | ✅ 同进程与**重启后**重放均验证流水不增 |
| 10 | 后续排窑以实报为准 | `POST /api/schedule/next`：读取台账余量与已完成对，剔除已完成、用扣减后余量重排；全完成返回 `all_done/0 窑` | ✅ 完整两轮闭环实测 |
| 11 | 已报实况照存 | 原始请求报文存 `firing_report.raw_json`，片子明细存 `firing_piece`；`GET /api/reports/{kiln_no}`、`/api/state` 可查 | ✅ 直接查库确认 |
| 12 | SQLite 存记录 | 7 张表（glaze/plan/plan_kiln/plan_piece/firing_report/firing_piece/stock_movement），WAL、外键、索引 | ✅ 库文件与行数已核对 |
| 13 | Docker Compose 启动 | `Dockerfile`（python:3.11-slim、锁定依赖、/data 卷、HEALTHCHECK）+ `docker-compose.yml`（端口 8000、命名卷 `glaze-kiln-data`、健康检查） | ⚠️ 文件与 YAML 校验完成；本沙箱无 docker 命令/守护进程，**未实际构建容器**（见待补） |
| 14 | 交付前核对实际改动、自测关键流程、写明功能/实测/待补 | 58 个 pytest + 21 项 selftest + 真实 uvicorn curl 全流程 + 重启持久化验证；本报告 | ✅ |

额外交付：`scripts/demo_flow.sh`（9 步 curl 演示）、`scripts/selftest.py`
（无 pytest 也能跑的 21 项检查）、`requirements.txt`（锁定实测版本）、
`requirements-dev.txt`、`.gitignore`/`.dockerignore`、中文 `README.md`。

## 二、实测结果（本环境真实执行记录）

环境：Linux x86_64，Python 3.11.2；系统无 pip/docker，已用 get-pip 引导并
把依赖装到 `/tmp/pydeps`（fastapi 0.165.2、pydantic 2.14.4、
uvicorn 0.56.0、scipy 1.17.1、numpy 2.4.6、httpx 0.29.0、pytest 9.2.0），
以 `PYTHONPATH=/tmp/pydeps:/workspace` 运行；交付的 Docker 路径使用
`python:3.11-slim` + 同一份 `requirements.txt`（对应 cp311 manylinux wheel
已在本机验证可安装）。

### 1. 自动化测试

```
$ python3 -m pytest tests/ -v
...
58 passed, 1 warning in 3.40s
```

- `tests/test_solver.py`（50 项）：单釉对=1 窑；三角三对=1 个三区；
  星形 G1 仅 2 片对 5 叶 → partial 覆盖 4 缺 1；G1 有 3 片 → 3 窑；
  K6 全图 stock3 → 精确 6 窑；K6 stock2 → 最大覆盖 12/15 用 4 窑；
  零余量、空釉对、去重、各类非法输入；以及 **40 组随机用例与独立
  BFS（最少窑次）/DFS 枚举（最大覆盖）预言机完全一致**。
- `tests/test_api.py`（8 项）：/health、/docs、/、/openapi.json；
  首排方案与落库；**完整业务闭环**（排 K1→破片实报→幂等重放→
  schedule/next 出 K2→全完好→all_done→状态计数与终态余量）；
  余料不足列缺；实际分区偏离与超限告警；422/404/400 校验；
  多种釉对写法、库存接口与 reset。

### 2. 独立自测脚本

```
$ python3 scripts/selftest.py
...
[PASS] 首次排窑 200 / 最少窑次=1 / K1 一区三片 G1,G2,G3 / K1 二区为空
[PASS] 实报首次入账 / 破片也扣余量：各釉 2->1 / 仅 G1-G3 完成
[PASS] 同窑号幂等：replay=True / 幂等不重复扣余量
[PASS] 后续排窑识别已完成 G1-G3 / 剩余两对再排 1 窑且窑号 K2
[PASS] 第三次排窑 all_done / 0 窑
[PASS] 状态汇总：2 报告 / 3 完成对 / 3 计划；终态余量全 0
[PASS] 余料不足 status=partial 且列出 1 个尚缺对照（含原因）
[PASS] 未知釉 400 / 非法分区 422 / 未知窑号 404
自测结果：21/21 项通过
全部关键流程自测通过 ✅
```

### 3. 真实 uvicorn + curl 演示（非 TestClient）

启动 `uvicorn app.main:app --host 127.0.0.1 --port 8000`
（`APP_DB=/tmp/kiln-live/demo.db`），`GET /docs` 返回 HTTP 200 且含中文
标题；`/openapi.json` 列出全部 10 个路径。执行
`bash scripts/demo_flow.sh` → **退出码 0**（实录 374 行已留存），关键输出：

- 三角排窑：`status=complete, kiln_count=1, kiln_no=K1`，
  A 区 pieces = 月白/兔毫/青瓷（slot 1-3），B 区 0 片，覆盖 3 对。
- K1 实报（G2 `intact:false`）：`intact_count=2, broken_count=1`，
  三釉 `remaining_now` 均为 1；`completed_pairs_after=[G1-G3]`。
- 重复 POST K1：`idempotent_replay = True`。
- `/api/schedule/next`：`pairs_already_completed=[G1-G3]`，新窑 `K2`
  仍为 A 区 G1/G2/G3。
- K2 全完好后再 next：`status = all_done | kiln_count = 0`。
- 短缺场景（G1 余 2 对 5 叶）：
  `status = partial | kilns = 2 | missing = [('G1','G6')]`，
  原因：“釉色「G1」有 5 个待对照釉对；每片同区最多带 2 种釉，
  2 片最多覆盖 4 对，余片不足”。
- `GET /api/state`：`counts = {glazes:6, reports:2, completed_pairs:3, plans:4}`。

### 4. SQLite 落库与跨重启持久化

直接查询 `/tmp/kiln-live/demo.db`：表齐全；行数
`glaze=6, plan=4, plan_kiln=4, plan_piece=12, firing_report=2,
firing_piece=6, stock_movement=6`；扣减流水为
`(K1,G1/G2/G3,-1)`、`(K2,G1/G2/G3,-1)`。

**杀掉服务后用同一 DB 文件重启 uvicorn**：`/api/state` 计数与完成对原样
保留；`GET /api/reports/K1` 仍返回 3 片（2 完好 1 破）；再次 POST K1
返回 `idempotent_replay=True` 且 `stock_movement` 仍为 6 行
（重启后幂等与不重复入账同样成立）。

### 5. 求解器最优性与性能旁证

- 开发期曾实现纯标准库精确搜索（迭代加深 DFS / 掩码 DAG DP），与最终
  MILP 原型在 **500 组随机实例上结果 0 分歧**；最终交付采用 HiGHS MILP。
- 典型耗时（本机，含两阶段求解）：单对/三角约 5–7 ms（含 HiGHS 初始化）；
  K6 全图 stock3（6 窑最优证明）约 0.8–0.9 s；500 次随机 MILP 调用
  单次最慢约 336 ms。pytest 全量 58 项 3.4 s。
- 关键最优值均有独立断言：三角=1、星形 stock3=3、K6/stock3=6、
  K6/stock2 最大覆盖=12。

### 6. 并发与入账锁

- 12 个线程同时调用排窑服务（同一临时 SQLite、Barrier 同时发起）：
  生成 12 个 plan、12 行 plan_kiln，`kiln_seq` 与 `kiln_no` 均为
  12 个互不相同的 `K1..K12`，无唯一约束冲突。
- 实报入账用 `BOOKING_LOCK`（RLock）+ `kiln_no` 主键 + 事务内查重三重保证；
  计划序号分配用 `PLAN_LOCK` 串行化“取 MAX→插入”；`/api/reset` 同时持有两锁。
- 锁加固后复跑：**pytest 58 passed（3.50s）、selftest 21/21**。

## 三、如何复现验收

```bash
# 路径一：Docker（在装有 Docker 的机器上）
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000/docs，按 README 第 3 节操作；
# 或另开终端：bash scripts/demo_flow.sh

# 路径二：本机（本次实测方式）
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -v
python scripts/selftest.py
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
bash scripts/demo_flow.sh
```

## 四、待补之处 / 已知边界（如实说明）

1. **Docker 容器未在本沙箱实际构建**：环境中没有 `docker`/`docker compose`
   命令与守护进程（已确认 `command not found`）。已做的替代验证：
   `docker-compose.yml` 通过 PyYAML 解析（服务/卷/健康检查结构正确）；
   Dockerfile 基础镜像与全部依赖版本在本机 Python 3.11 上以相同 wheel
   验证可安装、应用可启动。**建议在有 Docker 的环境执行一次
   `docker compose up --build` 做最终签收**（命令已写入 README）。
2. **无认证/多用户/多工坊隔离**：当前是单工坊单库的单机工具，
   `POST /api/reset` 无鉴权（定位为演示/自测重置）。生产化需加 API 认证、
   操作审计、reset 权限与数据库备份。
3. **部署形态为单 uvicorn 进程**：SQLite + 进程内入账锁适合小作坊与演示；
   若要多 worker/高并发，应改用支持多写的数据库或把入账串行化到单独服务。
4. **窑号语义**：计划给出的 `kiln_no` 是系统分配的全局建议号
   （`K{全局窑次序号}`，跨计划单调，避免与实报主键冲突）；实报也接受任意
   手工窑号，计划与实报仅通过可选 `plan_id` 关联，**不强制**实报分区与
   计划一致——这是为了满足“登记实际分区、实况照存”，偏离会体现在
   warnings 与后续推导中。
5. **对照需求按“每对完成一次”建模**：未支持同一釉对要求多次对照/重复窑、
   釉色档案管理 UI、余片盘点调整审批流；`/` 仅为静态说明页，交互演示依赖
   `/docs` Swagger（符合题目“在 /docs 演示”）。
6. **依赖体积**：引入 SciPy/HiGHS 保证任意 ≤6 釉实例毫秒级全局最优，
   镜像会比纯 FastAPI 大；若要求极简镜像，可切回开发期验证过的纯标准库
   搜索（极端随机样例最坏秒级），或替换为更轻的 ILP 库。
7. 时间戳统一为 UTC ISO-8601；如需本地时区展示可在前端转换。
8. Git 工作区目前为全部新增文件（未提交）；按约定未在用户未要求时创建
   commit，需要的话可按仓库规范提交（提交信息将附 Co-Authored-By 行）。

## 五、改动文件清单

```
README.md                 项目说明与使用文档
DELIVERY.md               本交付报告
requirements.txt          运行时依赖（锁定实测版本，含 scipy）
requirements-dev.txt      测试依赖（pytest/httpx）
Dockerfile                容器镜像（python:3.11-slim + 健康检查 + /data 卷）
docker-compose.yml        Compose 编排（端口 8000 + 命名卷 + 健康检查）
.dockerignore / .gitignore
app/__init__.py
app/main.py               FastAPI 应用与 10 个路由、中文 /docs、首页、错误处理
app/schemas.py            请求模型与釉对/分区宽容解析
app/solver.py             合法窑配置枚举 + SciPy/HiGHS 两阶段 MILP 精确求解
app/db.py                 SQLite schema 与全部持久化/台账/幂等逻辑
app/service.py            排窑/后续排窑/实报/状态编排与响应组装
tests/conftest.py         临时库 + TestClient 夹具
tests/test_solver.py      求解器手算用例 + 40 组独立预言机随机交叉
tests/test_api.py         8 组 API 端到端流程测试（58 项总计）
scripts/selftest.py       21 项无 pytest 依赖的关键流程自测
scripts/demo_flow.sh      9 步真实 HTTP curl 演示脚本
```
