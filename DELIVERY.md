# 交付报告（第二期）：出窑实报更正 · 版号校验 · 盘点调账

交付时间：2026-12-08　分支：`main`（工作区改动；按约定**未自动 git commit**）
应用版本：`1.1.0`（`/openapi.json` 的 `info.version`），HTTP 路径 23 个、Swagger 标签 5 个。
第一期基线（排窑 MILP + 实报入账 + Docker）的完整报告保留在本文末
**附录 A：第一期交付报告（2026-12-07）**，其 58 项测试与全部既有行为在本期
改动后仍全部通过。

---

## 一、需求逐条实现对照

题目原文：

> 出窑时把釉号或片数抄错了，可以凭窑号、查到的版号和正确片单更正实报。
> 只受理功能启用后首次入账的窑次，历版实报可查。每种釉单独算余量，破片也算
> 用料。该窑首次入账后，若这款釉已通过 /api/glazes 登记过实点数，此次更正
> 不动它的余量，否则按更正前后相差的片数调账。盘点与更正按入账顺序生效，
> 版号过期就整笔退回，实报和余量一起更新。后续排窑按各窑当前实报认定对照，
> 别窑仍有合格实况的釉对继续算完成。交付可启动的 Docker Compose，从 /docs
> 演示。收尾核对改动，自测关键流程，写清实现、实测结果和未完成项。

| # | 需求条款 | 实现位置 | 状态 / 实测 |
|---|---|---|---|
| 1 | 凭**窑号 + 查到的版号 + 正确片单**更正实报 | `POST /api/reports/correct`（主）；别名 `POST /api/reports/{kiln_no}/correct`、`POST /api/reports/{kiln_no}/corrections`、`POST /api/corrections`；请求模型 `CorrectionRequest`/`CorrectionPathRequest`（`app/schemas.py`），核心 `service.correct_report`（`app/service.py`） | ✅ 65 项 curl 断言 + 11 项 pytest 覆盖 |
| 2 | “查到的版号”要有登记/查询来源 | 新表 `plate`；`POST /api/plates`、`GET /api/plates`、`GET /api/plates/{plate_no}`；`plate_view` 按 UTC 当前时间计算 `active/expired/not_started` | ✅ 有效/过期/未生效/重复/404 均有测试 |
| 3 | **只受理功能启用后首次入账的窑次** | 新表 `app_config`（`correction_enabled`、`correction_enabled_at`）；建库与 `/api/reset` 时播种启用时刻；更正门槛比较 `firing_report.created_at`（首次入账时间，更正永不覆盖）与启用时刻；`GET /api/features`、`POST /api/features/correction/enable|disable`、`POST /api/features/enable` | ✅ 默认启用即可 /docs 演示；停用 400；把启用时刻拨到未来则既有窑次 400，拨回过去则成功（pytest + selftest） |
| 4 | **历版实报可查** | 新表 `firing_report_revision`：首入账写 `v1/kind=initial`（含原文与片单快照），每次更正追加 `v2…/kind=correction`（含所用 `plate_no`、原文、片单、`adjustments_json`）；`GET /api/reports/{k}/versions`（摘要）、`.../versions/{n}`（整版+调账明细）、`/revisions`、`/{k}/corrections`、`GET /api/corrections`；报告视图新增 `current_version/revision_count`，`/api/state` 新增 `revision_count_total` | ✅ 三版链、v1 保留抄错片单、404 版本均验证 |
| 5 | **每种釉单独算余量；破片也算用料** | 更正按 `union(旧片单釉, 新片单釉)` 逐釉汇总片数（`_count_pieces`，不区分 intact）；首入账每片 −1 的既有逻辑不变；更正写 `stock_movement(event_type='correction', delta=旧片数−新片数)`，正=冲回多扣、负=补扣少扣 | ✅ 场景 C1 1→2（含 1 破）4→3；G2 不变；pytest 断言流水行 |
| 6 | 首入账后该釉**已通过 /api/glazes 登记实点数** → 更正不动余量；否则按片数差调账 | `POST /api/glazes` 现在同时落 `inventory_count`（盘点值/盘前台账/delta）与 `ledger_event(kind='inventory_count', glaze_code, ref_id=count_id)`；更正时取该窑 `report_initial` 事件序 `initial_seq`，用 `db.get_count_event_after(code, initial_seq)` 判定是否存在更晚盘点；命中则 `adjusted=false`、余额不变并在明细中给出盘点凭据与原因；否则 `apply_correction_adjustment` 调账 | ✅ 盘点后锁定 Z1=2 不动、Z2 4→3；盘点早于首入账则 Z1 仍 9→8 调账（两个对照测试） |
| 7 | **盘点与更正按入账顺序生效** | 全局单调 `ledger_event.seq` 作为跨表入账顺序；`BOOKING_LOCK`（RLock）把首入账/盘点/更正/重置串行化，所有写入在单连接单事务内 | ✅ 顺序判定测试；并发锁沿用第一期 12 线程验证过的同一把锁 |
| 8 | **版号过期就整笔退回；实报和余量一起更新** | 三项门槛（开关/窑次时间、窑存在、版号存在且有效）全部先校验；随后版本快照、片单替换、余量调整、流水、事件在同一事务提交，`except: rollback`；过期/未生效/过早/未启用均抛 `ValueError`→全局 400，未知资源 `NotFoundError`→404 | ✅ 过期更正后断言：HTTP 400 且文案含“过期/整笔退回”；当前版仍 v1/v2、片单不变、余量不变、版本数不增、correction 流水 0 行 |
| 9 | **后续排窑按各窑当前实报认定；别窑合格实况续算完成** | 更正只把 `firing_piece` 整体替换为当前正确片单，旧版进 revision；`completed_pairs` 仍从全部窑的**当前** `firing_piece` 实时推导；`/api/schedule/next` 原逻辑即读该推导与台账，无需改求解器 | ✅ K3 更正为 E2 破片后 G1-G2 仍由别窑 K9（B 区 E1/E2 完好）保住、G1-G3 由 K3 保住；`schedule/next` 的 `pairs_already_completed` 同步 |
| 10 | **交付可启动 Docker Compose，从 /docs 演示** | `Dockerfile`（python:3.11-slim + 锁定 requirements + /data 卷 + HEALTHCHECK）与 `docker-compose.yml`（8000 端口、命名卷 `glaze-kiln-data`、healthcheck、`APP_DB=/data/kiln.db`）保持可启动；镜像标签更新为 `1.1.0`；Swagger 新增两个标签与全部新接口；中文首页新增“出窑抄错？实报更正”卡片与 curl；README 新增 3.1 节；新增 `scripts/demo_correction.sh` | ⚠️  compose YAML/上下文/Dockerfile 指令已校验、同份依赖在本机 Python 3.11 实跑 uvicorn 全流程通过；**本沙箱无 docker 命令/守护进程/socket 且非 root，未实际 `docker compose up --build`**（见第六节） |
| 11 | 收尾核对、自测关键流程、写清实现/实测/未完成 | 全量 pytest、无依赖 selftest、真实 uvicorn + 两个 curl 脚本、旧库迁移验证、跨重启持久化验证、YAML 校验；本报告 + README 更新 | ✅ 见第三、四节 |

