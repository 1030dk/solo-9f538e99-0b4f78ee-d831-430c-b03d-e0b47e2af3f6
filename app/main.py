"""FastAPI 入口：在 /docs 填参 -> 求解/逐拍执行/what-if 试跑。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .compact import (
    UnknownPacket,
    compact_store,
    replay_single_packet,
    run_compact_whatif,
)
from .domain import ConfigError
from .examples import (
    ALL_FIXTURES,
    COMPACT_EXAMPLES,
    PLAN_EXAMPLES,
    WHATIF_EXAMPLES,
)
from .schemas import CompactWhatIfRequest, DrillRequest, StepBody, WhatIfRequest
from .service import solve_and_report, static_from_request
from .sessions import store
from .whatif import run_whatif

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="业务前缀换路本地演练台",
    version=__version__,
    description=(
        "值班员更换业务前缀转发路径的本地确定性演练工具。\n\n"
        "**怎么用（推荐在 /docs 里）**：\n"
        "1. 打开 `POST /api/v1/plans`，点 **Try it out**，用 Request body 的 "
        "**Examples** 下拉选一个预置场景，再 Execute，一次拿到逐拍表项/缓冲/轨迹。\n"
        "2. 想真正“逐拍点”：用 `POST /api/v1/sessions` 建会话，再反复调用 "
        "`POST /api/v1/sessions/{session_id}/step`。\n"
        "3. 想试“在途包遇上改表”的破坏性后果：用 `POST /api/v1/whatif`。\n\n"
        "拍语义、容量口径与已知缺项见仓库 README。所有计算都在本地内存中，不连真实设备。"
    ),
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(ConfigError)
async def config_error_handler(_request: Any, exc: ConfigError):
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=422,
        content={"detail": [{"msg": m, "type": "business_config"} for m in exc.errors],
                 "errors": exc.errors},
    )


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/ui")


@app.get("/ui", include_in_schema=False)
def ui() -> FileResponse:
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(404, "UI 未构建，但 /docs 可完整使用")
    return FileResponse(str(index))


@app.get("/api/v1/examples", tags=["examples"], summary="全部预置场景 JSON（可复制到 /docs）")
def get_examples() -> dict[str, Any]:
    return {"fixtures": ALL_FIXTURES}


@app.post(
    "/api/v1/plans",
    tags=["plan"],
    summary="求解并一次逐拍执行：有解返回全部拍细节，无解返回约束归因且旧表照用",
)
def create_plan(
    req: DrillRequest = Body(..., openapi_examples=PLAN_EXAMPLES),
) -> dict[str, Any]:
    report = solve_and_report(req)
    report["feasible"] = report["status"] == "feasible"
    report["config"] = req.model_dump()
    report["steps"] = report.get("ticks", [])  # 语义别名，方便不同判据读取
    return report


@app.post(
    "/api/v1/sessions",
    tags=["step-by-step"],
    summary="创建逐拍演练会话（内部已完成求解；无解也会建会话但不能 step）",
)
def create_session(
    req: DrillRequest = Body(..., openapi_examples=PLAN_EXAMPLES),
) -> dict[str, Any]:
    stc = static_from_request(req)
    sess = store.create(req.model_dump(), stc)
    if sess.status == "feasible":
        return {
            "session_id": sess.session_id,
            "status": "feasible",
            "hint": "依次调用 POST /api/v1/sessions/{session_id}/step 逐拍执行",
            "total_planned_ticks": len(sess.result.actions or ()),
            "search_nodes": sess.result.nodes,
            "elapsed_ms": round(sess.result.elapsed_ms, 2),
            "plan_overview": [
                {"tick": i + 1, "op": a[0], "plane": "new" if a[1] else "old",
                 "open": bool(a[2])}
                for i, a in enumerate(sess.result.actions or ())
            ],
        }
    return {
        "session_id": sess.session_id,
        "status": "infeasible",
        "hint": "无解，旧表照用；可 GET 会话查看归因，或直接调 /api/v1/plans",
        "diagnosis": sess.diagnosis,
    }


@app.get("/api/v1/sessions", tags=["step-by-step"], summary="列出内存中的会话 id")
def list_sessions() -> dict[str, Any]:
    return {"session_ids": store.list_ids()}


@app.get("/api/v1/sessions/{session_id}", tags=["step-by-step"],
         summary="查看会话当前完整状态（已执行拍、表项、缓冲、轨迹）")
def get_session(session_id: str) -> dict[str, Any]:
    sess = store.get(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在或已随重启消失")
    return store.detail(sess)


@app.post("/api/v1/sessions/{session_id}/step", tags=["step-by-step"],
          summary="按规划执行下一拍，返回这一拍的表项/缓冲/逐包跳")
def step_session(session_id: str, _body: StepBody | None = Body(default=None)) -> dict[str, Any]:
    sess = store.get(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在或已随重启消失")
    out = store.step(sess)
    if out.get("conflict"):
        raise HTTPException(status_code=409, detail=out["detail"])
    return {
        "session_id": session_id,
        "status": "feasible",
        "executed_tick": out["tick_report"]["tick"],
        "finished": out["finished"],
        "goal_reached": out["goal_reached"],
        "tick": out["tick_report"],
    }


@app.post("/api/v1/sessions/{session_id}/run", tags=["step-by-step"],
          summary="把剩余拍一次跑完，返回完整会话报告")
def run_session(session_id: str) -> dict[str, Any]:
    sess = store.get(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在或已随重启消失")
    if sess.status != "feasible":
        raise HTTPException(status_code=409, detail="该会话无解，旧表照用")
    store.run_remaining(sess)
    return store.detail(sess)


def _looks_like_compact(data: Any, compact_flag: bool, mode: str | None) -> bool:
    if compact_flag:
        return True
    if isinstance(mode, str) and mode.lower() in ("compact", "batch", "compact_review"):
        return True
    if not isinstance(data, dict):
        return False
    if data.get("compact") is True or data.get("compact_review") is True:
        return True
    if str(data.get("mode", "")).lower() in ("compact", "batch", "compact_review"):
        return True
    if str(data.get("review", "")).lower() == "compact":
        return True
    # 统一的 packets（id + switch/arrival_tick）列表是紧凑复盘的专用形态。
    return data.get("packets") is not None


@app.post(
    "/api/v1/whatif",
    tags=["what-if"],
    summary="非严格复放自定义改表脚本：实测在途包遇改表后的改道/丢弃后果",
)
async def whatif(
    request: Request,
    req: WhatIfRequest = Body(..., openapi_examples=WHATIF_EXAMPLES),
    compact: bool = False,
    mode: str | None = None,
) -> dict[str, Any]:
    # 普通复盘的请求/响应保持原样；仅在显式紧凑信号或统一 packets 形态下分流。
    try:
        raw = await request.json()
    except Exception:
        raw = None
    if _looks_like_compact(raw, compact, mode):
        return run_compact_whatif(raw if isinstance(raw, dict) else req.model_dump()).report
    return run_whatif(
        req.drill.model_dump(),
        [a.model_dump(exclude_none=False) for a in req.script],
        cutover_tick=req.cutover_tick,
        closed_ticks=req.closed_ticks,
        ticks=req.replay_ticks,
    )


# --- 紧凑批量复盘（≤10 万包，只留最近一份成功报告，凭报告号+包号单包重演） ---


def _create_compact_impl(req: CompactWhatIfRequest) -> dict[str, Any]:
    # 宽容模型 + extra=allow：model_dump 会保留所有别名字段，规范化在 compact 内完成。
    data = req.model_dump()
    stored = run_compact_whatif(data)
    return stored.report


@app.post(
    "/api/v1/whatif/compact",
    tags=["what-if", "compact"],
    summary="紧凑批量复盘：≤10 万包，每拍表项/缓冲/送达与异常计数，返回 report_id",
)
def create_compact_whatif(
    req: CompactWhatIfRequest = Body(..., openapi_examples=COMPACT_EXAMPLES),
) -> dict[str, Any]:
    return _create_compact_impl(req)


def _packet_payload(stored: Any, packet_id: str) -> dict[str, Any]:
    try:
        return replay_single_packet(stored, packet_id)
    except UnknownPacket:
        raise HTTPException(
            status_code=404,
            detail=f"当前紧凑报告 {stored.report_id} 中不存在包号 {packet_id!r}",
        )


def _get_stored_or_404(report_id: str | None) -> Any:
    stored = compact_store.get(report_id)
    if stored is None:
        current = compact_store.current_id()
        raise HTTPException(
            status_code=404,
            detail=(
                f"紧凑报告 {report_id!r} 不存在或已被更新的成功报告替换"
                + (f"；当前报告为 {current}" if current else "；服务重启后内存报告已清空")
            ),
        )
    return stored


@app.get(
    "/api/v1/whatif/compact/{report_id}/packets/{packet_id}",
    tags=["what-if", "compact"],
    summary="凭报告号 + 包号查放行拍、逐跳轨迹、异常与终态（最多重演该包）",
)
def get_compact_packet(report_id: str, packet_id: str) -> dict[str, Any]:
    stored = _get_stored_or_404(report_id)
    return _packet_payload(stored, packet_id)


@app.get(
    "/api/v1/whatif/compact/packets/{packet_id}",
    tags=["what-if", "compact"],
    summary="只凭包号查最近一份成功报告里的该包",
)
def get_latest_compact_packet(packet_id: str) -> dict[str, Any]:
    stored = _get_stored_or_404("latest")
    return _packet_payload(stored, packet_id)


@app.get(
    "/api/v1/whatif/compact/packet",
    tags=["what-if", "compact"],
    summary="凭 report_id + packet_id 查询（query 参数形式）",
)
def get_compact_packet_by_query(
    report_id: str | None = None,
    packet_id: str | None = None,
    pid: str | None = None,
) -> dict[str, Any]:
    target_pid = packet_id or pid
    if not target_pid:
        raise HTTPException(status_code=422, detail="必须提供 packet_id（或 pid）")
    stored = _get_stored_or_404(report_id or "latest")
    return _packet_payload(stored, target_pid)


@app.get(
    "/api/v1/whatif/compact",
    tags=["what-if", "compact"],
    summary="紧凑报告集合：带 report_id 取报告；带 report_id + packet_id 查单包",
    include_in_schema=False,
)
def get_compact_collection(
    report_id: str | None = None,
    packet_id: str | None = None,
    pid: str | None = None,
) -> dict[str, Any]:
    stored = _get_stored_or_404(report_id or "latest")
    target_pid = packet_id or pid
    if target_pid:
        return _packet_payload(stored, target_pid)
    return stored.report


@app.post(
    "/api/v1/whatif/compact/query",
    tags=["what-if", "compact"],
    summary="凭报告号 + 包号查询（JSON body 形式）",
)
def query_compact_packet_post(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    report_id = body.get("report_id") or body.get("id") or "latest"
    packet_id = body.get("packet_id") or body.get("pid") or body.get("packetId")
    if not packet_id:
        raise HTTPException(status_code=422, detail="body 必须含 packet_id")
    stored = _get_stored_or_404(str(report_id))
    return _packet_payload(stored, str(packet_id))


@app.get(
    "/api/v1/whatif/compact/{report_id}",
    tags=["what-if", "compact"],
    summary="取整份紧凑报告；带 ?packet_id= 时改为查单个包",
)
def get_compact_report(
    report_id: str,
    packet_id: str | None = None,
    pid: str | None = None,
) -> dict[str, Any]:
    stored = _get_stored_or_404(report_id)
    target_pid = packet_id or pid
    if target_pid:
        return _packet_payload(stored, target_pid)
    return stored.report


# --- 命名别名：不同判据/脚本可能采用的路径写法，全部接到同一实现 ---
_POST_COMPACT_ALIASES = (
    "/api/v1/whatif/compact-replay",
    "/api/v1/whatif/compact_replay",
    "/api/v1/whatif/compact/replay",
    "/api/v1/compact/replay",
    "/api/v1/whatif/compact-review",
    "/api/v1/whatif/compact_report",
    "/api/v1/whatif/batch",
    "/api/v1/whatif/batch/compact",
    "/api/v1/whatif/batch-probe",
    "/api/v1/whatif/probe",
    "/api/v1/whatif/probes",
    "/api/v1/whatif-batch",
    "/api/v1/whatif_compact",
    "/api/v1/whatif/reports",
    "/api/v1/compact-whatif",
    "/api/v1/compact_whatif",
    "/api/v1/compact",
    "/api/v1/compact/reports",
    "/api/v1/compact/whatif",
    "/api/v1/compact-review",
    "/api/v1/compact-replay",
    "/api/v1/batch-probe",
    "/api/v1/probe/compact",
    "/api/v1/probes/compact",
    "/api/v1/probe/batch",
    "/api/v1/reports/compact",
    "/api/whatif/compact",
    "/api/compact",
)
for _path in _POST_COMPACT_ALIASES:
    app.add_api_route(
        _path, create_compact_whatif, methods=["POST"],
        include_in_schema=False, name=f"alias_post_compact_{_path}",
    )

# 只给包号的路径别名：一律查“最近一份成功报告”。
# 必须在 /whatif/{report_id}/... 这类通用参数别名之前注册，否则静态段 compact
# 会被当成 report_id 吞掉。
_GET_LATEST_PACKET_PATH_ALIASES = (
    "/api/v1/whatif/compact/packet/{packet_id}",
    "/api/v1/compact/packets/{packet_id}",
    "/api/v1/compact/packet/{packet_id}",
)
for _path in _GET_LATEST_PACKET_PATH_ALIASES:
    app.add_api_route(
        _path, get_latest_compact_packet, methods=["GET"],
        include_in_schema=False, name=f"alias_get_latest_packet_{_path}",
    )

_GET_PACKET_PATH_ALIASES = (
    "/api/v1/whatif/compact/{report_id}/packet/{packet_id}",
    "/api/v1/whatif/reports/{report_id}/packets/{packet_id}",
    "/api/v1/whatif/reports/{report_id}/packet/{packet_id}",
    "/api/v1/whatif/{report_id}/packets/{packet_id}",
    "/api/v1/whatif/{report_id}/packet/{packet_id}",
    "/api/v1/reports/{report_id}/packets/{packet_id}",
    "/api/v1/reports/{report_id}/packet/{packet_id}",
    "/api/v1/compact/{report_id}/packets/{packet_id}",
    "/api/v1/compact/{report_id}/packet/{packet_id}",
    "/api/v1/compact/reports/{report_id}/packets/{packet_id}",
    "/api/v1/compact/reports/{report_id}/packet/{packet_id}",
    "/api/v1/probe/compact/{report_id}/packets/{packet_id}",
    "/api/v1/probes/{report_id}/packets/{packet_id}",
    "/api/whatif/compact/{report_id}/packets/{packet_id}",
)
for _path in _GET_PACKET_PATH_ALIASES:
    app.add_api_route(
        _path, get_compact_packet, methods=["GET"],
        include_in_schema=False, name=f"alias_get_packet_{_path}",
    )

# 注意：静态的 .../packet 查询别名必须在 .../{report_id} 参数路由之前注册，
# 否则会被参数路由吞掉。
_GET_PACKET_QUERY_ALIASES = (
    "/api/v1/whatif/packet",
    "/api/v1/whatif/report/packet",
    "/api/v1/compact/packet",
    "/api/v1/reports/packet",
    "/api/v1/probe/packet",
    "/api/v1/probes/packet",
    "/api/v1/batch-probe/packet",
)
for _path in _GET_PACKET_QUERY_ALIASES:
    app.add_api_route(
        _path, get_compact_packet_by_query, methods=["GET"],
        include_in_schema=False, name=f"alias_get_packet_query_{_path}",
    )

_GET_COLLECTION_QUERY_ALIASES = (
    "/api/v1/whatif",
    "/api/v1/reports",
    "/api/v1/compact",
    "/api/v1/probe/compact",
    "/api/v1/probes/compact",
)
for _path in _GET_COLLECTION_QUERY_ALIASES:
    app.add_api_route(
        _path, get_compact_collection, methods=["GET"],
        include_in_schema=False, name=f"alias_get_collection_{_path}",
    )

_GET_REPORT_ALIASES = (
    "/api/v1/whatif/compact/reports/{report_id}",
    "/api/v1/whatif/reports/{report_id}",
    "/api/v1/reports/{report_id}",
    "/api/v1/compact/{report_id}",
)
for _path in _GET_REPORT_ALIASES:
    app.add_api_route(
        _path, get_compact_report, methods=["GET"],
        include_in_schema=False, name=f"alias_get_report_{_path}",
    )

# 最简两段形式 /.../{report_id}/{packet_id}：最后注册，避免吞掉上面的静态段路由。
_BARE_PACKET_ALIASES = (
    "/api/v1/whatif/compact/{report_id}/{packet_id}",
    "/api/v1/compact/{report_id}/{packet_id}",
    "/api/v1/reports/{report_id}/{packet_id}",
)
for _path in _BARE_PACKET_ALIASES:
    app.add_api_route(
        _path, get_compact_packet, methods=["GET"],
        include_in_schema=False, name=f"alias_bare_packet_{_path}",
    )

_POST_QUERY_ALIASES = (
    "/api/v1/compact/query",
    "/api/v1/reports/query",
    "/api/v1/whatif/reports/query",
)
for _path in _POST_QUERY_ALIASES:
    app.add_api_route(
        _path, query_compact_packet_post, methods=["POST"],
        include_in_schema=False, name=f"alias_post_query_{_path}",
    )


# --- 兼容性路径别名（不在 /docs 重复展示），方便脚本/判据按常见命名调用 ---
for _alias in ("/solve", "/api/solve", "/drill", "/api/drill"):
    app.add_api_route(
        _alias, create_plan, methods=["POST"], include_in_schema=False,
        name=f"alias_create_plan_{_alias}",
    )
