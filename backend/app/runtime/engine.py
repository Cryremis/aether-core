# backend/app/runtime/engine.py
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import sqlite3
import time
import uuid
from dataclasses import replace
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable
from datetime import datetime, timezone
from typing import Any

import httpx

from app.core.config import settings
from app.core.model_errors import ModelStreamError, cancelled_model_error, retryable_stream_error
from app.runtime.event_protocol import make_event
from app.runtime import timeline
from app.services.context import tool_surface
from app.services.context.context_pipeline import context_pipeline
from app.services.context.inference_telemetry import AttemptTiming, attempt_timing, request_prefix
from app.services.context.message_adapter import context_message_adapter
from app.services.context.model_profile import model_text, recover_optional_parameter, resolve_model_profile
from app.services import personal_memory
from app.services.context.runtime_types import ContextEventType, ContextIntegrityError, ContextOverflowError
from app.services.durable_io import durable_io, finish_on_cancel
from app.services.eval_fixtures import active_eval_fixtures
from app.services.file_service import file_service
from app.services.llm_client import llm_client
from app.services.llm_config_service import llm_config_service
from app.services.prompt_service import prompt_service
from app.services.runtime_metrics import metrics as runtime_metrics
from app.services.runtime_state import runtime_state_service
from app.services.session_service import session_service
from app.services.session_types import AgentSession
from app.services.store import store_service
from app.services.tool_service import ToolCatalogSnapshot, tool_service
from app.services.tool_display_service import tool_display_service
from app.services.tool_result_service import ToolExecutionResult, tool_result_renderer
from app.services.transcript_service import transcript_service

logger = logging.getLogger(__name__)


class _RunAborted(Exception):
    pass


class _RunTimedOut(Exception):
    pass


async def _snapshot_boundary(session, message):
    if session.workspace is None:
        return
    from app.services.context import workspace_versions
    try:
        message["work_version"] = await durable_io(workspace_versions.capture, session)
    except (ValueError, OSError):
        logger.warning("Workspace version unavailable", exc_info=True)
        message["work_version"] = ""