### 关键语义约定（便于验收方对照）

- 更正请求的 `pieces` 是**更正后的完整正确片单**（整体替换，不是增量补丁），
  字段与 `/api/reports` 的片子一致（`glaze_code/zone/intact/slot`，分区同样
  接受 `1/2、A/B、甲/乙`）。
- 调账符号：`balance_delta = old_pieces - new_pieces`，直接加到
  `glaze.remaining`；响应 `correction.adjustments[].balance_delta` 同号。
- “盘点锁定”的时间边界是**该窑首次入账事件之后**的盘点（不是任意历史盘点）；
  盘点接口本身就是 `POST /api/glazes`（第一期语义为覆盖台账，本期赋予其
  “盘点实点数入账”的审计含义，响应新增 `inventory_counts`，原有 `glazes/count`
  字段与行为不变）。
- 新库默认**启用**更正功能并把启用时刻记为初始化时间：Docker 全新卷或
  `/api/reset` 后的演示窑次天然满足“启用后首次入账”；从第一期旧库升级时，
  迁移时刻即启用时刻，旧窑次（`created_at` 更早）被门槛正确拦截，同时其
  实报被回填为 revision v1 仍可查询。

---

## 二、改动文件清单

```
app/db.py            修改：新增 app_config/plate/firing_report_revision/
                     inventory_count/ledger_event 五张表与索引；
                     stock_movement 增 event_type/revision_id、
                     firing_report 增 current_version（CREATE 与幂等 ALTER 迁移）；
                     旧库历史报告回填 revision v1 + initial 事件；
                     新增功能开关、版号、版本、盘点、顺序事件、更正调账等持久化函数；
                     reset_all 清空新表并重新播种功能默认状态。
app/schemas.py       修改：新增 PlateCreateRequest、CorrectionRequest（plate_no/
                     pieces 支持 AliasChoices 宽容别名）、CorrectionPathRequest、
                     FeatureEnableRequest、FeatureToggleRequest；引入 datetime。
app/service.py       修改：新增 NotFoundError(→404)、时间解析/片数汇总/版号视图；
                     book_report 首版写 revision v1 + report_initial 事件；
                     register_inventory 写盘点记录与顺序事件；
                     新增 get_features/enable/disable/toggle_feature、
                     register_plate/list_plates/get_plate、
                     list_report_versions/get_report_version/list_corrections、
                     correct_report/correct_report_path（门槛+事务+逐釉调账/锁定）；
                     build_report_view 与 state_overview 增加版本/功能/版号信息。
app/main.py          修改：版本 1.1.0、OpenAPI 描述与两个新标签；
                     新增 NotFoundError→404 处理器；
                     新增 13 个路由（更正主/别名/路径/复数、版本查询、版号 CRUD、
                     功能开关）；中文首页增加更正流程卡片。
tests/test_correction.py  新增：11 个端到端测试（开关、版号状态、调账+历版、
                     过期整笔退回、停用门槛、启用时刻门槛、盘点锁定、
                     盘点早于入账不锁定、跨窑续算+next、别名/校验/OpenAPI、reset）。
scripts/selftest.py  修改：新增第 8 组 21 项更正检查（总计 42 项）。
scripts/demo_correction.sh  新增：14 组场景、65 项 bash+python 断言的真实 HTTP 演示。
docker-compose.yml   修改：镜像标签 1.0.0 → 1.1.0（其余编排不变）。
README.md            修改：新增 3.1 更正闭环节、API 表扩充、数据模型表扩充、
                     测试与目录结构更新。
DELIVERY.md          本报告（第二期正文 + 附录保留第一期报告）。
未改动：app/solver.py、app/__init__.py、Dockerfile、requirements.txt、
                     requirements-dev.txt、tests/test_solver.py、tests/test_api.py、
                     tests/conftest.py、scripts/demo_flow.sh、.dockerignore/.gitignore。
```

