# backend/app/api/routes/host.py
import asyncio
import json
import logging
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.responses import StreamingResponse

from app.api.deps import require_platform_secret
from app.core.config import settings
from app.host.registry import host_registry
from app.schemas.common import ApiResponse
from app.schemas.host import (
    HostAnalysisRequest,
    HostBindRequest,
    HostCompactRequest,
    HostConversationCreateRequest,
    HostConversationPatchRequest,
    HostMessageRequest,
    HostToolCatalogPatchRequest,
    HostToolCatalogReplaceRequest,
)
from app.schemas.agent import AgentEvent
from app.services.agent_run_service import AgentRunBusy, AgentRunCapacity, agent_run_service
from app.services.host_control_service import host_control_service
from app.services.session_service import session_service
from app.services.session_inspection import inspect_context, inspect_tools
from app.services.session_types import AgentSession
from app.services.durable_io import durable_io
from app.services.store import RunReplayExpired, store_service
from app.services.tool_catalog_service import (
    ToolCatalogConflictError,
    ToolCatalogValidationError,
    tool_catalog_service,
)

router = APIRouter(prefix="/api/v1/host", tags=["host"])

logger = logging.getLogger(__name__)


def _host_session(session_id: str, platform: dict) -> AgentSession:
    conversation = store_service.get_conversation_by_session(session_id)
    if conversation is None or conversation.get("deleted_at") or int(conversation.get("platform_id") or 0) != int(platform["platform_id"]):
        raise HTTPException(status_code=404, detail="目标宿主会话不存在")
    return session_service.get_or_create(session_id)


def _mutation_payload(result) -> dict:
    return {
        "revision": result.revision,
        "fingerprint": result.fingerprint,
        "changed": result.changed,
        "added": list(result.added),
        "updated": list(result.updated),
        "removed": list(result.removed),
        "tool_count": result.tool_count,
    }


def _sse(event: AgentEvent) -> str:
    lines = [f"event: {event.type}"]
    if event.seq is not None:
        lines.append(f"id: {event.seq}")
    lines.append(f"data: {event.model_dump_json()}")
    return "\n".join(lines) + "\n\n"


def _stream_end(last_seq: int, reason: str) -> str:
    payload = json.dumps({"last_seq": last_seq, "reason": reason}, ensure_ascii=False)
    return f"event: stream_end\ndata: {payload}\n\n"