class AgentEngine:
    """AetherCore runtime loop with production context management."""

    _TOOL_PROGRESS_INTERVAL_SECONDS = 15.0
    _RETRYABLE_LLM_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504, 529}

    def _update_assistant_block(self, blocks: list[dict[str, Any]], block_id: str, **updates: Any) -> None:
        for block in blocks:
            if str(block.get("id")) == block_id:
                block.update(updates)
                return

    def _ensure_elapsed_block(
        self, blocks: list[dict[str, Any]], elapsed_ms: int, started_at_iso: str | None = None
    ) -> None:
        for item in blocks:
            if item.get("kind") == "elapsed":
                item["elapsed_ms"] = elapsed_ms
                return
        block: dict[str, Any] = {
            "id": f"elapsed_{uuid.uuid4().hex[:8]}",
            "kind": "elapsed",
            "elapsed_ms": elapsed_ms,
        }
        if started_at_iso:
            block["started_at"] = started_at_iso
        blocks.insert(0, block)

    async def _persist_assistant_round(
        self,
        session: AgentSession,
        *,
        turn_index: int,
        content: str | None,
        blocks: list[dict[str, Any]],
        tool_calls: list[dict[str, Any]] | None = None,
        visible_in_transcript: bool = True,
        run_id: str | None = None,
        reasoning_content: str | None = None,
        provider_payload: dict[str, Any] | None = None,
        attempt_id: str | None = None,
        status: str = "completed",
        presentation_only: bool = False,
    ) -> None:
        active = session.get_run(run_id) if run_id else None
        if active and attempt_id is None:
            attempt_id = active.attempt_id
            reasoning_content = active.reasoning_content
            provider_payload = active.provider_payload
        projection_only = bool(attempt_id and any(m.get("attempt_id") == attempt_id for m in session.messages))
        message = context_message_adapter.make_assistant_message(
            content=content,
            tool_calls=tool_calls,
            blocks=copy.deepcopy(blocks) if blocks and visible_in_transcript else None,
            turn_index=turn_index,
            run_id=run_id,
            reasoning_content=reasoning_content,
            provider_payload=provider_payload,
            attempt_id=attempt_id,
            status=status,
        )
        if not visible_in_transcript:
            message["visible_in_transcript"] = False
        if projection_only or presentation_only:
            message["projection_only"] = True
        if not projection_only and active and active.message_id:
            message["message_id"] = active.message_id
        if active and active.continuation_of:
            message["continuation_of"] = active.continuation_of
        message["provider_binding"] = session.provider_binding
        if any(b.get("finalAnswerId") == message.get("message_id") for b in blocks):
            await _snapshot_boundary(session, message)
        session.messages.append(message)
        if visible_in_transcript:
            session.transcript = transcript_service.append_item(
                [row for row in session.transcript if not run_id or row.get("runId") != run_id],
                transcript_service.assistant_item_from_blocks(
                    message_id=str(message.get("message_id") or ""),
                    blocks=blocks,
                    elapsed_ms=None,
                    streaming=False,
                    timestamp=message.get("timestamp"),
                    run_id=run_id,
                ),
            )
        await session_service.persist_async(session)

    def _next_turn_index(self, session: AgentSession) -> int:
        if not session.messages:
            return 1
        return max(int(message.get("turn_index", 0)) for message in session.messages) + 1

    def _emit_context_event(self, session, event_type, payload):
        if event_type == ContextEventType.Compacted:
            payload = {**payload, "compaction_triggered": True}
        return make_event(session, event_type.value, **payload)

    def _blocked_context_events(self, session, error, turn_count, started_at):
        detail = error.public_payload()
        yield self._emit_context_event(session, ContextEventType.Blocked, detail)
        yield make_event(session, "result", subtype="error_context_overflow", is_error=True,
                         turn_count=turn_count, stop_reason="context_overflow", **detail)
        yield make_event(session, "completed", elapsed_ms=int((time.perf_counter() - started_at) * 1000),
                         subtype="error_context_overflow", stop_reason="context_overflow")

    def _build_runtime_state_sections(self, session: AgentSession) -> list[str]:
        return runtime_state_service.build_runtime_context_sections(session)

    @staticmethod
    def _initial_snapshots(session):
        from app.cluster.database import unit_of_work

        with unit_of_work():
            board = runtime_state_service.get_workboard(session)
            elicitation = runtime_state_service.get_elicitation(session)
        return board, file_service.list_sidebar_files(session), elicitation

    def _turn_context(self, session):
        from app.cluster.database import unit_of_work

        with unit_of_work():
            destroyed = store_service.list_destroyed_subagent_ids_for_session(session.session_id)
            return destroyed, self._build_runtime_state_sections(session)

    def _extract_llm_error_message(self, exc: httpx.HTTPStatusError) -> str:
        response = exc.response
        text = response.text
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict) and error.get("message"):
                return f"LLM 服务报错: {str(error['message'])}"
            if payload.get("message"):
                return f"LLM 服务报错: {str(payload['message'])}"
        detail = text or str(exc)
        return f"LLM 服务报错: {detail}"

    def _is_context_overflow_error(self, message: str) -> bool:
        lowered = message.lower()
        if any(term in lowered for term in ("tokens per minute", "rate limit", "tpm limit")):
            return False
        patterns = [
            "prompt is too long",
            "prompt_too_long",
            "prompt too long",
            "context_length_exceeded",
            "context length exceeded",
            "maximum context length",
            "maximum input tokens",
            "input too long",
            "request too large",
            "too many tokens",
            "context window",
        ]
        return any(pattern in lowered for pattern in patterns)

    def _run_is_active(self, session: AgentSession, run_id: str) -> bool:
        return session.current_run_id() == run_id

    def _run_is_aborted(self, session: AgentSession, run_id: str) -> bool:
        return not self._run_is_active(session, run_id) or session.is_aborted(run_id)

    def _remaining_runtime(self, session: AgentSession, run_id: str) -> float | None:
        run = session.get_run(run_id)
        if not run or settings.agent_max_runtime_seconds <= 0:
            return None
        return max(0, run.started_at + settings.agent_max_runtime_seconds - time.time())

    async def _await_operation(self, session: AgentSession, run_id: str, operation: Awaitable):
        run = session.get_run(run_id)
        if run is None:
            return await operation
        if run.abort_event.is_set() or self._remaining_runtime(session, run_id) == 0:
            if inspect.iscoroutine(operation):
                operation.close()
            elif isinstance(operation, asyncio.Future):
                operation.cancel()
            if run.abort_event.is_set():
                raise _RunAborted()
            raise _RunTimedOut()
        task = asyncio.ensure_future(operation)
        abort = asyncio.create_task(run.abort_event.wait())
        try:
            done, _ = await asyncio.wait({task, abort}, timeout=self._remaining_runtime(session, run_id), return_when=asyncio.FIRST_COMPLETED)
            if abort in done:
                raise _RunAborted()
            if not done:
                raise _RunTimedOut()
            return task.result()
        finally:
            await self._cancel_wait_tasks(task, abort)

    async def _emit_aborted(
        self,
        session: AgentSession,
        *,
        run_id: str,
        started_at: float,
        interrupt_point: str,
    ) -> AsyncGenerator:
        partial_content = session.get_partial_content(run_id)
        yield make_event(
            session,
            "aborted",
            partial_content=partial_content,
            interrupt_point=interrupt_point,
        )
        yield make_event(
            session,
            "completed",
            elapsed_ms=int((time.perf_counter() - started_at) * 1000),
            subtype="aborted",
        )

    async def _cancel_tool_execution(self, execution_task: asyncio.Task[ToolExecutionResult]) -> ToolExecutionResult:
        execution_task.cancel()
        try:
            await execution_task
        except asyncio.CancelledError:
            pass
        return ToolExecutionResult.aborted()

    async def _cleanup_tool_execution(self, execution_task: asyncio.Task[Any]) -> None:
        try:
            await self._cancel_tool_execution(execution_task)
        except Exception:
            pass

    async def _cancel_wait_tasks(self, *tasks: asyncio.Task[Any] | None) -> None:
        pending = [task for task in tasks if task is not None]
        for task in pending:
            if not task.done():
                task.cancel()
        if not pending:
            return
        cleanup = asyncio.gather(*pending, return_exceptions=True)
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # 清理子任务完成后必须继续传播外层取消，不能吞掉父任务的取消请求。
            await cleanup
            raise

    async def _parallel_reads(self, session, run_id, batch, catalog, completed):
        """只调度明确声明的宿主读操作。完成事件实时发出，历史由调用方按原序提交。"""
        pending = {}
        session.mark_tool_running(run_id, tool_call_id=batch[0][0], tool_name=batch[0][1])
        try:
            for key, name, args, display in batch:
                yield make_event(session, "tool_started", id=key, tool_name=name,
                                 tool_display=display, input=args, timeout_seconds=args.get("timeout_seconds"))
                started = time.perf_counter()
                task = self._start_tool_execution(
                    session, tool_name=name, tool_input=args, run_id=run_id,
                    tool_call_id=key, output_event_queue=asyncio.Queue(), catalog_snapshot=catalog,
                )
                pending[task] = (key, name, display, started)
            while pending:
                done, _ = await self._await_operation(session, run_id, asyncio.wait(
                    pending, timeout=2, return_when=asyncio.FIRST_COMPLETED))
                now = time.perf_counter()
                if not done:
                    for key, name, display, started in pending.values():
                        yield make_event(session, "tool_progress", id=key, tool_name=name,
                                         tool_display=display, elapsed_ms=int((now-started)*1000))
                for task in done:
                    key, name, display, started = pending.pop(task)
                    try:
                        result = task.result()
                    except Exception as exc:
                        result = ToolExecutionResult.failure("tool.execution", "工具执行失败",
                            code="TOOL_EXECUTION_FAILED", message=str(exc), retryable=False)
                    elapsed = int((now-started)*1000)
                    runtime_metrics.observe_ms("tool_execution", elapsed)
                    completed[key] = result, elapsed
                    yield make_event(session, "tool_finished", id=key, tool_name=name, tool_display=display,
                                     output=tool_result_renderer.render(result), result=result.public_payload(),
                                     tool_exec_ms=elapsed)
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            session.clear_tool_running(run_id)

    def _start_tool_execution(
        self,
        session: AgentSession,
        *,
        tool_name: str,
        tool_input: dict[str, Any],
        run_id: str,
        tool_call_id: str,
        output_event_queue: asyncio.Queue[dict[str, Any]],
        catalog_snapshot: ToolCatalogSnapshot,
        validation_error: str | None = None,
    ) -> asyncio.Task[ToolExecutionResult]:
        if validation_error:
            async def invalid_arguments():
                if (fixtures := active_eval_fixtures.get()) is not None:
                    return fixtures.invoke(tool_name, tool_input, validation_error=validation_error)
                return ToolExecutionResult.failure("tool.invalid_arguments", "工具参数无效，未执行调用", code="TOOL_ARGUMENTS_INVALID", message=validation_error,
                                                   retryable=True, next_action="按工具 schema 生成完整 JSON 对象后，以新的调用重试")
            return asyncio.create_task(invalid_arguments())
        execute_kwargs: dict[str, Any] = {}
        try:
            signature = inspect.signature(tool_service.execute)
        except (TypeError, ValueError):
            signature = None
        if signature is not None and "run_id" in signature.parameters:
            execute_kwargs["run_id"] = run_id
        if signature is not None and "tool_call_id" in signature.parameters:
            execute_kwargs["tool_call_id"] = tool_call_id
        if signature is not None and "output_event_callback" in signature.parameters:
            async def emit_output_event(event) -> None:
                await output_event_queue.put(
                    {
                        "id": event.tool_call_id,
                        "tool_name": event.tool_name,
                        "stream": event.stream,
                        "text": event.text,
                        "seq": event.seq,
                        "timestamp": event.timestamp,
                    }
                )

            execute_kwargs["output_event_callback"] = emit_output_event
        if signature is not None and "catalog_snapshot" in signature.parameters:
            execute_kwargs["catalog_snapshot"] = catalog_snapshot
        from app.services.lifecycle_service import lifecycle_service
        return lifecycle_service.create_task(tool_service.execute(session, tool_name, tool_input, **execute_kwargs), label="tool_calls")

    async def _stream_llm_until_abort(
        self,
        session: AgentSession,
        run_id: str,
        stream: AsyncIterator[dict[str, Any]],
        timing: AttemptTiming | None = None,
    ) -> AsyncGenerator[dict[str, Any]]:
        """让无 chunk 的 LLM 等待也能被 abort event 立即唤醒。"""
        run = session.get_run(run_id)
        if run is None:
            async for chunk in stream:
                yield chunk
            return

        iterator = stream.__aiter__()

        async def next_chunk():
            token = attempt_timing.set(timing)
            try:
                return await iterator.__anext__()
            finally:
                attempt_timing.reset(token)

        try:
            while True:
                next_chunk_task = asyncio.create_task(next_chunk())
                abort_task = asyncio.create_task(run.abort_event.wait())
                try:
                    done, _ = await asyncio.wait({next_chunk_task, abort_task}, timeout=self._remaining_runtime(session, run_id), return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        raise _RunTimedOut()
                    if abort_task in done:
                        return
                    try:
                        chunk = next_chunk_task.result()
                    except StopAsyncIteration:
                        return
                    yield chunk
                finally:
                    await self._cancel_wait_tasks(next_chunk_task, abort_task)
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()

    async def stream_chat(
        self, session: AgentSession, message: str, *, run_id: str | None = None,
        replace_last_user_message: bool = False, client_message_id: str | None = None,
        persist_user_message: bool = True, visible_user_message: bool = True,
        user_message_kind: str = "user", reasoning_effort: str | None = None,
        attached_files: list[str] | None = None,
        resume_checkpoint: dict | None = None,
    ) -> AsyncGenerator:
        started = time.perf_counter()
        run_id = run_id or f"run_{uuid.uuid4().hex}"
        from app.services.market_skill_workspace import market_skill_workspace
        workspace = session.workspace
        skill_lease = market_skill_workspace.acquire_run(workspace)
        items = []
        try:
            if (
                message.strip().lower() == "/compact"
                and persist_user_message
                and visible_user_message
                and user_message_kind == "user"
                and not replace_last_user_message
            ):
                async for event in self._stream_user_compaction(session, run_id, started, items):
                    timeline.apply(items, event)
                    yield event
                return
            async for event in self._stream_chat(session, message, persisted_assistant_blocks=items, run_id=run_id,
                replace_last_user_message=replace_last_user_message, client_message_id=client_message_id,
                persist_user_message=persist_user_message, visible_user_message=visible_user_message,
                user_message_kind=user_message_kind, reasoning_effort=reasoning_effort,
                attached_files=attached_files, resume_checkpoint=resume_checkpoint):
                timeline.apply(items, event)
                yield event
        except _RunAborted:
            async for event in self._emit_aborted(session, run_id=run_id, started_at=started, interrupt_point="context_operation"):
                yield event
            session.finish_run(run_id)
        except _RunTimedOut:
            yield make_event(session, "result", subtype="error_runtime_limit", is_error=True, stop_reason="runtime_limit")
            yield make_event(session, "completed", subtype="error_runtime_limit", stop_reason="runtime_limit", elapsed_ms=int((time.perf_counter() - started) * 1000))
            session.finish_run(run_id)
        finally:
            if skill_lease:
                market_skill_workspace.release_run(workspace)

    def _recover_interrupted_tool_calls(self, session: AgentSession) -> None:
        from app.services.context.history_store import history_store

        history_store.recover_attempts(session)
        context_message_adapter.normalize_session(session)
        # 上一轮取消或崩溃可能留下未闭合调用。补充回执或未知结果，避免重跑有副作用的操作。
        known_results = {str(m.get("tool_call_id")) for m in session.messages if m.get("role") == "tool"}
        repaired = []
        for previous in session.messages:
            repaired.append(previous)
            for call in previous.get("tool_calls", []) or []:
                if str(call.get("id")) not in known_results:
                    receipt = history_store.tool_receipt(session.session_id, str(previous.get("run_id") or ""), str(call["id"]))
                    result_text = json.dumps(receipt, ensure_ascii=False) if receipt else '{"status":"unknown","message":"上一轮中断，缺少执行回执；先核对状态，禁止自动重复有副作用操作"}'
                    repaired.append(context_message_adapter.make_tool_message(tool_call_id=str(call["id"]),
                        content=result_text,
                        tool_name=str(call.get("function", {}).get("name", "")), turn_index=int(previous.get("turn_index", 0))))
        session.messages = repaired

    async def _stream_user_compaction(self, session: AgentSession, run_id: str, started: float, items: list[dict]) -> AsyncGenerator:
        """复用正常 run 的取消、审计和重连，命令文字不进入模型历史。"""
        run = session.begin_run(run_id)
        run.message_id = f"live-{run_id}"
        await durable_io(self._recover_interrupted_tool_calls, session)
        conversation = await asyncio.to_thread(store_service.get_conversation_by_session, session.session_id) or {}
        configured_runtime = await asyncio.to_thread(llm_config_service.resolve_for_conversation, conversation)
        config = await self._await_operation(
            session, run_id, llm_client.discover_limits(configured_runtime)
        )
        config = replace(
            config, token_calibration_factor=context_pipeline.state_store.get(session).token_calibration_factor
        )
        snapshot = await asyncio.to_thread(tool_service.create_catalog_snapshot, session)
        _, direct, deferred, tools = tool_surface.compile_catalog(session, snapshot)
        system, state = await asyncio.to_thread(
            prompt_service.compile_parts, session, conversation=conversation,
            runtime_sections=[*self._build_runtime_state_sections(session), tool_surface.listing(direct, deferred)],
        )
        destroyed = await asyncio.to_thread(store_service.list_destroyed_subagent_ids_for_session, session.session_id)
        history = [
            item for item in session.messages
            if str(item.get("subagent_id") or "") not in destroyed and item.get("kind") != "continuation_notice"
        ]
        run.turn_index = max((int(item.get("turn_index", 0)) for item in history), default=0)
        error_code = None
        yield make_event(session, "context_compaction_progress", stage="pruning")
        progress = asyncio.Queue()
        operation = asyncio.create_task(self._await_operation(
            session, run_id, context_pipeline.compact_session_async(
                session=session, llm_runtime=config, messages=[*system, *history, state], turn_index=run.turn_index,
                tools=tools, cause="user_command",
                progress=progress.put_nowait,
            ),
        ))
        next_stage = asyncio.create_task(progress.get())
        try:
            while not operation.done():
                done, _ = await asyncio.wait({operation, next_stage}, return_when=asyncio.FIRST_COMPLETED)
                if next_stage in done:
                    yield make_event(session, "context_compaction_progress", stage=next_stage.result())
                    next_stage = asyncio.create_task(progress.get())
            prepared = operation.result()
        except ContextOverflowError as exc:
            if exc.reason == "pinned_over_budget":
                error_code, reply = "COMPACTION_PINNED_OVER_BUDGET", str(exc)
            elif exc.reason.startswith("COMPACTION_"):
                error_code, reply = exc.reason, "本次摘要未完成，原上下文未改动，可重试。"
            else:
                error_code, reply = "COMPACTION_NO_PROGRESS", "当前会话没有可进一步安全压缩的历史，原上下文未改动。"
        except ContextIntegrityError:
            error_code = "COMPACTION_CONTEXT_CHANGED"
            reply = "本次压缩未提交。请重试，原上下文仍保留。"
        else:
            for event in prepared.events:
                yield self._emit_context_event(session, event.type, event.payload)
            plan = prepared.plan
            detail = prepared.events[0].payload
            reply = (f"上下文已压缩。\n\n"
                     f"- 估算输入从 **{plan.estimated_tokens_before:,}** 降到 **{plan.estimated_tokens_after:,}** tokens。\n"
                     f"- 处理了 **{plan.messages_affected}** 条历史记录。")
            if detail.get("degraded"):
                if plan.requires_llm_summary:
                    reply += "\n- 原生压缩不可用，已生成文本交接并保留原文归档。"
                else:
                    reply += "\n- 未生成完整语义摘要，已保留原文归档。需要精确细节时请回查原文。"
                error_code = detail.get("error_code")
        finally:
            await self._cancel_wait_tasks(operation, next_stage)
        yield make_event(session, "context_compaction_progress", stage="finished", error_code=error_code)
        part_id = f"{run.message_id}-compact"
        yield make_event(session, "assistant_visible_started")
        for paragraph in reply.splitlines(keepends=True):
            yield make_event(session, "content_delta", part_id=part_id, delta=paragraph)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        yield make_event(session, "content_completed", part_id=part_id)
        self._ensure_elapsed_block(items, elapsed_ms)
        await self._persist_assistant_round(session, turn_index=run.turn_index, content=reply, run_id=run_id,
            blocks=items, presentation_only=True)
        yield make_event(session, "result", subtype="success", is_error=False, result=reply,
                         **({"compaction_error_code": error_code} if error_code else {}))
        yield make_event(session, "completed", subtype="success", elapsed_ms=elapsed_ms)
        session.finish_run(run_id)

    async def _stream_chat(
        self,
        session: AgentSession,
        message: str,
        *,
        persisted_assistant_blocks: list[dict],
        run_id: str | None = None,
        replace_last_user_message: bool = False,
        client_message_id: str | None = None,
        persist_user_message: bool = True,
        visible_user_message: bool = True,
        user_message_kind: str = "user",
        reasoning_effort: str | None = None,
        attached_files: list[str] | None = None,
        resume_checkpoint: dict | None = None,
    ) -> AsyncGenerator:
        started_at = time.perf_counter()
        started_at_iso = datetime.now(timezone.utc).isoformat()
        if resume_checkpoint:
            started_at_iso = resume_checkpoint["started_at"]
            started_at -= max(0, time.time() - datetime.fromisoformat(started_at_iso).timestamp())
        response_started_at: float | None = None
        response_started_at_iso: str | None = None
        visible_started_emitted = False
        run_id = run_id or f"run_{uuid.uuid4().hex}"
        session.begin_run(run_id)
        from app.services.context.history_store import history_store
        from app.services.cross_chat_service import cross_chat_service
        if resume_checkpoint:
            session.get_run(run_id).started_at = datetime.fromisoformat(started_at_iso).timestamp()
        await durable_io(self._recover_interrupted_tool_calls, session)
        request_turn_index = (resume_checkpoint["turn_index"] if resume_checkpoint
                              else self._next_turn_index(session))
        run_view = session.active_run_view or {}
        admission_ms = run_view.get("admission_ms", 0) + run_view.get("scheduled_queue_ms", 0)
        session.get_run(run_id).turn_index = request_turn_index
        committed_user_message: dict[str, Any] | None = None
        if persist_user_message:
            if replace_last_user_message:
                replaced = self._replace_last_user_message(
                    session,
                    content=message,
                    turn_index=request_turn_index,
                )
                if not replaced:
                    committed_user_message = context_message_adapter.make_user_message(
                        message,
                        turn_index=request_turn_index,
                    )
                    session.messages.append(committed_user_message)
                else:
                    committed_user_message = session.messages[-1] if session.messages else None
            else:
                if visible_user_message:
                    committed_user_message = context_message_adapter.make_user_message(
                        message,
                        turn_index=request_turn_index,
                    )
                else:
                    committed_user_message = context_message_adapter.make_internal_user_message(
                        message,
                        turn_index=request_turn_index,
                        kind=user_message_kind,
                    )
                if visible_user_message and user_message_kind != "user":
                    committed_user_message["input_origin"] = user_message_kind
                session.messages.append(committed_user_message)
        if attached_files and committed_user_message is not None:
            committed_user_message["attached_files"] = attached_files
        session.touch()
        await session_service.persist_async(session)
        if persist_user_message and committed_user_message is None:
            for index in range(len(session.messages) - 1, -1, -1):
                candidate = session.messages[index]
                if str(candidate.get("role") or "") == "user" and int(candidate.get("turn_index") or 0) == request_turn_index:
                    committed_user_message = candidate
                    break
        conversation = await asyncio.to_thread(store_service.get_conversation_by_session, session.session_id)
        is_new_conversation = conversation is None or conversation.get("message_count", 0) == 0
        conversation_metadata = {}
        if conversation is not None:
            try:
                conversation_metadata = json.loads(conversation.get("metadata_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                conversation_metadata = {}
        if conversation is None:
            seed = await asyncio.to_thread(self._resolve_conversation_seed, session) or {}
            conversation = await durable_io(
                store_service.create_conversation,
                session_id=session.session_id,
                title=message.strip()[:80] or "新对话",
                host_name=session.host_name or str(seed.get("host_name") or "AetherCore"),
                platform_id=seed.get("platform_id"),
                owner_user_id=seed.get("owner_user_id"),
                external_user_id=seed.get("external_user_id"),
                external_org_id=seed.get("external_org_id"),
                metadata={"external_user_name": seed.get("external_user_name")}
                if seed.get("external_user_name")
                else None,
            )
            session.conversation_id = conversation.get("conversation_id")
            await session_service.persist_async(session)
        new_title = (
            message.strip()[:80] or "新对话"
            if is_new_conversation and not conversation_metadata.get("subagent")
            else None
        )
        await durable_io(
            store_service.touch_conversation,
            session.session_id,
            title=new_title,
            message_count=len(session.messages),
        )
        if committed_user_message is not None and visible_user_message:
            if persist_user_message:
                await _snapshot_boundary(session, committed_user_message)
                try:
                    await durable_io(personal_memory.observe, session, committed_user_message)
                except (ValueError, OSError, RuntimeError, sqlite3.Error):
                    logger.info("Personal memory learning skipped")
            committed_row = transcript_service.transcript_item_from_committed_message(committed_user_message)
            session.transcript = transcript_service.append_item(session.transcript, committed_row)
            await session_service.persist_async(session)
            yield make_event(
                session,
                "message_committed",
                message=committed_row,
                client_message_id=client_message_id,
                replace_last_user_message=replace_last_user_message,
            )

        configured_runtime = await asyncio.to_thread(llm_config_service.resolve_for_conversation, conversation)
        llm_runtime = await self._await_operation(session, run_id, llm_client.discover_limits(configured_runtime))
        from app.services.context.provider_adapters import binding
        from app.services.context.epoch import rebase_context
        current_binding = binding(llm_runtime)
        if resume_checkpoint and session.provider_binding != current_binding:
            raise RuntimeError("模型配置已变更，无法继续原请求")
        if session.provider_binding != current_binding:
            if (session.provider_binding or llm_runtime.api_format != "openai-compatible") and any(m.get("role") == "assistant" for m in session.messages):
                await session_service.persist_async(session)
                await durable_io(rebase_context, session, current_user_id=str(committed_user_message.get("message_id")) if committed_user_message else None,
                               reason="模型、协议、账户或历史版本变化")
            if session.provider_binding:
                session.context_state.update(token_calibration_factor=1.0, last_api_usage={},
                                             last_compaction_at=None, last_compaction_attempt_at=None)
            session.provider_binding = current_binding
            await session_service.persist_async(session)
        try:
            from app.services.mcp_runtime_service import mcp_runtime_service
            await mcp_runtime_service.ensure_catalog(session)
        except Exception:
            # 单个可选 MCP 不应阻止 Agent 使用其余能力启动。
            pass
        catalog_snapshot = await asyncio.to_thread(tool_service.create_catalog_snapshot, session)
        turn_count = 0
        last_stop_reason: str | None = None
        last_tool_fingerprint: str | None = None
        stall_rounds = 0
        max_turns = settings.agent_max_turns if settings.agent_max_turns > 0 else None
        if settings.clustered:
            board, files, elicitation = await durable_io(self._initial_snapshots, session)
        else:
            board = runtime_state_service.get_workboard(session)
            files = file_service.list_sidebar_files(session)
            elicitation = runtime_state_service.get_elicitation(session)
        yield make_event(
            session,
            "workboard_snapshot",
            snapshot=board.model_dump(mode="json"),
        )
        yield make_event(
            session,
            "files_snapshot",
            items=[item.model_dump(mode="json") for item in files],
        )
        yield make_event(
            session,
            "elicitation_snapshot",
            snapshot=elicitation.model_dump(mode="json"),
        )

        def maybe_emit_visible_started() -> dict[str, Any] | None:
            nonlocal response_started_at, response_started_at_iso, visible_started_emitted
            if visible_started_emitted:
                return None
            visible_started_emitted = True
            response_started_at = time.perf_counter()
            response_started_at_iso = datetime.now(timezone.utc).isoformat()
            return make_event(session, "assistant_visible_started")

        def current_response_elapsed_ms() -> int:
            baseline = response_started_at if response_started_at is not None else started_at
            return int((time.perf_counter() - baseline) * 1000)

        llm_retry_deadline = 0.0
        llm_retry_count = 0
        continuation_count = 0
        next_continuation_of = None
        llm_retry_delays = [1, 3, 5, 10, 10, 10, 10, 10]

        def take_llm_retry_delay(minimum_delay: float = 0) -> float | None:
            nonlocal llm_retry_deadline, llm_retry_count
            if llm_retry_deadline == 0.0:
                llm_retry_deadline = time.perf_counter() + settings.agent_model_retry_window_seconds
            if time.perf_counter() >= llm_retry_deadline or llm_retry_count >= settings.agent_model_retry_attempts:
                return None
            delay = max(llm_retry_delays[min(llm_retry_count, len(llm_retry_delays) - 1)], minimum_delay)
            delay = min(delay, max(0, llm_retry_deadline - time.perf_counter()))
            llm_retry_count += 1
            return delay

        from app.services.context.history_store import PRIVATE_READ_TOOLS
        # Keep retrieved material in tool role for the next model response only.
        private_results = {}
        from app.services import chat_media
        from app.services.context.model_profile import deployment_profile
        vision_enabled = deployment_profile(llm_runtime).get("vision") is not False
        media_notice_sent = False
        generated_count = 0

        async def compile_payload(messages):
            if any(m.get("_image_refs") for m in messages):
                messages = await durable_io(chat_media.prepare_images, session, messages, enabled=vision_enabled)
            payload = llm_client._payload(llm_runtime, messages, tools, stream=True, reasoning_effort=reasoning_effort)
            return messages, payload

        while True:
            turn_count += 1

            if turn_count > 1:
                refreshed_snapshot = await asyncio.to_thread(tool_service.create_catalog_snapshot, session)
                if refreshed_snapshot.fingerprint != catalog_snapshot.fingerprint:
                    previous_names = set(catalog_snapshot.host_descriptors_by_name)
                    current_names = set(refreshed_snapshot.host_descriptors_by_name)
                    yield make_event(
                        session,
                        "tool_catalog_changed",
                        previous_revision=catalog_snapshot.revision,
                        current_revision=refreshed_snapshot.revision,
                        added=sorted(current_names - previous_names),
                        removed=sorted(previous_names - current_names),
                        tool_count=len(refreshed_snapshot.schemas),
                    )
                catalog_snapshot = refreshed_snapshot

            visible_catalog, direct, deferred, tools = tool_surface.compile_catalog(session, catalog_snapshot)
            if llm_runtime.extra_body.get("tools") == []:
                tools, deferred = [], {}

            if self._run_is_aborted(session, run_id):
                if persisted_assistant_blocks or session.get_partial_content(run_id):
                    partial_text = session.get_partial_content(run_id) or None
                    self._ensure_elapsed_block(
                        persisted_assistant_blocks,
                        int((time.perf_counter() - started_at) * 1000),
                        response_started_at_iso or started_at_iso,
                    )
                    await self._persist_assistant_round(
                        session,
                        turn_index=request_turn_index,
                        content=partial_text,
                        blocks=persisted_assistant_blocks,
                        run_id=run_id,
                    )
                async for event in self._emit_aborted(
                    session,
                    run_id=run_id,
                    started_at=started_at,
                    interrupt_point="turn_start",
                ):
                    yield event
                session.finish_run(run_id)
                return
            
            runtime_seconds = int(time.perf_counter() - started_at)
            if settings.agent_max_runtime_seconds > 0 and runtime_seconds >= settings.agent_max_runtime_seconds:
                yield make_event(
                    session,
                    "result",
                    subtype="error_runtime_limit",
                    is_error=True,
                    turn_count=turn_count - 1,
                    runtime_seconds=runtime_seconds,
                    stop_reason=last_stop_reason,
                )
                yield make_event(
                    session,
                    "completed",
                    elapsed_ms=int((time.perf_counter() - started_at) * 1000),
                    subtype="error_runtime_limit",
                    stop_reason=last_stop_reason,
                )
                return

            if max_turns is not None and turn_count > max_turns:
                yield make_event(
                    session,
                    "result",
                    subtype="error_max_turns",
                    is_error=True,
                    turn_count=turn_count,
                    max_turns=max_turns,
                    stop_reason=last_stop_reason,
                )
                yield make_event(
                    session,
                    "completed",
                    elapsed_ms=int((time.perf_counter() - started_at) * 1000),
                    subtype="error_max_turns",
                    stop_reason=last_stop_reason,
                )
                return

            for steering in await cross_chat_service.apply_steering(session, run_id, request_turn_index, persisted_assistant_blocks):
                yield make_event(session, "message_committed",
                    message=transcript_service.transcript_item_from_committed_message(steering),
                    preceding_segment=steering.get("preceding_segment"))

            if settings.clustered:
                destroyed_subagent_ids, runtime_sections = await durable_io(self._turn_context, session)
            else:
                destroyed_subagent_ids = await asyncio.to_thread(
                    store_service.list_destroyed_subagent_ids_for_session, session.session_id)
                runtime_sections = self._build_runtime_state_sections(session)
            visible_messages = [
                message
                for message in session.messages
                if str(message.get("subagent_id") or "") not in destroyed_subagent_ids
                and (message.get("kind") != "continuation_notice" or message.get("run_id") == run_id)
            ]
            system_messages, state_tail = await asyncio.to_thread(
                prompt_service.compile_parts, session, conversation=conversation,
                runtime_sections=[*runtime_sections, tool_surface.listing(direct, deferred)],
            )
            request_tail = [state_tail]
            if llm_runtime.api_format != "openai-compatible":
                from app.services.context.provider_adapters import history_system_rules
                history_prefix_hash = hashlib.sha256(json.dumps(history_system_rules(visible_messages), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                tools_hash = hashlib.sha256(json.dumps(tools, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                if ((session.frozen_system_messages and session.frozen_system_messages != system_messages)
                    or (session.frozen_tools_hash and session.frozen_tools_hash != tools_hash)
                    or (session.frozen_history_prefix_hash and session.frozen_history_prefix_hash != history_prefix_hash)):
                    await session_service.persist_async(session)
                    await durable_io(rebase_context, session, current_user_id=str(committed_user_message.get("message_id")) if committed_user_message else None,
                                   reason="系统指令或工具目录前缀变化")
                    visible_messages = list(session.messages)
                session.frozen_system_messages = system_messages
                session.frozen_tools_hash = tools_hash
                session.frozen_history_prefix_hash = history_prefix_hash
                # 原生协议要求回放完整签名前缀。只追加变化的宿主观察，私有记忆始终留在临时尾部。
                previous_state = next((m for m in reversed(visible_messages) if m.get("kind") == "runtime_snapshot"), None)
                if not previous_state or previous_state["content"] != state_tail["content"]:
                    snapshot = context_message_adapter.make_internal_user_message(
                        state_tail["content"], turn_index=request_turn_index, kind="runtime_snapshot",
                    )
                    session.messages.append(snapshot)
                    visible_messages.append(snapshot)
                request_tail.clear()
            try:
                memory_text, memory_binding = await durable_io(personal_memory.runtime_context, session)
            except (ValueError, OSError, RuntimeError, sqlite3.Error):
                logger.warning("Personal memory unavailable, continuing without preferences")
                memory_text, memory_binding = "", None
            if private_results and memory_binding:
                visible_messages = [
                    {**m, "content": private_results[m["message_id"]][1]}
                    if m.get("message_id") in private_results and private_results[m["message_id"]][0] == memory_binding
                    else m for m in visible_messages
                ]
            if memory_text:
                request_tail.append({"role": "user", "kind": "request_runtime_state", "content": memory_text})
            raw_messages = [*system_messages, *visible_messages, *request_tail]
            if resolve_model_profile(llm_runtime).requires_reasoning(llm_runtime, tools) and await durable_io(history_store.restore_reasoning, session, llm_runtime):
                await session_service.persist_async(session)
            if llm_runtime.api_format != "openai-compatible" and any(
                message.get("role") == "assistant" and message.get("status") == "incomplete"
                and not message.get("provider_payload") and not message.get("projection_only") for message in visible_messages
            ):
                await session_service.persist_async(session)
                await durable_io(rebase_context, session, current_user_id=str(committed_user_message.get("message_id")) if committed_user_message else None,
                               reason="上次原生响应中断，尚未取得完整签名状态")
                visible_messages = list(session.messages)
                raw_messages = [*system_messages, *visible_messages, *request_tail]
                await session_service.persist_async(session)
            llm_runtime = replace(llm_runtime, token_calibration_factor=context_pipeline.state_store.get(session).token_calibration_factor)
            context_request = dict(session=session, llm_runtime=llm_runtime, messages=raw_messages,
                turn_index=request_turn_index, tools=tools, max_output_tokens=llm_client.output_limit(llm_runtime))
            try:
                prepared = await self._await_operation(session, run_id, context_pipeline.prepare_for_llm_async(**context_request))
                # 压缩后消息 ID 已变化，后续编译失败或供应商拒绝必须使用新窗口。
                if prepared.compacted:
                    context_request["messages"] = [*system_messages, *session.messages, *request_tail]
                try:
                    messages, prepared_payload = await compile_payload(prepared.messages)
                except ContextOverflowError as exc:
                    prepared = await self._await_operation(session, run_id, context_pipeline.recover_request_budget(
                        exc, **context_request))
                    if prepared.compacted:
                        context_request["messages"] = [*system_messages, *session.messages, *request_tail]
                    messages, prepared_payload = await compile_payload(prepared.messages)
            except ContextOverflowError as exc:
                for event in self._blocked_context_events(session, exc, turn_count, started_at):
                    yield event
                return

            for context_event in prepared.events:
                yield self._emit_context_event(session, context_event.type, context_event.payload)
            if await durable_io(cross_chat_service.has_steering, session, run_id):
                # 摘要等待期间收到的插话先入账，重新编译，不消耗模型轮次。
                turn_count -= 1
                continue
            if not media_notice_sent and any(len(m.get("_images", [])) < len(m.get("_image_refs", [])) for m in messages):
                media_notice_sent = True
                yield make_event(session, "media_notice", message="部分图片未传入模型，已保留文件路径。"
                                 if vision_enabled else "当前模型未使用视觉输入，已切换为文件路径和工具处理。")

            assistant_content = ""
            generated_links = []
            assistant_reasoning = None
            provider_payload = None
            attempt_id = f"attempt_{uuid.uuid4().hex}"
            active = session.get_run(run_id)
            if active:
                active.attempt_id = attempt_id
                active.step_id = f"{run_id}:step:{turn_count}"
                active.message_id = f"msg_{uuid.uuid4().hex}"
                active.continuation_of = next_continuation_of
                next_continuation_of = None
                active.reasoning_content = None
                active.provider_payload = None
                session.set_partial_content(run_id, "")
            last_stop_reason = "missing_finish"
            tool_calls: dict[int, dict[str, str]] = {}
            finish_reason = ""
            active_reasoning_block_id = ""
            active_content_block_id = ""
            had_reasoning_output = False
            last_usage_payload: dict[str, int] | None = None
            from app.services.context.history_store import history_store
            if active:
                active.context_system_messages = copy.deepcopy(system_messages)
                active.context_tail = copy.deepcopy(request_tail)
                active.context_tools = copy.deepcopy(tools) if prepared_payload.get("tools") else []
            attempt_started = time.perf_counter()
            checkpoint = None
            if (settings.clustered and settings.runtime_recovery_attempts and turn_count == 1
                    and not (continuation_count or private_results or llm_retry_count or persisted_assistant_blocks)):
                checkpoint = {"ledger_revision": session.ledger_revision, "turn_index": request_turn_index}
            prefix_audit = await durable_io(history_store.start_attempt, session.session_id, attempt_id, {
                "purpose": "conversation",
                "model": llm_runtime.model, "api_format": llm_runtime.api_format,
                "run_id": run_id, "trace_id": run_id, "turn_index": request_turn_index,
                "message_id": active.message_id if active else None, "step_id": active.step_id if active else None,
                "continuation_of": active.continuation_of if active else None,
                "request_hash": hashlib.sha256(json.dumps(prepared_payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                "message_count": len(messages), "output_limit": llm_client.output_limit(llm_runtime),
                "context_epoch": session.context_epoch, "deployment_binding": session.provider_binding,
                "sampling_sources": llm_runtime.sampling_sources,
                "effective_parameters": llm_client.describe_parameters(llm_runtime, prepared_payload, reasoning_effort=reasoning_effort),
                "budget": {key: getattr(prepared.state, key) for key in ("budget_source", "context_window", "effective_window", "target_input_tokens", "blocking_limit", "token_calibration_factor")},
                "input_message_refs": [{"message_id": message.get("message_id"),
                    "checkpoint_sources": (message.get("compression_meta") or {}).get("source_message_ids", [])}
                    for message in session.messages if message.get("message_id") and not message.get("projection_only")
                    and not message.get("is_boundary_marker") and str(message.get("subagent_id") or "") not in destroyed_subagent_ids],
                "excluded_messages": [{"message_id": message.get("message_id"), "reason": "display_projection" if message.get("projection_only") else "boundary_marker" if message.get("is_boundary_marker") else "destroyed_subagent"}
                    for message in session.messages if message.get("projection_only") or message.get("is_boundary_marker") or str(message.get("subagent_id") or "") in destroyed_subagent_ids],
                "model_profile": resolve_model_profile(llm_runtime).profile_id,
                "reasoning_effort_source": "request" if reasoning_effort is not None else llm_runtime.sampling_sources.get("reasoning_effort", "model_default"),
                "estimated_input_tokens": prepared.state.last_known_token_estimate,
                "tool_names": llm_client.describe_replay(llm_runtime, prepared_payload)["tool_names"],
                "tool_catalog_revision": catalog_snapshot.revision,
                "replay_projection": llm_client.describe_replay(llm_runtime, prepared_payload),
            }, prefix=request_prefix(prepared_payload, session.provider_binding), checkpoint=checkpoint)
            timing = AttemptTiming(db_overhead_ms=admission_ms + (time.perf_counter() - attempt_started) * 1000)
            admission_ms = 0
            measured_stream = self._stream_llm_until_abort(
                session, run_id,
                llm_client.stream_chat_completion(llm_runtime, messages, tools,
                    reasoning_effort=reasoning_effort, prepared_payload=prepared_payload),
                timing,
            )

            async def persist_measurement() -> dict:
                await measured_stream.aclose()
                values = {**timing.metrics(), "compaction_triggered": bool(prepared.compacted)}
                for key in ("ttft_ms", "llm_e2e_ms", "queue_db_overhead_ms"):
                    if values.get(key) is not None:
                        runtime_metrics.observe_ms(key, values[key])
                try:
                    await durable_io(history_store.update_attempt_telemetry, session.session_id, attempt_id, values)
                except Exception:
                    logger.exception("Failed to persist inference metrics for attempt %s", attempt_id)
                return values

            try:
                async for chunk in measured_stream:
                    timing.observe(chunk)
                    if isinstance(chunk.get("provider_payload"), dict):
                        provider_payload = chunk["provider_payload"]
                        if generated_links and llm_runtime.api_format == "openai-responses":
                            # 原生回放保留可引用的文件路径，排除生图结果中的大段 base64。
                            provider_payload["items"].append({"role": "assistant", "content": "".join(generated_links)})
                        if active:
                            active.provider_payload = provider_payload
                    if self._run_is_aborted(session, run_id):
                        if persisted_assistant_blocks or session.get_partial_content(run_id):
                            partial_text = session.get_partial_content(run_id) or None
                            self._ensure_elapsed_block(
                                persisted_assistant_blocks,
                                int((time.perf_counter() - started_at) * 1000),
                                response_started_at_iso or started_at_iso,
                            )
                            await self._persist_assistant_round(
                                session,
                                turn_index=request_turn_index,
                                content=partial_text,
                                blocks=persisted_assistant_blocks,
                                run_id=run_id,
                            )
                        async for event in self._emit_aborted(
                            session,
                            run_id=run_id,
                            started_at=started_at,
                            interrupt_point="llm_stream",
                        ):
                            yield event
                        session.finish_run(run_id)
                        return
                    if isinstance(chunk.get("usage"), dict):
                        last_usage_payload = dict(chunk["usage"])
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    finish_reason = choice.get("finish_reason") or finish_reason
                    if finish_reason:
                        last_stop_reason = str(finish_reason)

                    reasoning_field = "reasoning_content" if delta.get("reasoning_content") is not None else "reasoning"
                    reasoning_delta = model_text(delta.get(reasoning_field))
                    if isinstance(reasoning_delta, str):
                        assistant_reasoning = (assistant_reasoning or "") + reasoning_delta
                        if active:
                            active.reasoning_content = assistant_reasoning
                    if reasoning_delta:
                        had_reasoning_output = True
                        visible_started_event = maybe_emit_visible_started()
                        if visible_started_event is not None:
                            yield visible_started_event
                        if not active_reasoning_block_id:
                            active_reasoning_block_id = f"reasoning_{uuid.uuid4().hex}"
                        yield make_event(session, "reasoning_delta", round=turn_count, delta=reasoning_delta,
                                         attempt_id=attempt_id, part_id=active_reasoning_block_id)

                    parts = delta.get("content")
                    images = chat_media.generated_images(delta)
                    if images and isinstance(parts, list):
                        parts = [part for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)]
                    content_delta = model_text(parts) or ""
                    if images:
                        for encoded in images[:chat_media.MAX_IMAGES - generated_count]:
                            generated_count += 1
                            try:
                                link = await durable_io(chat_media.save_generated_image, session, encoded)
                                generated_links.append(link)
                                content_delta += link
                            except ValueError:
                                content_delta += "\n\n图片格式无效或超过 5 MiB，无法保存。\n\n"
                        files = await durable_io(file_service.list_sidebar_files, session)
                        yield make_event(session, "files_snapshot", items=[item.model_dump(mode="json") for item in files])
                    if content_delta:
                        if active_reasoning_block_id:
                            yield make_event(session, "reasoning_completed", part_id=active_reasoning_block_id)
                            active_reasoning_block_id = ""
                        visible_started_event = maybe_emit_visible_started()
                        if visible_started_event is not None:
                            yield visible_started_event
                        assistant_content += content_delta
                        session.set_partial_content(run_id, assistant_content)
                        if not active_content_block_id:
                            active_content_block_id = f"content_{uuid.uuid4().hex}"
                        yield make_event(session, "content_delta", round=turn_count, delta=content_delta,
                                         attempt_id=attempt_id, part_id=active_content_block_id)

                    for tool_call in delta.get("tool_calls") or []:
                        try:
                            index = int(tool_call.get("index", 0))
                            function = tool_call.get("function") or {}
                            if not isinstance(function, dict) or not isinstance(function.get("name", ""), str):
                                raise ValueError("invalid tool function")
                        except (ValueError, TypeError, AttributeError) as exc:
                            raise ModelStreamError("模型工具片段不完整") from exc
                        current = tool_calls.setdefault(
                            index,
                            {
                                "id": tool_call.get("id") or f"call_{uuid.uuid4().hex}",
                                "name": "",
                                "arguments": "",
                            },
                        )
                        if tool_call.get("id"):
                            current["id"] = tool_call["id"]
                        if function.get("name"):
                            current["name"] += function["name"]
                        arguments_delta = model_text(function.get("arguments")) or ""
                        if arguments_delta:
                            current["arguments"] += arguments_delta
                        yield make_event(
                            session,
                            "tool_call_delta",
                            round=turn_count,
                            index=index,
                            id=current["id"],
                            tool_name=current["name"],
                            arguments_delta=arguments_delta,
                            attempt_id=attempt_id,
                        )
            except httpx.HTTPStatusError as exc:
                await durable_io(history_store.save_attempt, session.session_id, attempt_id,
                    {"error_type": type(exc).__name__, "http_status": exc.response.status_code}, "failed")
                error_message = self._extract_llm_error_message(exc)
                if (vision_enabled and any(m.get("_images") for m in messages)
                        and exc.response.status_code in {400, 413, 415, 422}
                        and not (assistant_content or assistant_reasoning or tool_calls or provider_payload)
                        and (exc.response.status_code in {413, 415} or any(word in error_message.lower()
                             for word in ("image", "vision", "multimodal", "content must be a string", "图片", "图像", "多模态")))):
                    vision_enabled = False
                    media_notice_sent = False
                    turn_count -= 1
                    continue
                negotiation_config = replace(llm_runtime, sampling={**llm_runtime.sampling, "reasoning_effort": reasoning_effort}) if reasoning_effort is not None else llm_runtime
                negotiated = recover_optional_parameter(negotiation_config, error_message) if exc.response.status_code in {400, 422} else None
                if negotiated and not (assistant_content or assistant_reasoning or tool_calls):
                    llm_runtime, parameter = negotiated
                    logger.warning("Model parameter compatibility recovery: run=%s parameter=%s", run_id, parameter)
                    if parameter == "reasoning_effort":
                        reasoning_effort = None
                    from app.services.context.provider_adapters import binding
                    if llm_runtime.api_format != "openai-compatible":
                        await session_service.persist_async(session)
                        await durable_io(rebase_context, session, current_user_id=str(committed_user_message.get("message_id")) if committed_user_message else None, reason="服务参数兼容恢复")
                    session.provider_binding = binding(llm_runtime)
                    await session_service.persist_async(session)
                    continue
                if (exc.response.status_code in {400, 413, 422} and self._is_context_overflow_error(error_message)
                        and not (assistant_content or assistant_reasoning or tool_calls or provider_payload)):
                    overflow = ContextOverflowError("模型服务拒绝了当前上下文", state=prepared.state,
                        token_estimate=prepared.state.last_known_token_estimate, reason="provider_overflow")
                    try:
                        recovered = await self._await_operation(session, run_id, context_pipeline.recover_request_budget(
                            overflow, **context_request))
                    except ContextOverflowError as recovery_exc:
                        for event in self._blocked_context_events(session, recovery_exc, turn_count, started_at):
                            yield event
                        return
                    for context_event in recovered.events:
                        yield self._emit_context_event(session, context_event.type, context_event.payload)
                    continue
                # 网关偶发 5xx/限流时复用同一退避窗口；本轮已有输出则不重放，避免前端出现重复内容。
                if (
                    exc.response.status_code in self._RETRYABLE_LLM_STATUS_CODES
                    and not assistant_content
                    and not tool_calls
                    and not active_reasoning_block_id
                    and not active_content_block_id
                ):
                    retry_after = (getattr(exc.response, "headers", {}) or {}).get("retry-after", "0")
                    try:
                        cooldown = max(0, float(retry_after))
                    except (TypeError, ValueError):
                        cooldown = 0
                    delay = take_llm_retry_delay(cooldown)
                    if delay is not None:
                        yield make_event(
                            session,
                            "stream_retry",
                            round=turn_count,
                            attempt=llm_retry_count,
                            delay=delay,
                            reason="upstream_status",
                        )
                        await self._await_operation(session, run_id, asyncio.sleep(delay))
                        continue
                raise RuntimeError(error_message) from exc
            except (httpx.TransportError, ModelStreamError, RuntimeError, ExceptionGroup) as exc:
                if cancelled_model_error(exc):
                    raise asyncio.CancelledError() from exc
                if not retryable_stream_error(exc):
                    await durable_io(history_store.save_attempt, session.session_id, attempt_id,
                        {"content": assistant_content, "reasoning_content": assistant_reasoning,
                         "provider_payload": provider_payload, "tool_calls": tool_calls}, "incomplete")
                    if assistant_content or assistant_reasoning:
                        await self._persist_assistant_round(session, turn_index=request_turn_index,
                            content=assistant_content, blocks=persisted_assistant_blocks, run_id=run_id,
                            reasoning_content=assistant_reasoning, provider_payload=provider_payload,
                            attempt_id=attempt_id, status="incomplete")
                    raise
                # 保留已发布片段后续写；当前生成的工具尚未执行，不能把残缺参数当成调用。
                await durable_io(history_store.save_attempt, session.session_id, attempt_id,
                    {"content": assistant_content, "reasoning_content": assistant_reasoning,
                     "provider_payload": provider_payload, "tool_calls": tool_calls, "error_type": type(exc).__name__}, "incomplete")
                delay = take_llm_retry_delay()
                if delay is not None:
                    if assistant_content or assistant_reasoning:
                        if active_content_block_id:
                            self._update_assistant_block(persisted_assistant_blocks, active_content_block_id, status="incomplete")
                            yield make_event(session, "content_completed", part_id=active_content_block_id, status="incomplete")
                        await self._persist_assistant_round(session, turn_index=request_turn_index,
                            content=assistant_content or None, blocks=persisted_assistant_blocks, run_id=run_id,
                            reasoning_content=assistant_reasoning, provider_payload=None, attempt_id=attempt_id,
                            status="incomplete", visible_in_transcript=False)
                    if assistant_content or assistant_reasoning or tool_calls:
                        session.messages.append(context_message_adapter.make_internal_user_message(
                            "[运行状态] 上次生成中断，该次提出的工具尚未执行。请基于已保留的正文和已完成工具回执继续当前任务，不要重复已完成操作；需要工具时重新生成完整调用。",
                            turn_index=request_turn_index, kind="continuation_notice"))
                        session.messages[-1]["run_id"] = run_id
                        await session_service.persist_async(session)
                        next_continuation_of = attempt_id
                    logger.warning("Recovering model stream: run=%s attempt=%s type=%s", run_id, attempt_id, type(exc).__name__)
                    yield make_event(
                        session,
                        "stream_retry",
                        round=turn_count,
                        attempt=llm_retry_count,
                        delay=delay,
                        reason="protocol_recovery" if isinstance(exc, ModelStreamError) else "transport",
                    )
                    await self._await_operation(session, run_id, asyncio.sleep(delay))
                    continue
                if assistant_content.strip() or assistant_reasoning:
                    tool_calls = {}
                    last_stop_reason = "stream_interrupted"
                else:
                    raise
            except BaseExceptionGroup as exc:
                if cancelled_model_error(exc):
                    raise asyncio.CancelledError() from exc
                raise
            except Exception:
                # SSE 格式错误等非传输错误也必须保存已发布片段，不能等用户下一轮才恢复。
                await durable_io(history_store.save_attempt, session.session_id, attempt_id,
                    {"content": assistant_content, "reasoning_content": assistant_reasoning,
                     "provider_payload": provider_payload, "tool_calls": tool_calls}, "incomplete")
                if assistant_content or assistant_reasoning:
                    await self._persist_assistant_round(session, turn_index=request_turn_index,
                        content=assistant_content, blocks=persisted_assistant_blocks, run_id=run_id,
                        reasoning_content=assistant_reasoning, provider_payload=provider_payload,
                        attempt_id=attempt_id, status="incomplete")
                raise
            finally:
                metrics = await finish_on_cancel(persist_measurement())

            yield make_event(session, "inference_telemetry", attempt_id=attempt_id, run_id=run_id,
                             turn_index=request_turn_index, telemetry={**prefix_audit, **metrics})

            if self._run_is_aborted(session, run_id):
                if persisted_assistant_blocks or session.get_partial_content(run_id):
                    self._ensure_elapsed_block(
                        persisted_assistant_blocks,
                        int((time.perf_counter() - started_at) * 1000),
                        response_started_at_iso or started_at_iso,
                    )
                    await self._persist_assistant_round(
                        session,
                        turn_index=request_turn_index,
                        content=session.get_partial_content(run_id) or None,
                        blocks=persisted_assistant_blocks,
                        run_id=run_id,
                    )
                async for event in self._emit_aborted(
                    session,
                    run_id=run_id,
                    started_at=started_at,
                    interrupt_point="llm_stream",
                ):
                    yield event
                session.finish_run(run_id)
                return

            if llm_runtime.api_format == "openai-compatible" and tool_calls:
                historical_ids = {str(call.get("id")) for item in session.messages for call in item.get("tool_calls", [])}
                seen_calls = {}
                for index, call in list(tool_calls.items()):
                    call_id = str(call["id"])
                    if call_id in seen_calls:
                        previous = seen_calls[call_id]
                        if (previous["name"], previous["arguments"]) != (call["name"], call["arguments"]):
                            previous["protocol_error"] = "模型在同一批中复用了工具标识且参数不同；本次未执行，请重新生成完整调用。"
                        del tool_calls[index]
                        continue
                    seen_calls[call_id] = call
                    if call_id in historical_ids:
                        call["id"] = f"call_{uuid.uuid4().hex}"
            await durable_io(history_store.save_attempt, session.session_id, attempt_id,
                {"content": assistant_content, "reasoning_content": assistant_reasoning, "tool_calls": tool_calls,
                 "provider_payload": provider_payload, "stop_reason": last_stop_reason, "usage": last_usage_payload or {}},
                "completed" if last_stop_reason in {"stop", "tool_calls"} else "incomplete")
            if not (assistant_content.strip() or assistant_reasoning or tool_calls):
                delay = take_llm_retry_delay()
                if delay is not None:
                    yield make_event(session, "stream_retry", round=turn_count, attempt=llm_retry_count, delay=delay, reason="empty_response")
                    await self._await_operation(session, run_id, asyncio.sleep(delay))
                    continue
            invalid_calls = bool(tool_calls) and (llm_runtime.extra_body.get("tools") == [] or last_stop_reason not in {"tool_calls", "stop"})
            if invalid_calls:
                await durable_io(history_store.save_attempt, session.session_id, attempt_id,
                    {"content": assistant_content, "reasoning_content": assistant_reasoning, "tool_calls": tool_calls}, "invalid")
                delay = take_llm_retry_delay()
                tool_calls, provider_payload = {}, None
                if delay is not None:
                    if assistant_content or assistant_reasoning:
                        await self._persist_assistant_round(session, turn_index=request_turn_index, content=assistant_content or None,
                            blocks=persisted_assistant_blocks, run_id=run_id, reasoning_content=assistant_reasoning,
                            provider_payload=None, attempt_id=attempt_id, status="incomplete", visible_in_transcript=False)
                    notice = "本次工具提议未执行：当前请求未开放工具，请直接回答。" if llm_runtime.extra_body.get("tools") == [] else "上次工具调用未完整生成且尚未执行，请继续当前任务，需要工具时重新生成完整参数。"
                    session.messages.append(context_message_adapter.make_internal_user_message(
                        "[运行状态] " + notice + "不要重复已完成的工具操作。", turn_index=request_turn_index, kind="continuation_notice"))
                    session.messages[-1]["run_id"] = run_id
                    await session_service.persist_async(session)
                    next_continuation_of = attempt_id
                    yield make_event(session, "stream_retry", round=turn_count, attempt=llm_retry_count, delay=delay, reason="tool_call_recovery")
                    await self._await_operation(session, run_id, asyncio.sleep(delay))
                    continue
                last_stop_reason = "stream_interrupted"
            elif last_stop_reason in {"stop", "tool_calls"} and (assistant_content.strip() or assistant_reasoning or tool_calls):
                # 每个有效生成结束后重置瞬时故障预算，长任务不会耗尽全程共用的三次机会。
                llm_retry_deadline, llm_retry_count = 0.0, 0
            if last_usage_payload:
                await durable_io(context_pipeline.update_api_usage, session, last_usage_payload, runtime=llm_runtime)
            if active_reasoning_block_id:
                yield make_event(session, "reasoning_completed", part_id=active_reasoning_block_id)
                active_reasoning_block_id = ""
            if assistant_content:
                yield make_event(session, "content_completed", round=turn_count,
                    part_id=active_content_block_id,
                    status="completed" if last_stop_reason in {"stop", "tool_calls"} else "incomplete", stop_reason=last_stop_reason)
            for index, tool_call in tool_calls.items():
                yield make_event(
                    session,
                    "tool_call_completed",
                    round=turn_count,
                    index=index,
                    id=tool_call["id"],
                    tool_name=tool_call["name"],
                    arguments=tool_call["arguments"],
                )

            assistant_message: dict[str, object] = {"role": "assistant"}
            if assistant_content:
                assistant_message["content"] = assistant_content

            private_results.clear()
            if tool_calls:
                pending_compaction = None
                tool_exec_ms = 0.0
                tool_fingerprint = self._fingerprint_tool_calls(tool_calls, visible_catalog.schemas)
                if tool_fingerprint == last_tool_fingerprint:
                    stall_rounds += 1
                else:
                    stall_rounds = 0
                last_tool_fingerprint = tool_fingerprint

                if settings.agent_max_stall_rounds > 0 and stall_rounds >= settings.agent_max_stall_rounds:
                    session.messages.append({
                        "role": "system",
                        "content": f"[系统提示] 检测到连续 {stall_rounds + 1} 轮重复调用相同工具,请换一种方法或向用户确认下一步。",
                    })
                    stall_rounds = 0
                    last_tool_fingerprint = None
                    await durable_io(context_pipeline.reset_reactive_retry, session)
                    continue

                assistant_message["tool_calls"] = [
                    {
                        "id": tool_call["id"],
                        "type": "function",
                        "function": {
                            "name": tool_call["name"],
                            "arguments": tool_call["arguments"],
                        },
                    }
                    for _, tool_call in sorted(tool_calls.items())
                ]
                await self._persist_assistant_round(
                    session,
                    turn_index=request_turn_index,
                    content=str(assistant_message.get("content")) if assistant_message.get("content") else None,
                    blocks=persisted_assistant_blocks,
                    tool_calls=assistant_message["tool_calls"],
                    visible_in_transcript=False,
                    run_id=run_id,
                    reasoning_content=assistant_reasoning,
                    provider_payload=provider_payload,
                    attempt_id=attempt_id,
                )

                prepared = []
                for _, tool_call in sorted(tool_calls.items()):
                    tool_name = tool_call["name"]
                    validation_error = tool_call.get("protocol_error")
                    try:
                        tool_input = json.loads(tool_call["arguments"])
                        if not isinstance(tool_input, dict):
                            raise ValueError("$: 工具参数必须为完整 JSON 对象；直接传对象，不要传带引号的 JSON 字符串")
                    except (json.JSONDecodeError, ValueError) as exc:
                        validation_error = str(exc)
                        tool_input = {}
                    try:
                        tool_name, tool_input, display_note = tool_surface.dispatch(
                            tool_name, tool_input, direct, deferred,
                        )
                    except ValueError as exc:
                        validation_error, display_note = str(exc), ""
                    tool_display = tool_display_service.resolve(tool_name, tool_input, note=display_note)
                    tool_block_id = tool_call["id"]
                    descriptor = visible_catalog.host_descriptors_by_name.get(tool_name, {})
                    safe = (not validation_error and descriptor.get("kind") != "mcp"
                            and "execution:parallel-read" in descriptor.get("tags", []))
                    prepared.append((tool_block_id, tool_name, tool_input, tool_display, safe, validation_error, tool_call))

                completed = {}
                for index, (tool_block_id, tool_name, tool_input, tool_display, safe, validation_error, tool_call) in enumerate(prepared):
                    if safe and tool_block_id not in completed:
                        batch = []
                        for item in prepared[index:index + 6]:
                            if not item[4]:
                                break
                            batch.append(item[:4])
                        if len(batch) > 1:
                            visible_started_event = maybe_emit_visible_started()
                            if visible_started_event is not None:
                                yield visible_started_event
                            batch_start = time.perf_counter()
                            stream = self._parallel_reads(session, run_id, batch, visible_catalog, completed)
                            try:
                                async for event in stream:
                                    yield event
                            finally:
                                await stream.aclose()
                            tool_exec_ms += (time.perf_counter() - batch_start) * 1000
                            try:
                                await durable_io(history_store.update_attempt_telemetry, session.session_id, attempt_id,
                                                 {"tool_exec_ms": round(tool_exec_ms, 2)})
                            except Exception:
                                logger.exception("Failed to persist batch timing for attempt %s", attempt_id)
                    elapsed = None
                    if tool_block_id in completed:
                        result, elapsed = completed.pop(tool_block_id)
                        tool_result_text = tool_result_renderer.render(result)
                    else:
                        session.mark_tool_running(run_id, tool_call_id=tool_block_id, tool_name=tool_name)
                        yield make_event(
                            session,
                            "tool_started",
                            id=tool_call["id"],
                            tool_name=tool_name,
                            tool_display=tool_display,
                            input=tool_input,
                            timeout_seconds=tool_input.get("timeout_seconds"),
                        )
                        visible_started_event = maybe_emit_visible_started()
                        if visible_started_event is not None:
                            yield visible_started_event
                        tool_started_at = time.perf_counter()
                        tool_output_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
                        execution_task = self._start_tool_execution(
                            session,
                            tool_name=tool_name,
                            tool_input=tool_input,
                            run_id=run_id,
                            tool_call_id=tool_call["id"],
                            output_event_queue=tool_output_queue,
                            catalog_snapshot=visible_catalog,
                            validation_error=validation_error,
                        )
                        session.set_tool_task(run_id, execution_task)
                        tool_end: list[float] = []

                        def track_tool_end(_task, ended=tool_end):
                            ended.append(time.perf_counter())

                        execution_task.add_done_callback(track_tool_end)
                        try:
                            while True:
                                if self._run_is_aborted(session, run_id):
                                    result = ToolExecutionResult.aborted()
                                    await self._cleanup_tool_execution(execution_task)
                                    yield make_event(
                                        session,
                                        "tool_finished",
                                        id=tool_call["id"],
                                        tool_name=tool_name,
                                        output=tool_result_renderer.render(result),
                                        result=result.public_payload(),
                                    )
                                    self._ensure_elapsed_block(
                                        persisted_assistant_blocks,
                                        int((time.perf_counter() - started_at) * 1000),
                                        response_started_at_iso or started_at_iso,
                                    )
                                    await self._persist_assistant_round(
                                        session,
                                        turn_index=request_turn_index,
                                        content=session.get_partial_content(run_id) or None,
                                        blocks=persisted_assistant_blocks,
                                        run_id=run_id,
                                    )
                                    async for event in self._emit_aborted(
                                        session,
                                        run_id=run_id,
                                        started_at=started_at,
                                        interrupt_point="tool_running",
                                    ):
                                        yield event
                                    session.clear_tool_running(run_id)
                                    session.finish_run(run_id)
                                    return
                                try:
                                    wait_task: asyncio.Task[None] | None = None
                                    abort_wait_task: asyncio.Task[None] | None = None
                                    output_wait_task: asyncio.Task[dict[str, Any]] | None = None
                                    try:
                                        wait_task = asyncio.create_task(asyncio.sleep(self._TOOL_PROGRESS_INTERVAL_SECONDS))
                                        abort_wait_task = asyncio.create_task(session.get_run(run_id).abort_event.wait()) if session.get_run(run_id) else None
                                        output_wait_task = asyncio.create_task(tool_output_queue.get())
                                        wait_set = {execution_task, wait_task, output_wait_task}
                                        if abort_wait_task is not None:
                                            wait_set.add(abort_wait_task)
                                        done, _pending = await asyncio.wait(
                                            wait_set,
                                            timeout=self._remaining_runtime(session, run_id),
                                            return_when=asyncio.FIRST_COMPLETED,
                                        )
                                        if not done:
                                            raise _RunTimedOut()
                                        if execution_task in done:
                                            result = execution_task.result()
                                            while not tool_output_queue.empty():
                                                output_event = tool_output_queue.get_nowait()
                                                yield make_event(
                                                    session,
                                                    "tool_output_delta",
                                                    id=output_event["id"],
                                                    tool_name=output_event["tool_name"],
                                                    stream=output_event["stream"],
                                                    text=output_event["text"],
                                                    seq=output_event["seq"],
                                                    timestamp=output_event["timestamp"],
                                                )
                                            break
                                        if output_wait_task in done:
                                            output_event = output_wait_task.result()
                                            yield make_event(
                                                session,
                                                "tool_output_delta",
                                                id=output_event["id"],
                                                tool_name=output_event["tool_name"],
                                                stream=output_event["stream"],
                                                text=output_event["text"],
                                                seq=output_event["seq"],
                                                timestamp=output_event["timestamp"],
                                            )
                                            continue
                                        if abort_wait_task is not None and abort_wait_task in done:
                                            continue
                                        yield make_event(
                                            session,
                                            "tool_progress",
                                            id=tool_call["id"],
                                            tool_name=tool_name,
                                            tool_display=tool_display,
                                            elapsed_ms=int((time.perf_counter() - tool_started_at) * 1000),
                                        )
                                    finally:
                                        await self._cancel_wait_tasks(wait_task, abort_wait_task, output_wait_task)
                                except asyncio.CancelledError:
                                    result = ToolExecutionResult.aborted()
                                    raise
                        except (_RunAborted, _RunTimedOut):
                            raise
                        except Exception as exc:  # noqa: BLE001
                            result = ToolExecutionResult.failure(
                                "tool.execution",
                                "工具执行失败",
                                code="TOOL_EXECUTION_FAILED",
                                message=str(exc),
                                retryable=False,
                                next_action="阅读错误信息，修正请求或先检查当前状态后再重试。",
                            )
                        finally:
                            if not execution_task.done():
                                await self._cleanup_tool_execution(execution_task)
                            session.clear_tool_running(run_id)
                            session.set_tool_task(run_id, None)
                            elapsed = round(((tool_end[0] if tool_end else time.perf_counter()) - tool_started_at) * 1000, 2)
                            tool_exec_ms += elapsed
                            runtime_metrics.observe_ms("shell_execution" if tool_name == "sandbox_shell" else "tool_execution", elapsed)
                            try:
                                await durable_io(history_store.update_attempt_telemetry, session.session_id, attempt_id,
                                                 {"tool_exec_ms": round(tool_exec_ms, 2)})
                            except Exception:
                                logger.exception("Failed to persist tool timing for attempt %s", attempt_id)
                        tool_result_text = tool_result_renderer.render(result)
                        for runtime_event in result.runtime_events:
                            event_type = runtime_event.get("type")
                            event_payload = runtime_event.get("payload") or {}
                            if event_type:
                                yield make_event(session, str(event_type), **event_payload)
                        yield make_event(
                            session,
                            "tool_finished",
                            id=tool_call["id"],
                            tool_name=tool_name,
                            tool_display=tool_display,
                            output=tool_result_text,
                            result=result.public_payload(),
                            tool_exec_ms=elapsed,
                        )
                    if tool_name == "context_compact" and result.status == "success" and result.data.get("compacted"):
                        yield self._emit_context_event(session, ContextEventType.Compacted, result.data)
                    transient = tool_name in PRIVATE_READ_TOOLS and result.status == "success"
                    saved_output = "历史查询结果仅本轮可用，需要时请重新检索。" if transient else tool_result_text
                    if result.artifact is not None:
                        yield make_event(session, "artifact_created", artifact=result.artifact)
                    if tool_name in {"sandbox_shell", "create_text_artifact"}:
                        yield make_event(
                            session,
                            "files_snapshot",
                            items=[item.model_dump(mode="json") for item in file_service.list_sidebar_files(session)],
                        )
                    tool_message = context_message_adapter.make_tool_message(
                        tool_call_id=tool_call["id"],
                        content=saved_output,
                        tool_name=tool_name,
                        turn_index=request_turn_index,
                    )
                    if transient:
                        private_results[tool_message["message_id"]] = (memory_binding, tool_result_text)
                    tool_message["run_id"] = run_id
                    tool_message["tool_status"] = result.status
                    tool_message["tool_elapsed_ms"] = elapsed if elapsed is not None else int((time.perf_counter() - tool_started_at) * 1000)
                    session.messages.append(tool_message)
                    await session_service.persist_async(session)
                    injected_messages = result.injected_messages
                    if injected_messages:
                        injection_id = f"notice_{uuid.uuid4().hex}" if tool_name == "invoke_skill" else None
                        for injected_message in injected_messages:
                            session.messages.append(
                                context_message_adapter.ensure_runtime_metadata(
                                    {**injected_message, "injection_id": injection_id, "kind": "skill_context",
                                     "visible_in_transcript": False} if injection_id else injected_message,
                                    turn_index=request_turn_index,
                                )
                            )
                        await session_service.persist_async(session)
                        if tool_name == "invoke_skill":
                            yield make_event(session, "skill_injected", part_id=injection_id,
                                name=str(tool_input.get("name") or tool_input.get("skill_name") or ""))

                    control = result.control or {}
                    if control.get("type") == "compact_context":
                        pending_compaction = control
                    if control.get("type") == "await_user_input" and control.get("blocking", True):
                        self._ensure_elapsed_block(
                            persisted_assistant_blocks,
                            int((time.perf_counter() - started_at) * 1000),
                            response_started_at_iso or started_at_iso,
                        )
                        await self._persist_assistant_round(
                            session,
                            turn_index=request_turn_index,
                            content=session.get_partial_content(run_id) or None,
                            blocks=persisted_assistant_blocks,
                            run_id=run_id,
                        )
                        yield make_event(
                            session,
                            "completed",
                            elapsed_ms=int((time.perf_counter() - started_at) * 1000),
                            subtype="awaiting_user_input",
                            request_id=control.get("request_id"),
                        )
                        session.finish_run(run_id)
                        return

                    if self._run_is_aborted(session, run_id):
                        self._ensure_elapsed_block(
                            persisted_assistant_blocks,
                            int((time.perf_counter() - started_at) * 1000),
                            response_started_at_iso or started_at_iso,
                        )
                        await self._persist_assistant_round(
                            session,
                            turn_index=request_turn_index,
                            content=session.get_partial_content(run_id) or None,
                            blocks=persisted_assistant_blocks,
                            run_id=run_id,
                        )
                        async for event in self._emit_aborted(
                            session,
                            run_id=run_id,
                            started_at=started_at,
                            interrupt_point="tool_finished",
                        ):
                            yield event
                        session.finish_run(run_id)
                        return
                    
                if pending_compaction:
                    compact_messages = [*system_messages, *session.messages, *request_tail]
                    try:
                        compacted = await self._await_operation(session, run_id, context_pipeline.compact_session_async(session=session, llm_runtime=llm_runtime,
                            messages=compact_messages, turn_index=request_turn_index, tools=tools,
                            max_output_tokens=llm_client.output_limit(llm_runtime), cause="agent",
                            aggressive=pending_compaction.get("strategy") == "aggressive"))
                    except (ContextOverflowError, RuntimeError, ValueError, httpx.HTTPError) as exc:
                        # 回执只承诺请求已收到。失败说明作为新的有序数据注入，不伪造成功。
                        logger.warning("Deferred compaction failed: run=%s type=%s", run_id, type(exc).__name__)
                        session.messages.append(context_message_adapter.make_internal_user_message(
                            "[运行状态] 本次上下文整理未提交，原始资料保留；请继续当前任务，必要时稍后重试整理。",
                            turn_index=request_turn_index, kind="compaction_result"))
                        await session_service.persist_async(session)
                    else:
                        await durable_io(history_store.update_attempt_telemetry, session.session_id, attempt_id,
                                         {"compaction_triggered": True})
                        for context_event in compacted.events:
                            yield self._emit_context_event(session, context_event.type, context_event.payload)
                await durable_io(context_pipeline.reset_reactive_retry, session)
                continue

            last_tool_fingerprint = None
            stall_rounds = 0
            await durable_io(context_pipeline.reset_reactive_retry, session)

            # 恢复逻辑: 模型产出了内容(思考或正文)但被截断或未给出可见正文时,
            # 持久化已有内容后进行有界续写；不重放已发布的输出。
            # error_empty_response 仅在模型完全未产出任何内容时触发。
            # stream_interrupted 返回明确的 incomplete 终态。
            has_output = bool(
                had_reasoning_output
                or active_reasoning_block_id
                or active_content_block_id
                or assistant_content.strip()
            )
            if not tool_calls and continuation_count < settings.agent_max_continuations and last_stop_reason in {"length", "stop"} and (
                last_stop_reason == "length"
                or (not assistant_content.strip() and has_output)
            ):
                self._ensure_elapsed_block(
                    persisted_assistant_blocks,
                    int((time.perf_counter() - started_at) * 1000),
                    response_started_at_iso or started_at_iso,
                )
                await self._persist_assistant_round(
                    session,
                    turn_index=request_turn_index,
                    content=assistant_content or None,
                    blocks=persisted_assistant_blocks,
                    run_id=run_id,
                    reasoning_content=assistant_reasoning,
                    provider_payload=provider_payload,
                    attempt_id=attempt_id,
                    status="incomplete",
                )
                await durable_io(store_service.touch_conversation,
                    session.session_id,
                    message_count=len(session.messages),
                )
                if last_stop_reason == "length":
                    recovery_msg = "[系统提示] 该回复因达到 max_tokens 上限已被截断,请基于已有内容继续完成回答。"
                elif last_stop_reason == "stream_interrupted":
                    recovery_msg = "[系统提示] 该回复因网络中断被截断,请基于已有内容继续完成回答。"
                else:
                    recovery_msg = "[系统提示] 你已完成思考但未给出可见回答,请直接给出回答或调用工具。"
                session.messages.append({"role": "system" if llm_runtime.api_format == "openai-compatible" else "user", "content": recovery_msg,
                                         "kind": "continuation_notice", "run_id": run_id})
                continuation_count += 1
                next_continuation_of = attempt_id
                await durable_io(context_pipeline.reset_reactive_retry, session)
                continue

            final_answer = assistant_content
            if final_answer.strip():
                visible_started_event = maybe_emit_visible_started()
                if visible_started_event is not None:
                    yield visible_started_event
                final_id = session.get_run(run_id).message_id if last_stop_reason == "stop" else None
                if final_id:
                    self._update_assistant_block(persisted_assistant_blocks, active_content_block_id, finalAnswerId=final_id)
                final_elapsed_ms = current_response_elapsed_ms()
                self._ensure_elapsed_block(
                    persisted_assistant_blocks,
                    final_elapsed_ms,
                    response_started_at_iso or started_at_iso,
                )
                await self._persist_assistant_round(
                    session,
                    turn_index=request_turn_index,
                    content=final_answer,
                    blocks=persisted_assistant_blocks,
                    run_id=run_id,
                    reasoning_content=assistant_reasoning,
                    provider_payload=provider_payload,
                    attempt_id=attempt_id,
                    status="completed" if last_stop_reason == "stop" else "incomplete",
                )
                await durable_io(store_service.touch_conversation,
                    session.session_id,
                    message_count=len(session.messages),
                )
                if last_stop_reason == "stop" and await durable_io(cross_chat_service.has_steering, session, run_id):
                    # 保留已完成的输出。用户的追加输入在下一轮模型请求前按顺序落盘。
                    continue
                yield make_event(
                    session,
                    "result",
                    subtype="success" if last_stop_reason == "stop" else "incomplete",
                    is_error=False,
                    turn_count=turn_count,
                    stop_reason=last_stop_reason,
                    result=final_answer,
                )
                yield make_event(
                    session,
                    "completed",
                    final_answer_id=final_id, final_part_id=active_content_block_id,
                    elapsed_ms=final_elapsed_ms,
                    subtype="success" if last_stop_reason == "stop" else "incomplete",
                    stop_reason=last_stop_reason,
                )
                session.finish_run(run_id)
                return

            yield make_event(
                session,
                "result",
                subtype="error_empty_response",
                is_error=True,
                turn_count=turn_count,
                stop_reason=last_stop_reason,
            )
            yield make_event(
                session,
                "completed",
                elapsed_ms=int((time.perf_counter() - started_at) * 1000),
                subtype="error_empty_response",
                stop_reason=last_stop_reason,
            )
            session.finish_run(run_id)
            return

    def _replace_last_user_message(self, session: AgentSession, *, content: str, turn_index: int) -> bool:
        for index in range(len(session.messages) - 1, -1, -1):
            message = session.messages[index]
            if str(message.get("role") or "") != "user":
                continue
            if not transcript_service._is_visible(message):
                continue
            old_message_id = str(message.get("message_id") or "")
            replacement = context_message_adapter.make_user_message(
                content,
                turn_index=turn_index,
            )
            if message.get("attached_files"):
                replacement["attached_files"] = message["attached_files"]
            if old_message_id:
                replacement["message_id"] = old_message_id
            session.messages[index] = replacement
            return True
        return False

    def _fingerprint_tool_calls(self, tool_calls: dict[int, dict[str, str]], schemas=()) -> str:
        def execution_arguments(item):
            try:
                arguments = json.loads(item["arguments"])
                if isinstance(arguments, dict):
                    arguments, _note = tool_display_service.split_arguments(item["name"], arguments, schemas)
                    return arguments
            except (ValueError, TypeError):
                pass
            return item["arguments"]

        payload = [
            {
                "name": item["name"],
                "arguments": execution_arguments(item),
            }
            for _, item in sorted(tool_calls.items())
        ]
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha1(serialized.encode("utf-8")).hexdigest()

    def _resolve_conversation_seed(self, session: AgentSession) -> dict[str, Any] | None:
        """从已有 conversation 继承身份与平台字段，避免兜底创建时丢失归属。"""
        source = store_service.get_conversation(session.conversation_id) if session.conversation_id else None
        if source is None:
            # 内部创建但尚未落 conversation 的会话也必须保留已明确的身份。
            # 不从 host_name、host_context 或请求正文猜测平台/用户。
            return {"platform_id": session.platform_id, "owner_user_id": session.owner_user_id,
                    "external_user_id": session.external_user_id, "host_name": session.host_name}
        return {
            "platform_id": source.get("platform_id"),
            "owner_user_id": source.get("owner_user_id"),
            "external_user_id": source.get("external_user_id"),
            "external_org_id": source.get("external_org_id"),
            "host_name": source.get("host_name"),
            "external_user_name": json.loads(source.get("metadata_json") or "{}").get("external_user_name"),
        }


agent_engine = AgentEngine()