兼容性：所有既有路由的路径、请求/响应字段保持不变（`/api/state` 的
`counts` 仍恰为 `glazes/reports/completed_pairs/plans` 四个键，原
`test_api.py` 的精确断言无需修改即通过）；新增能力均为加表、加列、加路由、
加响应字段。

---

## 三、实测结果（本环境真实执行记录）

环境：Linux x86_64 容器，Python 3.11.2；会话开始时第一期用过的
`/tmp/pydeps` 已被清空且系统无 pip/docker。已用 get-pip 重新引导 pip，
并把 `requirements.txt` + `requirements-dev.txt` 安装到 `/tmp/pydeps`
（fastapi 0.165.2、pydantic 2.14.4、uvicorn 0.56.0、scipy 1.17.1、
numpy 2.4.6、httpx 0.29.0、pytest 9.2.0、PyYAML 6.0.4；均为锁定/兼容版本，
与 Dockerfile 的 `python:3.11-slim` + 同一份 requirements 一致）。
以下命令均以 `PYTHONPATH=/tmp/pydeps:/workspace` 运行。

### 1. 自动化测试（最终代码）

```
$ python3 -m pytest tests/ -q
69 passed, 1 warning in 4.92s
```

- `tests/test_solver.py`：50 项（含 40 组 BFS/DFS 预言机随机交叉，第一期）；
- `tests/test_api.py`：8 项基线端到端，**原样全部通过**（证明无回归）；
- `tests/test_correction.py`：**11 项新增全部通过**，覆盖：
  功能默认启用/开关/通用别名/未知功能 400；版号登记与 active/expired/
  not_started/重复 400/未知 404；更正按片数差逐釉调账（C1 1→2 含破片
  4→3、C2 不变）、v1/v2 历版内容、correction 流水与 revision 行数；
  过期版号 400 且实报/余量/版本/流水完全不变、未知版号与未知窑 404、
  未生效版号 400；功能停用 400；启用时刻拨未来拦截旧窑、拨过去放行；
  首入账后盘点锁定（Z1=2 不动、Z2 4→3）；盘点早于入账不锁定（9→8）；
  K3 更正破片后 G1-G2 由别窑 K9 续算、`schedule/next` 已完成集合与
  台账断言、再次更正恢复三对、三版链；路径/复数/集合别名与字段别名
  （`version_no`→plate、`piece_list`→pieces）、422 校验、OpenAPI 路径；
  reset 清空更正数据并重置功能默认态。