@router.get("/public/embed/aethercore-embed.js", include_in_schema=False)
def get_public_embed_loader() -> FileResponse:
    """公开返回官方 embed loader，供宿主直接通过 AetherCore 域名加载。"""
    asset_path = settings.project_root / "host-adapters" / "universal" / "aethercore-embed.js"
    if not asset_path.exists():
        raise HTTPException(status_code=404, detail="官方 embed loader 不存在")
    return FileResponse(
        path=Path(asset_path),
        media_type="application/javascript",
        filename="aethercore-embed.js",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/analyze")
async def analyze_snapshot(
    request: HostAnalysisRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    """独立模型请求，不创建工作区、对话或工具执行环境。"""
    from app.services.host_analysis import analyze
    try:
        content = await analyze(int(platform["platform_id"]), request)
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, detail="分析超时") from exc
    except Exception as exc:
        logger.warning("Host analysis failed platform=%s type=%s", platform["platform_id"], type(exc).__name__)
        raise HTTPException(502, detail="分析暂不可用") from exc
    return ApiResponse(data={"content": content}, message="分析完成")


@router.post("/bind")
def bind_host(
    request: HostBindRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    """宿主平台绑定会话并注入能力。"""
    if platform["platform_key"] != request.platform_key:
        raise HTTPException(status_code=403, detail="平台密钥与目标平台不匹配")
    try:
        summary = host_registry.bind(request, platform=platform)
    except ToolCatalogConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        logger.warning("[host/bind] rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        logger.exception("[host/bind] runtime error: %s", exc)
        raise HTTPException(status_code=500, detail=f"运行时错误: {str(exc)}") from exc
    except FileNotFoundError as exc:
        logger.exception("[host/bind] file not found: %s", exc)
        raise HTTPException(status_code=500, detail=f"文件不存在: {str(exc)}") from exc
    except Exception as exc:
        logger.exception("[host/bind] unexpected error: %s", exc)
        raise HTTPException(status_code=500, detail=f"绑定失败: {type(exc).__name__}: {str(exc)}") from exc
    if request.tool_refresh_revision is not None:
        return ApiResponse(message="工具目录已刷新", data=summary)
    summary["workbench_url"] = (
        f"{settings.resolved_manage_frontend_public_base_url}"
        f"?embed_token={summary['token']}&session_id={summary['session_id']}"
    )
    return ApiResponse(message="宿主绑定成功", data=summary)


@router.post("/conversations")
def create_host_conversation(
    request: HostConversationCreateRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    """创建或幂等复用一个宿主会话，可直接指定隐藏状态。"""
    try:
        result = host_control_service.create_conversation(platform=platform, request=request)
    except ValueError as exc:
        logger.warning("[host/conversations/create] rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="宿主会话已创建", data=result)


@router.get("/conversations")
def list_host_conversations(
    external_user_id: str = Query(min_length=1, max_length=256),
    include_hidden: bool = False,
    include_archived: bool = False,
    include_deleted: bool = False,
    limit: int = Query(default=20, ge=1, le=200),
    cursor: int = Query(default=0, ge=0),
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    result = host_control_service.list_conversations(
        platform=platform,
        external_user_id=external_user_id,
        include_hidden=include_hidden,
        include_archived=include_archived,
        include_deleted=include_deleted,
        limit=limit,
        offset=cursor,
    )
    return ApiResponse(message="宿主会话列表", data=result)


@router.get("/conversations/{conversation_id}")
def get_host_conversation(
    conversation_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.get_conversation(platform=platform, conversation_id=conversation_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    return ApiResponse(message="宿主会话详情", data=result)


@router.get("/workspaces/{workspace_id}")
def get_host_workspace(
    workspace_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.get_workspace(platform=platform, workspace_id=workspace_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Workspace 不存在") from exc
    return ApiResponse(message="Workspace 详情", data=result)


@router.get("/workspaces/{workspace_id}/members")
def list_host_workspace_members(
    workspace_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.list_workspace_members(
            platform=platform,
            workspace_id=workspace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Workspace 不存在") from exc
    return ApiResponse(message="Workspace 成员列表", data=result)


@router.get("/workspaces/{workspace_id}/runtime")
def get_host_workspace_runtime(
    workspace_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.get_workspace_runtime(
            platform=platform,
            workspace_id=workspace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Workspace 不存在") from exc
    return ApiResponse(message="Workspace runtime 状态", data=result)


@router.patch("/conversations/{conversation_id}")
def patch_host_conversation(
    conversation_id: str,
    request: HostConversationPatchRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.patch_conversation(
            platform=platform,
            conversation_id=conversation_id,
            request=request,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ApiResponse(message="宿主会话已更新", data=result)


@router.post("/conversations/{conversation_id}/hide")
def hide_host_conversation(
    conversation_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.set_visibility(
            platform=platform,
            conversation_id=conversation_id,
            visibility="hidden",
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    return ApiResponse(message="宿主会话已隐藏", data=result)


@router.post("/conversations/{conversation_id}/restore")
def restore_host_conversation(
    conversation_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.set_visibility(
            platform=platform,
            conversation_id=conversation_id,
            visibility="normal",
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    return ApiResponse(message="宿主会话已恢复", data=result)


@router.delete("/conversations/{conversation_id}")
def delete_host_conversation(
    conversation_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        deleted = host_control_service.delete_conversation(platform=platform, conversation_id=conversation_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    if not deleted:
        raise HTTPException(status_code=409, detail="会话已删除")
    return ApiResponse(message="宿主会话已删除")


@router.post("/conversations/{conversation_id}/messages")
async def send_host_message(
    conversation_id: str,
    request: HostMessageRequest,
    platform: dict = Depends(require_platform_secret),
):
    try:
        result = await host_control_service.send_message(
            platform=platform,
            conversation_id=conversation_id,
            message=request.message,
            allow_network=request.allow_network,
            client_message_id=request.client_message_id,
            idempotency_key=request.idempotency_key,
            reasoning_effort=request.reasoning_effort,
        )
    except AgentRunCapacity as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "1"}) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if request.response_mode != "stream":
        return ApiResponse(message="Agent 运行已创建", data=result)

    run_id = str(result["run_id"])

    async def event_stream():
        cursor = 0
        queue, live = await agent_run_service.subscribe_from(run_id, cursor)
        try:
            async for event in agent_run_service.replay_events(run_id, str(result["session_id"]), cursor):
                cursor = int(event.seq or cursor)
                yield _sse(event)
                if event.type == "completed":
                    return
            while live:
                event = await queue.get()
                if event is None:
                    return
                if not event.seq or event.seq <= cursor:
                    continue
                cursor = event.seq
                yield _sse(event)
                if event.type == "completed":
                    return
        except RunReplayExpired as exc:
            yield _sse(AgentEvent(type="replay_expired", session_id=str(result["session_id"]), run_id=run_id,
                                  payload=exc.detail()))
        finally:
            await agent_run_service.unsubscribe(run_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@router.post("/conversations/{conversation_id}/compact")
async def compact_host_conversation(
    conversation_id: str,
    request: HostCompactRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    return await send_host_message(
        conversation_id,
        HostMessageRequest(message="/compact", **request.model_dump()),
        platform,
    )


@router.get("/conversations/{conversation_id}/assistant-messages")
def list_host_assistant_messages(
    conversation_id: str,
    limit: int = Query(default=20, ge=1, le=200),
    include_subagents: bool = True,
    run_status: str | None = Query(default=None),
    platform: dict = Depends(require_platform_secret),
    run_id: str | None = None,
) -> ApiResponse:
    statuses = {item.strip() for item in (run_status or "").split(",") if item.strip()} or None
    try:
        result = host_control_service.assistant_messages(
            platform=platform,
            conversation_id=conversation_id,
            limit=limit,
            include_subagents=include_subagents,
            run_statuses=statuses,
            run_id=run_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    return ApiResponse(message="最近 AI 回复", data=result)


@router.get("/runs/{run_id}")
def get_host_run(
    run_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = host_control_service.get_run(platform=platform, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="运行不存在") from exc
    return ApiResponse(message="运行详情", data=result)


@router.get("/runs/{run_id}/events")
def list_host_run_events(
    run_id: str,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=2000),
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        items = host_control_service.list_run_events(
            platform=platform,
            run_id=run_id,
            after_seq=after_seq,
            limit=limit,
        )
    except RunReplayExpired as exc:
        raise HTTPException(status_code=410, detail=exc.detail()) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="运行不存在") from exc
    return ApiResponse(message="运行事件", data={"items": items, "next_cursor": items[-1]["seq"] if items else None})


@router.get("/runs/{run_id}/events/stream")
async def stream_host_run_events(
    run_id: str,
    after_seq: int = Query(default=0, ge=0),
    platform: dict = Depends(require_platform_secret),
):
    try:
        run = host_control_service.get_run(platform=platform, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="运行不存在") from exc

    pruned_through = int(run.get("pruned_through_seq") or 0)
    if after_seq < pruned_through:
        raise HTTPException(status_code=410, detail=RunReplayExpired(run_id, pruned_through).detail())
    try:
        queue, live = await agent_run_service.subscribe_from(run_id, after_seq)
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail="运行不存在") from exc

    async def event_stream():
        last_seq = after_seq
        try:
            replay_events = await durable_io(agent_run_service.list_events_after, run_id, after_seq)
            queued_events: list[AgentEvent] = []
            closed_while_replaying = False
            while not queue.empty():
                item = queue.get_nowait()
                if item is None:
                    closed_while_replaying = True
                else:
                    queued_events.append(item)

            events_by_seq: dict[int, AgentEvent] = {}
            for event in [*replay_events, *queued_events]:
                seq = int(event.seq or 0)
                if seq > last_seq:
                    events_by_seq[seq] = event

            current_run = store_service.get_agent_run(run_id) or run
            closed_questions = (await durable_io(host_control_service.closed_question_ids, str(current_run["session_id"]))
                                if any(event.type == "ask_requested" for event in events_by_seq.values()) else set())
            for seq in sorted(events_by_seq):
                event = events_by_seq[seq]
                event_type, payload = host_control_service.project_replayed_interaction(
                    event.type, event.payload, seq, current_run, closed_questions,
                )
                if event_type != event.type:
                    event = event.model_copy(update={"type": event_type, "payload": payload})
                last_seq = seq
                yield _sse(event)
                if event.type == "completed":
                    yield _stream_end(last_seq, "completed")
                    return

            if closed_while_replaying:
                yield _stream_end(last_seq, "closed")
                return
            if not live:
                yield _stream_end(last_seq, "run_not_live")
                return

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield 'event: heartbeat\ndata: {}\n\n'
                    continue
                if event is None:
                    yield _stream_end(last_seq, "closed")
                    return
                seq = int(event.seq or 0)
                if seq <= last_seq:
                    continue
                last_seq = seq
                yield _sse(event)
                if event.type == "completed":
                    yield _stream_end(last_seq, "completed")
                    return
        except RunReplayExpired as exc:
            yield _sse(AgentEvent(type="replay_expired", session_id=str(run["session_id"]), run_id=run_id,
                                  payload=exc.detail()))
        finally:
            await agent_run_service.unsubscribe(run_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/cancel")
async def cancel_host_run(
    run_id: str,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    try:
        result = await host_control_service.cancel_run(platform=platform, run_id=run_id)
    except AgentRunBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="运行不存在") from exc
    return ApiResponse(message="运行取消请求已提交", data=result)


@router.get("/sessions/{session_id}/switch-targets")
def switch_targets(session_id: str, cursor: int = Query(0, ge=0), target: str | None = None,
                   platform: dict = Depends(require_platform_secret)) -> ApiResponse:
    from app.services import personal_memory

    anchor = store_service.get_conversation_by_session(session_id)
    if (not anchor or anchor["platform_id"] != platform["platform_id"] or not anchor["external_user_id"]
            or anchor["deleted_at"] or personal_memory.private(session_id)):
        raise HTTPException(404, "会话不可用")
    # 由已绑定的会话解析平台内部用户 ID，不能根据工号或显示名合并账号。
    params = [anchor["platform_id"], anchor["external_user_id"], anchor["external_org_id"]]
    sql = """SELECT c.session_id,c.conversation_id,c.title,c.updated_at FROM conversations c
        WHERE platform_id=? AND external_user_id=? AND external_org_id IS ? AND owner_user_id IS NULL
        AND deleted_at IS NULL AND archived_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM private_sessions p WHERE p.session_id=c.session_id)
        AND json_valid(metadata_json)
        AND (visibility='normal' OR (lower(host_name) LIKE '%welink%' AND json_extract(metadata_json,'$.chat_type')='private'))
        AND coalesce(json_extract(metadata_json,'$.chat_type'),'') NOT IN ('group','channel')
        AND coalesce(json_extract(metadata_json,'$.conversation_mode'),'') != 'group_member'"""
    for field in ("temporary", "subagent", "group_id", "is_group", "im_group_id", "groupId"):
        sql += f" AND coalesce(json_extract(metadata_json,'$.{field}'),0) IN (0,'')"
    if target:
        sql += " AND c.session_id=?"
        params.append(target)
    with store_service._connect() as db:
        rows = db.execute(sql + " ORDER BY updated_at DESC,conversation_id DESC LIMIT 11 OFFSET ?",
                          (*params, cursor)).fetchall()
    return ApiResponse(message="会话列表", data={"items": [dict(r) for r in rows[:10]], "more": len(rows) > 10})


@router.get("/sessions/{session_id}/context/status")
def host_context_status(session_id: str, platform: dict = Depends(require_platform_secret)) -> ApiResponse:
    return ApiResponse(data=inspect_context(_host_session(session_id, platform)))


@router.get("/sessions/{session_id}/effective-tools")
def host_effective_tools(session_id: str, platform: dict = Depends(require_platform_secret)) -> ApiResponse:
    return ApiResponse(data=inspect_tools(_host_session(session_id, platform)))


@router.get("/sessions/{session_id}/tools")
def get_host_tools(
    session_id: str,
    include_descriptors: bool = Query(default=False),
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    """Read the current host tool catalog without exposing unrelated session state."""
    session = _host_session(session_id, platform)
    snapshot = tool_catalog_service.snapshot(session)
    tools = [
        {
            "name": str(descriptor["name"]),
            "source_ids": list(snapshot.sources_by_name.get(str(descriptor["name"]), ("host:legacy",))),
            **({"descriptor": descriptor} if include_descriptors else {}),
        }
        for descriptor in snapshot.descriptors
    ]
    return ApiResponse(
        message="工具目录读取成功",
        data={
            "revision": snapshot.revision,
            "fingerprint": snapshot.fingerprint,
            "tool_count": len(tools),
            "tools": tools,
            "refresh_policy": session.tool_refresh_policy,
        },
    )


@router.put("/sessions/{session_id}/tools")
def replace_host_tools(
    session_id: str,
    request: HostToolCatalogReplaceRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    """Atomically replace a source-owned part of the host tool catalog."""
    session = _host_session(session_id, platform)
    try:
        result = tool_catalog_service.replace(
            session,
            [item.model_dump(mode="json") for item in request.tools],
            source_id=request.source_id,
            replace_all=request.replace_all,
            expected_revision=request.expected_revision,
        )
    except ToolCatalogConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ToolCatalogValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session_service.persist(session)
    return ApiResponse(message="工具目录已更新", data=_mutation_payload(result))


@router.patch("/sessions/{session_id}/tools")
def patch_host_tools(
    session_id: str,
    request: HostToolCatalogPatchRequest,
    platform: dict = Depends(require_platform_secret),
) -> ApiResponse:
    """Atomically add, update, and remove source-owned host tools."""
    session = _host_session(session_id, platform)
    upserts = [
        operation.tool.model_dump(mode="json")
        for operation in request.operations
        if operation.op == "upsert"
    ]
    removals = [
        operation.name
        for operation in request.operations
        if operation.op == "remove"
    ]
    try:
        result = tool_catalog_service.apply_operations(
            session,
            source_id=request.source_id,
            upserts=upserts,
            removals=removals,
            expected_revision=request.expected_revision,
        )
    except ToolCatalogConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ToolCatalogValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session_service.persist(session)
    return ApiResponse(message="工具目录增量更新成功", data=_mutation_payload(result))
