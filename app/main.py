"""陶艺坊试釉排窑 FastAPI 应用。

启动：
    本地：uvicorn app.main:app --reload --port 8000
    容器：docker compose up --build
接口文档：http://localhost:8000/docs
"""

from __future__ import annotations

from contextlib import asynccontextmanager, closing
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import db, service
from .schemas import (
    CorrectionPathRequest,
    CorrectionRequest,
    FeatureEnableRequest,
    FeatureToggleRequest,
    InventoryRequest,
    NextScheduleRequest,
    PlateCreateRequest,
    ReportRequest,
    ScheduleRequest,
)

API_TAGS = [
    {"name": "排窑", "description": "输入釉色余片与对照釉对，求最少窑次与各区名单"},
    {"name": "出窑实报", "description": "登记实际分区与完好情况；破片扣余量；同窑号幂等"},
    {
        "name": "实报更正",
        "description": (
            "出窑抄错釉号/片数后，凭窑号 + 版号 + 正确片单更正实报；"
            "仅受理功能启用后首次入账的窑次，历版可查；"
            "盘点后的釉量不随更正改动，其余按片数差调账；版号过期整笔退回"
        ),
    },
    {
        "name": "版号与功能",
        "description": "版号登记/查询（含有效期校验）与实报更正功能开关",
    },
    {"name": "记录与状态", "description": "查询 SQLite 中保存的台账、计划、实报、版本与汇总"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="陶艺坊 · 试釉排窑 API",
    description=(
        "少开几窑、凑齐要比较的釉色。\n\n"
        "**规则**：每窑分 A/B 两区，每区最多 3 片；同一种釉每窑最多 1 片；"
        "只有同窑、同区且两片都完好的釉对才算完成对照。\n\n"
        "**主流程**：\n"
        "1. `POST /api/schedule` 提交最多 6 种釉的余片数与釉对，得到最少窑次和各区名单；\n"
        "2. 出窑后 `POST /api/reports` 按窑号登记实际分区与完好情况（同窑号只入账一次，破片也扣余量）；\n"
        "3. `POST /api/schedule/next` 以实报台账为准，排出剩余对照；余料排不齐时返回 `pairs_missing`；\n"
        "4. 出窑抄错釉号/片数时，先 `POST /api/plates` 登记/确认版号（有效期内），"
        "再 `POST /api/reports/correct` 凭窑号、版号与正确片单更正；历版可用 "
        "`GET /api/reports/{kiln_no}/versions` 查询。\n\n"
        "所有记录保存在 SQLite（容器内 /data/kiln.db，Docker 卷持久化）。"
    ),
    version="1.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=API_TAGS,
    lifespan=lifespan,
)


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(service.NotFoundError)
async def not_found_handler(request: Request, exc: service.NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.get("/health", tags=["记录与状态"], summary="健康检查")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "glaze-kiln-scheduler", "db": db.db_path()}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>陶艺坊 · 试釉排窑</title>
<style>
  body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:860px;margin:40px auto;padding:0 20px;color:#2b2118;line-height:1.7}
  h1{font-size:28px;margin-bottom:4px} .sub{color:#8a6d4f;margin-top:0}
  code{background:#f4ede3;padding:2px 6px;border-radius:4px;font-size:14px}
  .card{border:1px solid #e3d5c0;border-radius:10px;padding:16px 20px;margin:16px 0;background:#fffaf3}
  a.btn{display:inline-block;background:#9c6b3f;color:#fff;padding:8px 18px;border-radius:6px;text-decoration:none;margin-right:10px}
  a.ghost{display:inline-block;border:1px solid #9c6b3f;color:#9c6b3f;padding:7px 18px;border-radius:6px;text-decoration:none;margin-right:10px}
  ol{padding-left:22px} li{margin:6px 0}
  pre{background:#2b2118;color:#f3e9dc;padding:14px;border-radius:8px;overflow-x:auto;font-size:13px}
  .muted{color:#8a6d4f;font-size:13px}
</style>
</head>
<body>
<h1>🏺 陶艺坊 · 试釉排窑接口</h1>
<p class="sub">少开几窑，凑齐要比较的釉色 —— FastAPI + SQLite + Docker Compose</p>
<p>
  <a class="btn" href="/docs">打开 /docs 交互式演示</a>
  <a class="ghost" href="/redoc">ReDoc 文档</a>
  <a class="ghost" href="/api/state">查看当前状态</a>
  <a class="ghost" href="/health">健康检查</a>
</p>
<div class="card">
<strong>三步闭环</strong>
<ol>
  <li><code>POST /api/schedule</code>：输入最多 6 种釉的余片数与对照釉对，返回最少窑次、每窑 A/B 两区放片名单与尚缺对照。</li>
  <li><code>POST /api/reports</code>：出窑后按窑号登记实际分区和完好情况；破片同样扣余量；同一窑号重复提交幂等，只入账一次。</li>
  <li><code>POST /api/schedule/next</code>：以已存实报为准，自动剔除已完成对照、按扣减后的余量排剩余窑；排不齐的釉对列入 <code>pairs_missing</code>。</li>
</ol>
<p class="muted">规则：每窑两区、每区 ≤ 3 片、同釉每窑 ≤ 1 片；同窑同区且两片都完好才完成对照。所有实况与计划均持久化到 SQLite。</p>
</div>
<div class="card">
<strong>出窑抄错了？实报更正（第二期）</strong>
<ol>
  <li>先登记/确认版号（带有效期）：<code>POST /api/plates</code>；可用 <code>GET /api/features</code> 查看更正功能开关与启用时刻（新库默认启用）。</li>
  <li>凭 <b>窑号 + 查到的版号 + 正确片单</b> 调用 <code>POST /api/reports/correct</code>；版号过期或窑次早于功能启用时刻会整笔退回（400，实报与余量都不动）。</li>
  <li>每种釉单独按更正前后片数差调账；若该釉在窑次首次入账后已通过 <code>POST /api/glazes</code> 登记盘点实点数，则更正不动它的余量。</li>
  <li>历版实报：<code>GET /api/reports/K1/versions</code> 与 <code>GET /api/reports/K1/versions/2</code>；后续 <code>/api/schedule/next</code> 按各窑当前实报认定，别窑仍合格的釉对继续算完成。</li>
</ol>
<pre>curl -s localhost:8000/api/plates -H 'Content-Type: application/json' -d '{
  "plate_no":"PB-2026-001","title":"秋釉版一","expires_at":"2099-12-31T23:59:59+00:00",
  "glaze_codes":["G1","G2","G3"]}'

curl -s localhost:8000/api/reports/correct -H 'Content-Type: application/json' -d '{
  "kiln_no":"K1","plate_no":"PB-2026-001",
  "note":"出窑抄错 G2 片数，按正确片单更正",
  "pieces":[
    {"glaze_code":"G1","zone":"A","intact":true},
    {"glaze_code":"G2","zone":"A","intact":true},
    {"glaze_code":"G3","zone":"A","intact":true}
  ]}'</pre>
<p class="muted">更正响应中的 <code>correction.adjustments</code> 逐釉给出旧/新片数、调账 delta、盘点锁定原因；旧版原文与片单永久留存。</p>
</div>
<div class="card">
<strong>快速体验（/docs 中可直接 Try it out）</strong>
<pre>curl -s localhost:8000/api/schedule -H 'Content-Type: application/json' -d '{
  "glazes":[{"code":"G1","name":"月白","remaining":2},
            {"code":"G2","name":"兔毫","remaining":2},
            {"code":"G3","name":"青瓷","remaining":2}],
  "pairs":[["G1","G2"],["G1","G3"],["G2","G3"]]
}'</pre>
<p class="muted">三角形的三对对照（G1-G2、G1-G3、G2-G3）可由同一个区放 G1/G2/G3 三片，一窑一次凑齐。</p>
</div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 排窑
# ---------------------------------------------------------------------------


@app.post(
    "/api/schedule",
    tags=["排窑"],
    summary="按余片数与釉对求最少窑次及各区名单",
    response_description="完整排窑方案；余料不足时 status=partial 并列出 pairs_missing",
)
def create_schedule(req: ScheduleRequest) -> dict[str, Any]:
    return service.schedule_explicit(req)


@app.post(
    "/api/schedule/next",
    tags=["排窑"],
    summary="以出窑实报为准，排剩余对照",
)
def create_next_schedule(req: NextScheduleRequest) -> dict[str, Any]:
    return service.schedule_next(req)


# ---------------------------------------------------------------------------
# 库存
# ---------------------------------------------------------------------------


@app.post(
    "/api/glazes",
    tags=["记录与状态"],
    summary="登记/覆盖釉色余片台账（最多 6 种）",
)
def upsert_glazes(req: InventoryRequest) -> dict[str, Any]:
    return service.register_inventory(req)


@app.get("/api/glazes", tags=["记录与状态"], summary="查询釉色余量台账")
def get_glazes() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        return {"glazes": db.list_glazes(conn)}


# ---------------------------------------------------------------------------
# 出窑实报
# ---------------------------------------------------------------------------


@app.post(
    "/api/reports",
    tags=["出窑实报"],
    summary="登记某窑出窑实况（同窑号幂等，破片也扣余量）",
)
async def create_report(request: Request, payload: ReportRequest) -> dict[str, Any]:
    # FastAPI 已读取并校验过请求体；Starlette 会缓存 body，这里取回原文照存。
    raw = (await request.body()).decode("utf-8")
    return service.book_report(raw, payload)


@app.get(
    "/api/reports",
    tags=["出窑实报"],
    summary="列出全部窑次实报（含片子明细）",
)
def list_reports() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        return {"reports": db.list_reports(conn)}


@app.get(
    "/api/reports/{kiln_no}",
    tags=["出窑实报"],
    summary="按窑号查询一次实报与入账结果（当前版）",
)
def get_report(kiln_no: str) -> dict[str, Any]:
    view = service.get_report(kiln_no)
    if view is None:
        raise HTTPException(status_code=404, detail=f"未找到窑号 {kiln_no} 的实报记录")
    return view


@app.post(
    "/api/reports/correct",
    tags=["实报更正"],
    summary="凭窑号、版号与正确片单更正实报（主入口）",
    response_description=(
        "更新后的当前实报视图 + correction 调账明细；"
        "版号过期/窑次早于功能启用/功能未开时返回 400 且整笔不生效"
    ),
)
async def correct_report(request: Request, payload: CorrectionRequest) -> dict[str, Any]:
    # 与 /api/reports 一样取回原文照存到该更正版本快照。
    raw = (await request.body()).decode("utf-8")
    return service.correct_report(raw, payload)


@app.post(
    "/api/corrections",
    tags=["实报更正"],
    summary="更正实报（/api/reports/correct 的同义别名）",
    include_in_schema=True,
)
async def create_correction_alias(request: Request, payload: CorrectionRequest) -> dict[str, Any]:
    raw = (await request.body()).decode("utf-8")
    return service.correct_report(raw, payload)


@app.get(
    "/api/corrections",
    tags=["实报更正"],
    summary="列出全部更正记录（跨窑的 correction 版本摘要，历版可查）",
)
def list_all_corrections() -> dict[str, Any]:
    return service.list_corrections(None)


@app.post(
    "/api/reports/{kiln_no}/correct",
    tags=["实报更正"],
    summary="按路径窑号更正实报（窑号在 URL，请求体给版号与正确片单）",
)
async def correct_report_by_path(
    kiln_no: str, request: Request, payload: CorrectionPathRequest
) -> dict[str, Any]:
    raw = (await request.body()).decode("utf-8")
    return service.correct_report_path(raw, kiln_no, payload)


@app.get(
    "/api/reports/{kiln_no}/versions",
    tags=["实报更正"],
    summary="查询某窑历版实报（首版入账 + 每次更正的版本摘要）",
)
def list_report_versions(kiln_no: str) -> dict[str, Any]:
    result = service.list_report_versions(kiln_no)
    if result is None:
        raise HTTPException(status_code=404, detail=f"未找到窑号 {kiln_no} 的实报记录")
    return result


@app.get(
    "/api/reports/{kiln_no}/revisions",
    tags=["实报更正"],
    summary="查询某窑历版实报（/versions 的同义别名）",
)
def list_report_revisions_alias(kiln_no: str) -> dict[str, Any]:
    result = service.list_report_versions(kiln_no)
    if result is None:
        raise HTTPException(status_code=404, detail=f"未找到窑号 {kiln_no} 的实报记录")
    return result


@app.get(
    "/api/reports/{kiln_no}/versions/{version_no}",
    tags=["实报更正"],
    summary="查询某窑指定版本的完整实报片单与调账明细",
)
def get_report_version(kiln_no: str, version_no: int) -> dict[str, Any]:
    view = service.get_report_version(kiln_no, version_no)
    if view is None:
        raise HTTPException(
            status_code=404,
            detail=f"未找到窑号 {kiln_no} 的第 {version_no} 版实报",
        )
    return view


@app.get(
    "/api/reports/{kiln_no}/corrections",
    tags=["实报更正"],
    summary="列出某窑的全部更正记录（仅 correction 版摘要）",
)
def list_kiln_corrections(kiln_no: str) -> dict[str, Any]:
    result = service.list_corrections(kiln_no)
    if result is None:
        raise HTTPException(status_code=404, detail=f"未找到窑号 {kiln_no} 的实报记录")
    return result


@app.post(
    "/api/reports/{kiln_no}/corrections",
    tags=["实报更正"],
    summary="按路径窑号提交更正（/api/reports/{kiln_no}/correct 的复数别名）",
)
async def create_kiln_correction(
    kiln_no: str, request: Request, payload: CorrectionPathRequest
) -> dict[str, Any]:
    raw = (await request.body()).decode("utf-8")
    return service.correct_report_path(raw, kiln_no, payload)


# ---------------------------------------------------------------------------
# 版号登记 / 功能开关
# ---------------------------------------------------------------------------


@app.post(
    "/api/plates",
    tags=["版号与功能"],
    summary="登记版号（釉版/色版）及其有效期",
)
def create_plate(req: PlateCreateRequest) -> dict[str, Any]:
    return service.register_plate(req)


@app.get("/api/plates", tags=["版号与功能"], summary="列出全部版号（含 active/expired 状态）")
def list_plates() -> dict[str, Any]:
    return service.list_plates()


@app.get("/api/plates/{plate_no}", tags=["版号与功能"], summary="按版号查询有效期状态")
def get_plate(plate_no: str) -> dict[str, Any]:
    plate = service.get_plate(plate_no)
    if plate is None:
        raise HTTPException(status_code=404, detail=f"未找到版号 {plate_no}")
    return {"plate": plate}


@app.get("/api/features", tags=["版号与功能"], summary="查询功能开关与启用时刻")
def get_features() -> dict[str, Any]:
    return service.get_features()


@app.post(
    "/api/features/correction/enable",
    tags=["版号与功能"],
    summary="启用实报更正功能（可带 enabled_at 回填启用时刻，测试/运维用）",
)
def enable_correction(payload: FeatureEnableRequest | None = None) -> dict[str, Any]:
    return service.enable_correction(payload)


@app.post(
    "/api/features/correction/disable",
    tags=["版号与功能"],
    summary="停用实报更正功能（停用后更正请求返回 400）",
)
def disable_correction() -> dict[str, Any]:
    return service.disable_correction()


@app.post(
    "/api/features/enable",
    tags=["版号与功能"],
    summary="通用功能开关别名路由：body {\"feature\":\"correction\",\"enabled\":true}",
)
def toggle_feature(req: FeatureToggleRequest) -> dict[str, Any]:
    return service.toggle_feature(req)


# ---------------------------------------------------------------------------
# 计划 / 状态 / 演示重置
# ---------------------------------------------------------------------------


@app.get("/api/plans", tags=["记录与状态"], summary="列出已保存的排窑计划")
def list_plans() -> dict[str, Any]:
    return {"plans": service.list_plans()}


@app.get("/api/plans/{plan_id}", tags=["记录与状态"], summary="查询某个排窑计划明细")
def get_plan(plan_id: int) -> dict[str, Any]:
    plan = service.get_plan(plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"未找到计划 {plan_id}")
    return plan


@app.get("/api/state", tags=["记录与状态"], summary="工作室总状态：余量/实报/已完成对照/计划")
def get_state() -> dict[str, Any]:
    return service.state_overview()


@app.post(
    "/api/reset",
    tags=["记录与状态"],
    summary="清空全部记录（演示/自测用，Docker 演示前可调用）",
)
def reset_state() -> dict[str, Any]:
    return service.reset_all()


# 让 `python -m app.main` 也能直接启动。
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