```
$ python3 scripts/selftest.py
...
自测结果：42/42 项通过
全部关键流程自测通过 ✅
```

新增 21 项检查的关键实录（节选）：

```
[PASS] 更正功能默认启用且记录启用时刻
[PASS] 登记有效版号 200 / status=active
[PASS] 登记过期版号并识别 status=expired
[PASS] 更正 200 且版本号=2
[PASS] C1 按片数差调账 -1（4->3，破片计入）
[PASS] 历版可查：v1 初版 + v2 更正（v2 plate_no=PB-SELF-OK）
[PASS] v1 保留抄错时原始片单（C1/C2 各 1）
[PASS] 过期版号更正返回 400 且提示整笔退回
[PASS] 过期退回后实报仍 v2 / 余量 C1=3 C2=4
[PASS] 盘点过的 D1 更正不动余量（锁定 2，含 locked_by_inventory_count 凭据）
[PASS] 未盘点的 D2 按片数差调账（4->3）
[PASS] 锁定规则终态 D1=2 / D2=3
[PASS] 功能停用后更正 400
```

### 2. 真实 uvicorn + curl 端到端（非 TestClient，最终代码，端口 8013）

启动：`APP_DB=/tmp/kiln-final/demo.db python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8013`
（`GET /health` → 200，`/docs` → HTTP 200，`/openapi.json` → 23 paths、
5 tags、version 1.1.0）。

```
$ bash scripts/demo_correction.sh http://127.0.0.1:8013
...
demo_correction 断言通过：65 项 PASS，0 项 FAIL
（脚本退出码 0；完整日志 /tmp/demo-correction-final.log）
```

14 组场景全部断言通过，关键结果：

- 重置后功能默认 `enabled=True` 且有 `enabled_at`；登记 `PB-DEMO-OK`
  =active、`PB-DEMO-OLD`（2020 过期）=expired。
- 场景 A：C1/C2 各 5 片排得 K1；首报各 1 片后台账 4/4；凭有效版号更正
  C1 为 2 片（一好一破）→ 响应 `version_no=2`，C1 `balance_delta=-1`
  `balance_after=3`，C2 `adjusted=False`；台账 C1=3/C2=4；
  `versions` 为 [v1 initial(2 片), v2 correction(PB-DEMO-OK, 3 片)]；
  `GET versions/1` 仍是抄错片单 `['C1','C2']`。
- 过期版号更正 → **HTTP 400**，detail 含“已过期…版号过期就整笔退回…”；
  随后 `GET /api/reports/K1` 仍 `current_version=2`、C1 仍 3。
- 场景 B：D1/D2 排 K2 入账后 `POST /api/glazes` 盘点 D1=2（before=4，
  delta=-2，落 inventory_count）；更正 D1 1→2、D2 1→2 → D1
  `adjusted=False/balance_after=2` 且带 `locked_by_inventory_count`，
  D2 `adjusted=True/delta=-1/after=3`；终态台账 `{D1:2,D2:3}`。
- 场景 C：三角 E1/E2/E3（各 3）排 K3 全完好；手工窑 **K9** 在 B 区登记
  E1/E2 完好；把 K3 更正为 E2 破片后，`completed_pairs_after` 恰为
  `{E1-E2（K9 续算）, E1-E3（K3 当前版）}`，不含 E2-E3；
  `POST /api/schedule/next` 的 `pairs_already_completed` 同为这两对、
  仅剩 E2-E3 排 1 窑（窑号 K2；手工 K9 不占计划窑次序号）。
- 停用开关后更正 → HTTP 400“尚未启用”；重新启用 → 200。
- 第 14 组别名：`POST /api/reports/K2/corrections` → v3；
  `GET /api/reports/K2/corrections` count=2；`GET /api/corrections`
  count=4（K1、K3 各 1 条 + K2 两条）。
- 第 13 组状态（第 14 组之前）：
  `counts={'glazes':7,'reports':4,'completed_pairs':4,'plans':4}`，
  `revision_total=7`，版号状态正确。

基线脚本对同一最终服务回归：

```
$ bash scripts/demo_flow.sh http://127.0.0.1:8013   # 退出码 0
idempotent_replay = True
status = all_done | kiln_count = 0
status = partial | kilns = 2 | missing = [('G1','G6')]
演示完成。
```

### 3. 旧版数据库迁移验证（模拟第一期 Docker 卷升级）

用 `git show HEAD:app/db.py` 取出基线版 `db.py`，在
`/tmp/kiln-migrate/old.db` 建**旧 7 表 schema** 并写入 2026-01-01 的历史窑
`K-LEGACY`（G1 一片 + 一条 -1 流水）；再用本期代码 `db.init_db()` 迁移：

```
[2] new columns: True True True          # current_version / event_type / revision_id
[2] new tables present: True
[2] backfilled legacy revision: [{'version_no': 1, 'kind': 'initial', 'plate_no': None, 'piece_count': 1}]
[2] feature state: {'correction': {'enabled': True, 'enabled_at': '2026-12-08T04:50:07+00:00'}}
[3] legacy report view: version= 1 revisions= 1 pieces= 1
[4] legacy correction rejected -> ValueError ...首次入账时间 2026-01-01... 早于更正功能启用时间 2026-12-08...整笔退回
[5] new kiln booked: version= 1 revisions= 1
[5] new kiln corrected: version= 2 adjustments= [('N1', -1, -2)]
[5] K-NEW versions: [(1, 'initial'), (2, 'correction')]
MIGRATION VERIFY OK
```

即：旧库自动加表加列、历史窑回填 v1 可查；旧窑次被启用时刻门槛正确拦截；
迁移后新窑次全流程可用。

### 4. 跨重启持久化与幂等（真实进程重启）

- 8011 实例（DB `/tmp/kiln-restart/demo.db`）跑 `demo_correction.sh`
  65 项前身 59 断言全过；杀掉 uvicorn（PID 1728）后用**同一 DB 文件**在
  8012 重启：`/api/state` 仍为 `counts={glazes:7,reports:4,completed_pairs:4,
  plans:4}`、`revision_total=7`、两个版号与 4 个完成对原样保留；
  `GET /api/reports/K1/versions` 仍为 `current=2 [(1,initial,None),(2,
  correction,PB-DEMO-OK)]`；`/docs` 200、OpenAPI 22 paths/1.1.0（当时
  尚未加第 14 组复数别名）。
- 重启后把 K1 的**首版原始报文**再次 `POST /api/reports`：返回
  `idempotent_replay=True` 且视图已是当前 v2（3 片）；台账不变
  `{C1:3,C2:4,D1:2,D2:3,E1:1,E2:1,E3:2}`。
- 直查 SQLite：`stock_movement=11`（9 条 booking + 2 条 correction：
  K1-C1 -1、K2-D2 -1；K3 仅改完好标志、片数差为 0 不产生流水）、
  `firing_report_revision=7`、`inventory_count=1`、`ledger_event=8`
  （4 个 report_initial + 1 个 inventory_count + 3 个 report_correction）。

### 5. Docker Compose 交付物静态校验

本沙箱确认无 `docker`/`docker compose` 命令、无 `/var/run/docker.sock`、
无 podman、uid 1001 无 sudo，因此**未实际构建镜像**（与第一期交付时相同的
环境限制）。已完成的替代核对：

- `docker-compose.yml` 通过 PyYAML 解析并断言：服务
  `glaze-kiln-api`、`build.context=.`/`dockerfile=Dockerfile`（文件存在）、
  端口 `8000:8000`、`APP_DB=/data/kiln.db`、卷 `kiln-data:/data` 且命名卷
  `name=glaze-kiln-data`、`restart: unless-stopped`、healthcheck 为
  `CMD python -c ... /health`；镜像标签 `glaze-kiln-api:1.1.0`。
- `Dockerfile` 关键指令齐全（`python:3.11-slim`、先 `COPY requirements.txt`
  再 `pip install -r requirements.txt`、`COPY app ./app`、`VOLUME /data`、
  HEALTHCHECK、`CMD uvicorn app.main:app --host 0.0.0.0 --port 8000`）。
- `.dockerignore` 未排除 `app/` 与 `requirements.txt`；镜像只依赖
  requirements 中四个包（本期**未新增任何第三方依赖**，更正功能只用标准库）。
- 同一份锁定依赖已在本机 Python 3.11.2 安装并由 uvicorn 实跑全部 HTTP
  流程；Dockerfile 基础镜像与第一期已验证的 cp311 wheel 组合一致。

---

## 四、复现验收步骤

```bash
# 路径一：Docker（在装有 Docker 的机器上，题目要求的交付方式）
cd /workspace
docker compose up --build        # 首次构建约数分钟（含 scipy wheel）
# 浏览器打开 http://localhost:8000/docs
#   标签「实报更正」「版号与功能」可直接 Try it out；
#   或另开终端跑全套断言：
bash scripts/demo_correction.sh http://localhost:8000
bash scripts/demo_flow.sh http://localhost:8000
# 清演示数据：curl -X POST http://localhost:8000/api/reset

# 路径二：本机 Python（本次实测方式）
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -v                       # 期望 69 passed
python scripts/selftest.py             # 期望 42/42
uvicorn app.main:app --host 127.0.0.1 --port 8000 &
bash scripts/demo_correction.sh        # 期望 65 项 PASS、退出码 0
bash scripts/demo_flow.sh              # 期望退出码 0
```

`/docs` 手动演示最短路径：`GET /api/features`（确认 enabled）→
`POST /api/plates` 登记一个 `expires_at` 在未来的版号 →
`POST /api/schedule` 排三角 → `POST /api/reports` 入账（故意写错片数/釉号）
→ `POST /api/reports/correct` 提交窑号+版号+正确片单 →
`GET /api/reports/K1/versions` 看历版、`GET /api/state` 看余量与完成对。

---

## 五、未完成项 / 已知边界（如实说明）

1. **Docker 镜像未在本沙箱实际构建/启动**：环境无 docker 守护进程/CLI 且
   无 root。已做 Compose YAML/构建上下文/Dockerfile 指令校验，并用同版本
   Python 3.11 + 同份锁定依赖实跑 uvicorn 与全部脚本。**建议在有 Docker 的
   环境执行一次 `docker compose up --build` 做最终签收**（命令与预期已写入
   README 第 2 节与本报告第四节）。
2. **版号是本地台账，未对接外部窑务/釉版系统**：版号需先经
   `POST /api/plates` 登记（或由演示脚本创建）；有效期按服务器 UTC 时钟
   判定；没有版号审批、签名、与具体窑次强绑定的关系（题目只要求“查到的
   版号”和过期拦截，当前实现满足该契约）。
3. **功能启用时刻的回填钩子无鉴权**：`POST /api/features/correction/enable`
   的可选 `enabled_at` 主要为测试/运维回填门槛而设；与第一期一致，本工具
   定位单工坊单机演示，`/api/reset` 等管理接口均无认证。生产化需加认证、
   审计与权限。
4. **更正不做幂等去重**：每次 `POST /api/reports/correct` 都追加一个新版本
   （即使片单完全相同，调账明细为零），这是“历版可查/审计”的刻意选择；
   没有“删除/撤销某更正版”的接口，纠错通过再次提交正确片单完成，或用
   `/api/reset` 清库（演示用）。
5. **并发模型沿用单进程 + 进程锁 + SQLite**：`BOOKING_LOCK` 串行化
   入账/盘点/更正；多 uvicorn worker 或多容器同时写时需要换成支持多写的
   数据库或把写操作串行化到单一服务（第一期已记录）。
6. **时间戳精度为秒（UTC ISO-8601）**：同一秒内的事件顺序以
   `ledger_event.seq`/自增 id 为准，时间戳仅用于门槛与展示；前端如需本地
   时区可自行转换。
7. **`/api/glazes` 单批内若出现重复釉编码**会逐条 upsert 并各写一条盘点
   记录（`GlazeIn` 未强制批内 code 唯一）；正常调用（≤6 种不同釉）不受
   影响，后续可加批内去重/400 校验。
8. **Git 未提交**：工作区保持题目归档后的“删除已暂存 + 新文件未跟踪”
   状态，本期改动均在工作区文件中；按约定未在用户未要求时创建 commit，
   需要提交时可按仓库规范处理（提交信息将附 Co-Authored-By 行）。
9. 第一期已知边界仍然适用：SciPy/HiGHS 使镜像偏大；首页为静态说明页、
   交互演示依赖 `/docs`（符合题目“从 /docs 演示”）；窑号语义中计划号为
   系统分配全局序号、实报也接受任意手工窑号且不强制与计划一致。

---

# 附录 A：第一期交付报告（2026-12-07，基线版本，原文保留）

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
