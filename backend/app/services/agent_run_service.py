from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import perf_counter
from typing import Any, Awaitable, Callable
from weakref import WeakValueDictionary

from app.runtime.engine import agent_engine
from app.runtime.event_protocol import make_event
from app.core.config import settings
from app.core.model_errors import public_run_error, public_run_error_code
from app.schemas.agent import AgentEvent
from app.services.event_queue import EventQueue, disconnect
from app.services.event_writer import EventWriter
from app.services.runtime_metrics import metrics
from app.services.session_service import session_service
from app.services.runtime_state import runtime_state_service
from app.services.session_types import AgentSession
from app.services.store import store_service
from app.services.transcript_service import transcript_service
from app.services.lifecycle_service import lifecycle_service
from app.services.durable_io import durable_io, finish_on_cancel


logger = logging.getLogger(__name__)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class LiveRunState:
    run_id: str
    session_id: str
    task: asyncio.Task[None]
    subscribers: set[asyncio.Queue[AgentEvent | None]] = field(default_factory=set)
    history: deque[AgentEvent] = field(default_factory=lambda: deque(maxlen=COMPAT_EVENT_HISTORY_LIMIT))
    completed: bool = False


HOST_EVENT_QUEUE_LIMIT = 4096
COMPAT_EVENT_HISTORY_LIMIT = 256
RUN_EVENT_PRUNE_BATCHES_PER_SWEEP = 32


class AgentRunBusy(RuntimeError):
    """Another run owns this session."""


class AgentRunCapacity(AgentRunBusy):
    """The process has reached its configured admission limit."""


class ElicitationResumeConflict(AgentRunBusy):
    """The elicitation cannot be resumed because another run owns the session."""


class AgentRunService:
    """Manage decoupled background agent runs and SSE subscribers."""

    _ABORT_GRACE_SECONDS = 5.0

    def __init__(self) -> None:
        self._runs: dict[str, LiveRunState] = {}
        self._session_runs: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._session_locks = WeakValueDictionary()
        self._chat_admissions: dict[str, asyncio.Event] = {}
        self._publish_locks = WeakValueDictionary()
        self._resume_admissions: dict[str, asyncio.Event] = {}
        self._pending_run_failures: dict[str, tuple[str, str]] = {}
        self._view_lock = threading.Lock()
        self._waiting_input_sweeper_task: asyncio.Task[None] | None = None
        self._pruner: asyncio.Task | None = None
        self._writer = EventWriter()

    async def start_background_tasks(self) -> None:
        """启动等待输入超时巡检，进程重启后也能回收历史悬挂 run。"""
        if self._waiting_input_sweeper_task is not None and not self._waiting_input_sweeper_task.done():
            return
        self._pruner = asyncio.create_task(self._prune_events(), name="agent-event-pruner")
        self._waiting_input_sweeper_task = asyncio.create_task(
            self._sweep_waiting_inputs(),
            name="agent-waiting-input-sweeper",
        )

    async def stop_background_tasks(self) -> None:
        if self._pruner is not None:
            self._pruner.cancel()
            await asyncio.gather(self._pruner, return_exceptions=True)
            self._pruner = None
        task = self._waiting_input_sweeper_task
        self._waiting_input_sweeper_task = None
        if task is None or task.done():
            if task is not None:
                try:
                    task.result()
                except Exception:
                    logger.exception("Waiting agent run sweeper exited unexpectedly")
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return

    def expire_waiting_inputs_once(self, *, timeout_seconds: int | None = None) -> int:
        """一次性回收超时的 waiting_input run，返回成功回收数量。"""
        timeout = settings.agent_waiting_input_timeout_seconds if timeout_seconds is None else timeout_seconds
        expired = 0
        for run in store_service.find_expired_waiting_agent_runs(timeout):
            run_id = str(run["run_id"])
            try:
                expired += int(self._expire_waiting_run(run_id, str(run["session_id"]), timeout))
            except Exception:
                logger.exception("Failed to expire waiting agent run %s", run_id)
        return expired

    def _expire_waiting_run(self, run_id: str, session_id: str, timeout: int) -> bool:
        if store_service.timeout_waiting_agent_run(run_id, timeout_seconds=timeout) is None:
            return False
        session = session_service.get_or_create(session_id)
        runtime_state_service.settle_timed_out_run(session)
        session.finish_run(run_id)
        session.active_run_view = None
        session_service.persist(session)
        store_service.schedule_agent_run_event_expiry(run_id)
        logger.info("Expired waiting agent run %s after %s seconds", run_id, timeout)
        return True

    async def _sweep_waiting_inputs(self) -> None:
        while True:
            try:
                if not lifecycle_service.draining:
                    await durable_io(self.expire_waiting_inputs_once)
            except Exception:
                logger.exception("Failed to sweep waiting agent runs")
            if not lifecycle_service.draining:
                for run_id in tuple(self._pending_run_failures):
                    await self._retry_run_failure(run_id)
            await asyncio.sleep(settings.agent_waiting_input_sweep_interval_seconds)

    async def _prune_events(self) -> None:
        while True:
            interval = settings.agent_event_prune_interval_seconds
            session_service._sessions.trim()
            if settings.agent_run_event_retention_seconds and not lifecycle_service.draining:
                try:
                    for _ in range(RUN_EVENT_PRUNE_BATCHES_PER_SWEEP):
                        if lifecycle_service.draining:
                            break
                        deleted = await durable_io(store_service.prune_expired_agent_run_events)
                        if not deleted:
                            break
                        metrics.count("events_pruned", deleted)
                        await asyncio.sleep(0)
                    else:
                        # 积压时继续分批追赶，主动让出写入机会。
                        interval = 0.05
                except Exception:
                    metrics.count("prune_errors")
                    logger.exception("Failed to prune expired agent run events")
            await asyncio.sleep(interval)

    async def metrics_snapshot(self) -> dict:
        cluster = {}
        subscribers = sum(len(state.subscribers) for state in self._runs.values())
        if settings.clustered:
            from app.cluster.dispatch import stats
            from app.cluster.streams import streams
            cluster = await durable_io(stats)
            subscribers += streams.subscribers
        return {"cluster": cluster, "active": len(self._runs), "admitting": len(self._chat_admissions) + len(self._resume_admissions),
                "subscribers": subscribers,
                "oldest_expired_replay": await durable_io(store_service.oldest_expired_replay)}

    async def _record_run_failure(self, run_id: str, *, message: str, interrupt_point: str) -> None:
        if settings.clustered:
            # 不能从本地重试列表丢失原租约身份。未提交的失败由调度器按过期时间回收。
            await durable_io(store_service.fail_agent_run, run_id, message=message, interrupt_point=interrupt_point)
            return
        # 仅记录本进程已知停止执行的 run；其他进程的运行不能由内存是否存在判定。
        self._pending_run_failures[run_id] = (message, interrupt_point)
        await self._retry_run_failure(run_id)

    async def _retry_run_failure(self, run_id: str) -> None:
        failure = self._pending_run_failures.get(run_id)
        if failure is None:
            return
        message, interrupt_point = failure
        try:
            await durable_io(store_service.fail_agent_run, run_id, message=message, interrupt_point=interrupt_point)
        except Exception:
            logger.exception("Failed to close agent run %s in database, scheduled for retry", run_id)
        else:
            self._pending_run_failures.pop(run_id, None)

    def _check_run_capacity(self) -> None:
        if len(self._runs) + len(self._chat_admissions) + len(self._resume_admissions) >= settings.max_concurrent_agent_runs:
            metrics.count("admission_rejected")
            raise AgentRunCapacity("当前 Agent 已达到运行并发上限，请稍后重试。")

    @asynccontextmanager
    async def _admit_chat(self, session_id: str, *, replayable: bool):
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        if lock.locked() and not replayable:
            raise AgentRunBusy("当前会话已有执行中的任务，请等待当前任务结束后再继续。")
        async with lock:
            if session_id in self._session_runs:
                raise AgentRunBusy("当前会话已有执行中的任务，请等待当前任务结束后再继续。")
            self._check_run_capacity()
            ready = asyncio.Event()
            self._chat_admissions[session_id] = ready
            try:
                yield
            finally:
                self._chat_admissions.pop(session_id, None)
                ready.set()

    @lifecycle_service.admitted("run_admission")
    async def start_chat_run(
        self,
        session: AgentSession,
        message: str,
        *,
        attached_files: list[str] | None = None,
        replace_last_user_message: bool = False,
        client_message_id: str | None = None,
        reasoning_effort: str | None = None,
        parent_run_id: str | None = None,
        agent_kind: str = "main",
        idempotency_key: str | None = None,
        requested_network: bool | None = None,
        register_child: Callable[[str], None] | None = None,
        visible_user_message: bool = True,
        user_message_kind: str = "user",
        emit_started: bool = False,
        before_admission: Callable[[], None] | None = None,
        on_admitted: Callable[[str, int], None] | None = None,
        on_admitted_async: Callable[[str, int], Awaitable[None]] | None = None,
    ) -> str:
        admitted_at = perf_counter()
        async with self._admit_chat(session.session_id, replayable=on_admitted is not None):
            # 内存状态只覆盖当前进程；数据库状态是跨进程、跨重启的最终并发护栏。
            # 集群在事务中用唯一约束抢占会话，避免先读再写破坏幂等重放。
            active = None if settings.clustered else await asyncio.to_thread(
                store_service.get_active_agent_run_for_session, session.session_id)
            if active is not None and active["run_id"] in self._pending_run_failures:
                await self._retry_run_failure(active["run_id"])
                active = await asyncio.to_thread(store_service.get_active_agent_run_for_session, session.session_id)
            if active is not None:
                raise AgentRunBusy("当前会话已有执行中的任务，请等待当前任务结束后再继续。")
            if before_admission is not None and not settings.clustered:
                await durable_io(before_admission)

            run_id = f"run_{uuid.uuid4().hex}"
            session.active_run_view = self.new_view(run_id, session.session_id, _utcnow_iso())
            reserved = None
            try:
                if settings.clustered:
                    from app.cluster import dispatch
                    inputs = dict(message=message, replace_last_user_message=replace_last_user_message,
                                  client_message_id=client_message_id, reasoning_effort=reasoning_effort,
                                  visible_user_message=visible_user_message, user_message_kind=user_message_kind,
                                  emit_started=emit_started)
                    if attached_files:
                        inputs["attached_files"] = attached_files
                    # 无回调且会话内容未变化时直接引用已提交快照。数据库在入队事务内再次核验版本。
                    revision = None
                    if (not any((before_admission, on_admitted, on_admitted_async, register_child))
                            and requested_network in (None, session.allow_network)):
                        revision = session_service.committed_revision(session)
                    reserved = await dispatch.admit(run_id, session, inputs, parent_run_id=parent_run_id,
                                                    kind=agent_kind, key=idempotency_key,
                                                    requested_network=requested_network, revision=revision)
                    if reserved != run_id or revision is not None:
                        metrics.elapsed("admission", admitted_at)
                        metrics.count("admission_replay" if reserved != run_id else "admission_snapshot_reused")
                        session.active_run_view = None
                        return reserved
                    if requested_network is not None:
                        session.allow_network = requested_network
                    if before_admission is not None:
                        await durable_io(before_admission)
                else:
                    await durable_io(
                        store_service.create_agent_run,
                        run_id=run_id, session_id=session.session_id, conversation_id=session.conversation_id,
                        parent_run_id=parent_run_id, agent_kind=agent_kind, trace_id=run_id, status="running",
                        request={"message": message, "client_message_id": client_message_id,
                                 "reasoning_effort": reasoning_effort, "idempotency_key": idempotency_key},
                        idempotency_key=idempotency_key,
                    )
                if session.conversation_id:
                    await durable_io(store_service.set_conversation_last_run, session.conversation_id, run_id)
                if on_admitted is not None:
                    on_admitted(run_id, 0)
                if on_admitted_async is not None:
                    await on_admitted_async(run_id, 0)
                if settings.clustered:
                    await session_service.persist_async(session, enqueue=run_id, register_child=register_child)
                else:
                    await session_service.persist_async(session)
            except (Exception, asyncio.CancelledError) as exc:
                session.active_run_view = None
                if settings.clustered and not reserved and isinstance(exc, (AgentRunBusy, AgentRunCapacity)):
                    raise
                await finish_on_cancel(self._record_run_failure(run_id, message="启动前会话持久化失败",
                                                                interrupt_point="run_start_persist_failed"))
                raise

            session.active_run_view["admission_ms"] = round((perf_counter() - admitted_at) * 1000)
            metrics.elapsed("admission", admitted_at)
            if settings.clustered:
                session.active_run_view = None
                return run_id
            task = lifecycle_service.create_task(
                self._drive_run(
                    run_id,
                    session,
                    message,
                    replace_last_user_message=replace_last_user_message,
                    client_message_id=client_message_id,
                    reasoning_effort=reasoning_effort,
                    visible_user_message=visible_user_message,
                    user_message_kind=user_message_kind,
                    **({"attached_files": attached_files} if attached_files else {}),
                    emit_started=emit_started,
                ),
                label="agent_runs",
            )
            state = LiveRunState(run_id=run_id, session_id=session.session_id, task=task)
            self._runs[run_id] = state
            self._session_runs[session.session_id] = run_id
            return run_id

    @lifecycle_service.admitted("run_admission")
    async def resume_elicitation_run(
        self,
        session: AgentSession,
        resume_message: str,
        *,
        request_id: str,
        client_message_id: str | None = None,
        reasoning_effort: str | None = None,
        blocking: bool | None = None,
        before_admission: Callable[[], None] | None = None,
        on_admitted: Callable[[str, int], None] | None = None,
    ) -> tuple[str, int]:
        """恢复提问后的执行，并返回 run 与恢复事件序号。

        blocking 提问复用原 run，避免产生“旧 run 挂起、新 run 无记录”的双状态。
        非阻塞提问没有挂起 run，则按普通后台 run 建立新记录。
        """
        active_run = await durable_io(store_service.get_active_agent_run_for_session, session.session_id)
        if blocking is not False and active_run is not None and active_run.get("status") == "waiting_input":
            run_id = str(active_run["run_id"])
            closing = self._runs.get(run_id)
            if closing is not None:
                await asyncio.wait({closing.task})
            admission = None
            try:
                # 恢复过程需要写快照，只串行化同一会话，避免阻塞无关会话的订阅与收尾。
                lock = self._session_locks.setdefault(session.session_id, asyncio.Lock())
                async with lock:
                    if self._session_runs.get(session.session_id) is not None:
                        raise ElicitationResumeConflict("当前会话已有执行中的任务，请等待当前任务结束后再继续。")
                    self._check_run_capacity()
                    if before_admission is not None and not settings.clustered:
                        before_admission()
                    timeout = settings.agent_waiting_input_timeout_seconds
                    if settings.clustered:
                        from app.cluster import dispatch
                        inputs = dict(message=resume_message, client_message_id=client_message_id,
                                      reasoning_effort=reasoning_effort, visible_user_message=False,
                                      user_message_kind="elicitation_resume")
                        reserved = await dispatch.admit(run_id, session, inputs, resume_timeout=timeout)
                        resumed_run = active_run if reserved else None
                    else:
                        resumed_run = store_service.resume_waiting_agent_run(run_id, timeout_seconds=timeout)
                    if resumed_run is None:
                        self._expire_waiting_run(run_id, session.session_id, timeout)
                        raise ElicitationResumeConflict("该问题已处理、停止或超时。可刷新会话查看状态，或发送新消息继续。")

                    admission = asyncio.Event()
                    self._resume_admissions[run_id] = admission
                    session.active_run_view = self.new_view(run_id, session.session_id, _utcnow_iso())
                    try:
                        if before_admission is not None and settings.clustered:
                            await durable_io(before_admission)
                        if on_admitted is not None:
                            on_admitted(run_id, int(resumed_run["event_cursor"]))
                        await session_service.persist_async(session)
                    except (Exception, asyncio.CancelledError):
                        logger.exception("Failed to persist session before resuming agent run %s", run_id)
                        session.active_run_view = None
                        store_service.fail_agent_run(
                            run_id,
                            message="恢复提问前会话持久化失败",
                            interrupt_point="resume_persist_failed",
                        )
                        raise

                try:
                    resume_event = AgentEvent(
                        type="run_status_changed",
                        session_id=session.session_id,
                        payload={
                            "status": "running",
                            "reason": "elicitation_resumed",
                            "request_id": request_id,
                            "client_message_id": client_message_id,
                        },
                    )
                    resume_seq = await self._publish(run_id, resume_event)
                except (Exception, asyncio.CancelledError):
                    logger.exception("Failed to publish resume event for agent run %s", run_id)
                    session.active_run_view = None
                    try:
                        await session_service.persist_async(session)
                    except Exception:
                        logger.exception("Failed to persist session before failing agent run %s", run_id)
                    finally:
                        store_service.fail_agent_run(
                            run_id,
                            message="恢复提问后运行失败",
                            interrupt_point="resume_event_publish_failed",
                        )
                    raise

                if settings.clustered:
                    session.active_run_view = None
                    await durable_io(dispatch.ready, run_id, session.ledger_revision)
                    return run_id, resume_seq

                async with self._lock:
                    if self._session_runs.get(session.session_id) is not None:
                        store_service.fail_agent_run(
                            run_id,
                            message="恢复提问时发生会话运行冲突",
                            interrupt_point="resume_session_conflict",
                        )
                        raise ElicitationResumeConflict("当前会话已有执行中的任务，请等待当前任务结束后再继续。")
                    task = lifecycle_service.create_task(
                        self._drive_run(
                            run_id,
                            session,
                            resume_message,
                            client_message_id=client_message_id,
                            reasoning_effort=reasoning_effort,
                            visible_user_message=False,
                            user_message_kind="elicitation_resume",
                        ),
                        label="agent_runs",
                    )
                    state = LiveRunState(run_id=run_id, session_id=session.session_id, task=task)
                    state.history.append(resume_event)
                    self._runs[run_id] = state
                    self._session_runs[session.session_id] = run_id
                return run_id, resume_seq
            finally:
                if admission is not None:
                    self._resume_admissions.pop(run_id, None)
                    admission.set()

        if blocking:
            if active_run is not None:
                raise ElicitationResumeConflict("当前任务正在切换状态，请等待会话进入提问后重试。")
            raise ElicitationResumeConflict("该问题已停止或超时。可发送新消息继续。")
        run_id = await self.start_chat_run(
            session,
            resume_message,
            client_message_id=client_message_id,
            reasoning_effort=reasoning_effort,
            visible_user_message=False,
            user_message_kind="elicitation_resume",
            emit_started=True,
            before_admission=before_admission,
            on_admitted=on_admitted,
        )
        return run_id, 0

    async def subscribe(self, run_id: str, *, replay_history: bool = True) -> asyncio.Queue[AgentEvent | None]:
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue(maxsize=COMPAT_EVENT_HISTORY_LIMIT + 1)
        async with self._lock:
            state = self._runs.get(run_id)
            if state is not None:
                state.subscribers.add(queue)
                if replay_history:
                    for item in state.history:
                        queue.put_nowait(item)
                return queue

        run = await asyncio.to_thread(store_service.get_agent_run, run_id)
        if run is None:
            raise RuntimeError("目标运行不存在。")
        if replay_history:
            for row in await asyncio.to_thread(store_service.list_agent_run_events, run_id,
                                               limit=COMPAT_EVENT_HISTORY_LIMIT, require_replay=True):
                await queue.put(
                    self._event_from_row(run_id, str(run["session_id"]), row)
                )
        await queue.put(None)
        return queue

    async def subscribe_from(
        self,
        run_id: str,
        after_seq: int,
    ) -> tuple[asyncio.Queue[AgentEvent | None], bool]:
        """注册一个不会阻塞在历史重放里的订阅者。

        历史事件由调用方从数据库重放，与队列中的实时事件按 seq 去重。这样长历史
        不会填满有界队列，也避免在锁内等待消费者导致死锁。
        """
        if settings.clustered:
            from app.cluster.streams import streams
            return await streams.subscribe(run_id, after_seq, self._event_from_row)
        queue = EventQueue(maxsize=HOST_EVENT_QUEUE_LIMIT)
        while True:
            async with self._lock:
                state = self._runs.get(run_id)
                if state is not None:
                    state.subscribers.add(queue)
                    return queue, True
                admission = self._resume_admissions.get(run_id)
            if admission is None:
                break
            # 重复提交可能在持久化应答之后、worker 注册之前收到同一个 run ID。
            await admission.wait()

        run = store_service.get_agent_run(run_id)
        if run is None:
            raise RuntimeError("目标运行不存在。")
        return queue, False

    def list_events_after(self, run_id: str, after_seq: int, limit: int = 100_000) -> list[AgentEvent]:
        run = store_service.get_agent_run(run_id)
        if run is None:
            raise RuntimeError("目标运行不存在。")
        return [
            self._event_from_row(run_id, str(run["session_id"]), row)
            for row in store_service.list_agent_run_events(run_id, after_seq=after_seq, limit=limit, require_replay=True)
        ]

    async def replay_pages(self, run_id: str, cursor: int):
        while True:
            events = await durable_io(self.list_events_after, run_id, cursor, 256)
            run = await durable_io(store_service.get_agent_run, run_id) or {}
            if events:
                last = int(events[-1].seq or 0)
                if last <= cursor:
                    raise RuntimeError("Event cursor did not advance")
                cursor = last
            run["event_cursor"] = max(int(run.get("event_cursor") or 0), cursor)
            yield events, run
            if len(events) < 256 or cursor >= run["event_cursor"]:
                return

    async def replay_events(self, run_id: str, session_id: str, after_seq: int):
        batch_size = 256
        while True:
            rows = await asyncio.to_thread(store_service.list_agent_run_events, run_id, after_seq=after_seq,
                                           limit=batch_size, require_replay=True)
            for row in rows:
                yield self._event_from_row(run_id, session_id, row)
            if len(rows) < batch_size:
                return
            after_seq = int(rows[-1]["seq"])

    async def publish_event(self, run_id: str, event: AgentEvent) -> None:
        await self._publish(run_id, event)

    async def wait_for_run(self, run_id: str) -> dict[str, Any]:
        state = self._runs.get(run_id)
        if state is not None and state.task is not None and not state.task.done():
            await asyncio.wait({state.task})
        if settings.clustered:
            while True:
                run = await durable_io(self.get_run_view, run_id) or {}
                if run.get("status") not in {"queued", "running"}:
                    return run
                await asyncio.sleep(0.25)
        return self.get_run_view(run_id) or {}

    @staticmethod
    def is_historical_pause(event_type: str, payload: dict, seq: int, run: dict) -> bool:
        if event_type != "completed":
            return False
        subtype = payload.get("subtype")
        status = run.get("status")
        if subtype == "awaiting_user_input":
            return seq < int(run.get("event_cursor") or 0) or status in {"queued", "running"}
        # 超时现在原子关闭 run；只兼容仍标记为 active 的历史记录。
        return subtype == "timeout" and status in store_service.ACTIVE_AGENT_RUN_STATUSES

    async def abort_session(self, session: AgentSession, *, expected_run_id: str | None = None) -> dict[str, Any]:
        """复用上游取消流程，在确认收尾后返回清单和提问状态。"""
        active = store_service.get_active_agent_run_for_session(session.session_id)
        run_id = str(active["run_id"]) if active is not None else self._session_runs.get(session.session_id)
        if expected_run_id is not None and expected_run_id != run_id:
            target = store_service.get_agent_run(expected_run_id)
            return {"success": True, "run_id": expected_run_id, "status": target["status"] if target else "failed"}
        if settings.clustered and active is not None and active["status"] in {"queued", "running"}:
            run = await self.cancel_run(session, str(run_id))
            status = run.get("status")
            return {"success": True, "run_id": run_id, "status": "stopped" if status == "cancelled" else status}
        if active is not None and active["status"] == "waiting_input":
            waiting_run_id = str(active["run_id"])
            cancelled = store_service.cancel_orphan_agent_run(waiting_run_id, waiting_only=True)
            if cancelled is not None:
                board, elicitation = runtime_state_service.settle_stopped_run(session)
                await session_service.persist_async(session)
                await durable_io(store_service.schedule_agent_run_event_expiry, waiting_run_id)
                return {"success": True, "run_id": waiting_run_id, "status": "stopped", "partial_content": "",
                        "workboard": board.model_dump(mode="json"), "elicitation": elicitation.model_dump(mode="json")}
        if active is not None:
            admission = self._resume_admissions.get(str(active["run_id"])) or self._chat_admissions.get(session.session_id)
            if admission is not None:
                await admission.wait()
        state = self._runs.get(run_id) if run_id else None
        if state is not None:
            # 首次调度前不能直接取消，否则执行协程没有机会进入 finally。
            await asyncio.sleep(0)
            result = await self.cancel_run(session, run_id, grace_seconds=self._ABORT_GRACE_SECONDS)
            if not state.task.done() or result.get("status") in store_service.ACTIVE_AGENT_RUN_STATUSES:
                raise AgentRunBusy("停止尚未完成，请稍后重试；当前运行仍被保留。")
            if result.get("status") not in {"cancelled", "completed"}:
                raise RuntimeError("运行收尾失败，请检查会话状态后重试。")
        else:
            if run_id in self._pending_run_failures:
                await self._retry_run_failure(run_id)
            active = store_service.get_active_agent_run_for_session(session.session_id)
            if active is not None and active["run_id"] != run_id:
                # 等待旧 run 收尾期间可能已有新消息，停止请求不得落到新 run 上。
                target = store_service.get_agent_run(run_id) if run_id else None
                return {"success": True, "run_id": run_id, "status": target["status"] if target else "stopped"}
            if active is not None and active["status"] != "waiting_input":
                raise AgentRunBusy("当前运行不在此进程中，无法确认停止，请稍后重试。")
            runtime_state_service.settle_stopped_run(session)
            if active is not None:
                run_id = str(active["run_id"])
                await self.cancel_run(session, run_id)
            await session_service.persist_async(session)
        return {"success": True, "run_id": run_id, "status": "stopped",
                "partial_content": session.last_abort.partial_content if session.last_abort else "",
                "workboard": runtime_state_service.get_workboard(session).model_dump(mode="json"),
                "elicitation": runtime_state_service.get_elicitation(session).model_dump(mode="json")}

    async def cancel_run(
        self,
        session: AgentSession,
        run_id: str,
        *,
        grace_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """请求取消并等待 run 进入可持久化的终态。"""
        state = self._runs.get(run_id)
        run = self.get_run_view(run_id)
        if run and str(run.get("status")) not in {"queued", "running", "waiting_input"}:
            return run
        if settings.clustered and run and run["status"] in {"queued", "running"}:
            from app.cluster import dispatch
            await durable_io(dispatch.cancel, run_id)
            try:
                async with asyncio.timeout(grace_seconds):
                    return await self.wait_for_run(run_id)
            except TimeoutError:
                raise AgentRunBusy("取消请求已保存，正在等待执行节点确认") from None
        if state is None or state.task is None or state.task.done():
            if run is not None:
                cancelled_run = store_service.cancel_orphan_agent_run(run_id, waiting_only=settings.clustered)
                if cancelled_run is None:
                    return self.get_run_view(run_id)
                return self.get_run_view(str(cancelled_run["run_id"]))
            return {"run_id": run_id, "status": "failed", "error": {"message": "运行任务不存在"}}

        session.request_abort()
        tool_task = session.get_tool_task(run_id)
        if isinstance(tool_task, asyncio.Future) and not tool_task.done():
            tool_task.cancel()

        done, _ = await asyncio.wait({state.task}, timeout=grace_seconds)
        if not done:
            if not state.task.cancelling():
                state.task.cancel()
            done, _ = await asyncio.wait({state.task}, timeout=1.0)
            if not done:
                logger.warning("Agent run %s did not finish after forced cancellation", run_id)
        return self.get_run_view(run_id) or {"run_id": run_id, "status": "failed"}

    def request_cancel(self, session: AgentSession) -> str | None:
        """立即发起协作式取消，不等待工具清理完成。"""
        run_id = session.current_run_id()
        if run_id is None:
            return None
        session.request_abort()
        tool_task = session.get_tool_task(run_id)
        if isinstance(tool_task, asyncio.Future) and not tool_task.done():
            tool_task.cancel()
        return run_id

    def get_run_view(self, run_id: str) -> dict[str, Any] | None:
        run = store_service.get_agent_run(run_id)
        if run is None:
            return None
        run["request"] = json.loads(run.pop("request_json") or "{}")
        run["result"] = json.loads(run["result_json"]) if run.get("result_json") else None
        run.pop("result_json", None)
        run["error"] = json.loads(run["error_json"]) if run.get("error_json") else None
        if run["error"]:
            run["error"] = {"message": public_run_error(), "error_id": run_id}
        run.pop("error_json", None)
        return run

    async def unsubscribe(self, run_id: str, queue: asyncio.Queue[AgentEvent | None]) -> None:
        if settings.clustered:
            from app.cluster.streams import streams
            streams.unsubscribe(run_id, queue)
            return
        async with self._lock:
            state = self._runs.get(run_id)
            if state is None:
                return
            state.subscribers.discard(queue)

    def get_active_run_view(self, session: AgentSession) -> dict[str, Any] | None:
        if settings.clustered and not session.active_run_view:
            run = store_service.get_active_agent_run_for_session(session.session_id)
            if not run or run["status"] == "waiting_input":
                return None
            # API 无本地执行者。用独立投影回放读取时的高水位，后续增量仍按 seq 恢复。
            rid = run["run_id"]
            projection = AgentSession(session.session_id)
            projection.active_run_view = self.new_view(rid, session.session_id, run["started_at"] or run["created_at"])
            cursor = 0
            while cursor < run["event_cursor"]:
                page = store_service.list_agent_run_events(
                    rid, after_seq=cursor, limit=min(256, run["event_cursor"] - cursor), require_replay=True)
                if not page:
                    break
                for row in page:
                    event = self._event_from_row(rid, session.session_id, row)
                    cursor = int(event.seq)
                    if event.type == "run_status_changed" and event.payload.get("reason") == "elicitation_resumed":
                        projection.active_run_view = self.new_view(rid, session.session_id, event.timestamp)
                    elif event.type != "completed":
                        self._apply_event_to_active_view(projection, event)
            projection.active_run_view.update(last_seq=cursor, status=run["status"])
            return projection.active_run_view
        with self._view_lock:
            return copy.deepcopy(session.active_run_view)

    @staticmethod
    def new_view(run_id: str, session_id: str, started_at: str) -> dict:
        return {
            "run_id": run_id, "session_id": session_id, "status": "running",
            "started_at": started_at, "updated_at": started_at,
            "assistant": {"id": f"live-{run_id}", "role": "assistant", "blocks": [],
                          "elapsedMs": None, "streaming": True, "response_started_at": None},
        }

    def get_answerable_elicitation(self, session: AgentSession):
        state = runtime_state_service.get_elicitation(session)
        if state.pending and state.pending.blocking and store_service.get_active_agent_run_for_session(session.session_id) is None:
            # 强制退出可能发生在问题落盘之后、waiting_input 边界提交之前。
            return runtime_state_service.cancel_pending_elicitation(session, state.pending.id)
        return state

    def get_session_run_id(self, session_id: str) -> str | None:
        if settings.clustered:
            run = store_service.get_active_agent_run_for_session(session_id)
            return run["run_id"] if run else None
        return self._session_runs.get(session_id)

    async def _drive_run(
        self,
        run_id: str,
        session: AgentSession,
        message: str,
        *,
        attached_files: list[str] | None = None,
        replace_last_user_message: bool = False,
        client_message_id: str | None = None,
        reasoning_effort: str | None = None,
        visible_user_message: bool = True,
        user_message_kind: str = "user",
        emit_started: bool = False,
        resume_checkpoint: dict | None = None,
    ) -> None:
        terminal_event = None
        final_notice = None
        try:
            if emit_started:
                await self._publish(run_id, make_event(session, "run_started", run_id=run_id))
            async for event in agent_engine.stream_chat(
                session,
                message,
                run_id=run_id,
                replace_last_user_message=replace_last_user_message,
                client_message_id=client_message_id,
                reasoning_effort=reasoning_effort,
                visible_user_message=visible_user_message,
                user_message_kind=user_message_kind,
                **({"attached_files": attached_files} if attached_files else {}),
                **({"resume_checkpoint": resume_checkpoint, "persist_user_message": False}
                   if resume_checkpoint else {}),
            ):
                if event.type == "completed":
                    # 清理完成后再发布终态，避免前端立即续聊撞上旧运行。
                    terminal_event = event
                    continue
                await self._publish(run_id, event, session=session)
        except asyncio.CancelledError:
            final_notice = make_event(
                session, "aborted", partial_content=session.get_partial_content(run_id),
                interrupt_point="run_task_cancelled",
            )
            terminal_event = make_event(session, "completed", elapsed_ms=self._active_elapsed_ms(session),
                                        subtype="aborted")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Agent run %s failed after recovery", run_id)
            error_code = public_run_error_code(exc)
            final_notice = make_event(session, "error", message=public_run_error(), error_code=error_code, error_id=run_id)
            terminal_event = make_event(session, "completed", elapsed_ms=self._active_elapsed_ms(session),
                                        subtype="error", error_code=error_code)
        finally:
            # 单次写入完成后仍可能向调用方抛出取消，必须保护从保存会话到关闭运行的整个过程。
            await finish_on_cancel(self._finalize_run(run_id, session, terminal_event, final_notice))

    async def _finalize_run(
        self, run_id: str, session: AgentSession, terminal_event: AgentEvent | None, final_notice: AgentEvent | None,
    ) -> None:
        try:
            verify_snapshot = False
            if (settings.clustered and final_notice is None and terminal_event is not None
                    and terminal_event.payload.get("subtype") == "success"
                    and (revision := session_service.committed_revision(session)) is not None):
                seq = await self._publish(run_id, terminal_event, session=session, committed_revision=revision)
                if seq is not None:
                    session.finish_run(run_id)
                    metrics.count("terminal_snapshot_reused")
                    return
                # 条件提交未命中可能是数据库修订已变化，不能再只依据内存指纹跳过校验。
                verify_snapshot = True
            if final_notice is not None:
                try:
                    await self._publish(run_id, final_notice, session=session)
                except Exception:
                    logger.exception("Failed to publish final notice for agent run %s", run_id)
            if terminal_event is None:
                terminal_event = make_event(session, "completed", elapsed_ms=self._active_elapsed_ms(session), subtype="error_cleanup")
            if self._status_for_event(terminal_event) == "cancelled":
                try:
                    board, elicitation = runtime_state_service.settle_stopped_run(session)
                    await self._publish(run_id, make_event(session, "workboard_updated", snapshot=board.model_dump(mode="json")))
                    await self._publish(run_id, make_event(session, "ask_cancelled", snapshot=elicitation.model_dump(mode="json")))
                except Exception:
                    logger.exception("Failed to settle runtime state for agent run %s", run_id)
                    terminal_event = make_event(session, "completed", elapsed_ms=self._active_elapsed_ms(session), subtype="error_cleanup")
            # 保留上游的异常隔离，记录/持久化失败不能阻止运行锁的释放。
            finalize_replay = False
            try:
                from app.services.context.history_store import history_store
                if settings.clustered:
                    await durable_io(self._restore_final_history, session, run_id, terminal_event)
                else:
                    await durable_io(history_store.recover_attempts, session, include_run_id=run_id)
                    if self._status_for_event(terminal_event) in {"failed", "cancelled", "timed_out"}:
                        self._persist_aborted_projection(session, run_id, terminal_event)
                    await durable_io(self._finalize_transcript, session)
                finalize_replay = True
            except Exception:
                logger.exception("Failed to finalize transcript for agent run %s", run_id)
            session.finish_run(run_id)
            try:
                # 模型轮次已提交且恢复未改变账本时，无须为了访问时间再写一次全量快照。
                if verify_snapshot or not (settings.clustered and finalize_replay
                                           and session_service.committed_revision(session)):
                    await session_service.persist_async(session)
                else:
                    metrics.count("final_snapshot_reused")
            except Exception:
                logger.exception("Failed to persist session after agent run %s", run_id)
                finalize_replay = False
                terminal_event = make_event(session, "completed", elapsed_ms=0, subtype="error_cleanup")
            if self._status_for_event(terminal_event) in {"failed", "cancelled", "timed_out"}:
                from app.services.subagent_service import subagent_service

                try:
                    await asyncio.wait_for(subagent_service.cancel_for_parent_run(run_id, session.session_id), timeout=5.0)
                except Exception:
                    logger.exception("Failed to cancel subagents for parent agent run %s", run_id)
            try:
                await self._publish(run_id, terminal_event, finalize_replay=finalize_replay)
            except Exception:
                logger.exception("Failed to publish terminal event for agent run %s", run_id)
                # 已拿到 seq 的终态已经落盘，不能误伤随后恢复的提问。
                if terminal_event.seq is None:
                    await self._record_run_failure(run_id, message="任务终态发布失败，请重试",
                                                   interrupt_point="terminal_publish_failed")
        finally:
            if (session.active_run_view or {}).get("run_id") == run_id:
                session.active_run_view = None
            await self._close_run(run_id, session.session_id)

    _ENVELOPE_FIELDS = ("protocol_version", "turn_id", "step_id", "attempt_id", "message_id", "part_id", "context_epoch_id", "continuation_of")

    @classmethod
    def _event_from_row(cls, run_id: str, session_id: str, row: dict) -> AgentEvent:
        payload = dict(row.get("payload") or {})
        envelope = payload.pop("_runtime_envelope", {})
        metadata = {key: envelope[key] for key in cls._ENVELOPE_FIELDS if key in envelope} if isinstance(envelope, dict) else {}
        metadata.setdefault("protocol_version", 1)
        return AgentEvent(type=str(row["type"]), session_id=session_id, run_id=run_id,
            seq=int(row["seq"]), event_id=f"{run_id}:{row['seq']}", timestamp=str(row["created_at"]),
            payload=payload, **metadata)

    async def _publish(
        self, run_id: str, event: AgentEvent, *, session: AgentSession | None = None,
        finalize_replay: bool = False, committed_revision: int | None = None,
    ) -> int | None:
        # 已入队的发布在取消时也要完成提交与投影，避免留下游标空洞。
        lock = self._publish_locks.get(run_id)
        if lock is None:
            lock = self._publish_locks[run_id] = asyncio.Lock()
        async with lock:
            return await finish_on_cancel(self._commit_and_publish(
                run_id, event, session, finalize_replay, committed_revision))

    async def _commit_and_publish(
        self, run_id: str, event: AgentEvent, session: AgentSession | None, finalize_replay: bool,
        committed_revision: int | None = None,
    ) -> int | None:
        subscribers: list[asyncio.Queue[AgentEvent | None]] = []
        event.run_id = run_id
        status = self._status_for_event(event)
        result = event.payload.get("result") if event.type == "result" else None
        error = (
            {
                "message": event.payload.get("message"),
                "traceback": event.payload.get("traceback"),
            }
            if event.type == "error"
            else None
        )
        payload = {**copy.deepcopy(event.payload),
                   "_runtime_envelope": {key: getattr(event, key) for key in self._ENVELOPE_FIELDS}}
        if committed_revision is not None:
            from app.cluster.database import current_lease
            from app.cluster.events import complete_snapshot
            lease = current_lease.get()
            if not lease or lease.run_id != run_id or status != "completed":
                return None
            event.seq = await complete_snapshot(lease, committed_revision, payload)
        else:
            event.seq = await self._writer.append(
                run_id=run_id, event_type=event.type, payload=payload, status=status,
                result=result, error=error, finalize_replay=finalize_replay,
            )
        if event.seq is None:
            return None
        if settings.clustered:
            elapsed = max(0, (datetime.now(timezone.utc).timestamp() - event.timestamp.timestamp()) * 1000)
            metrics.observe_ms("event_durable", elapsed)
            if status is not None:
                metrics.observe_ms("terminal_durable", elapsed)
        published_seq = event.seq
        event.event_id = f"{run_id}:{published_seq}"
        current_session = session or session_service._sessions.get(event.session_id)
        if current_session is not None:
            with self._view_lock:
                view = current_session.active_run_view
                if view is not None and view.get("run_id") == run_id:
                    self._apply_event_to_active_view(current_session, event)
                    view["last_seq"] = published_seq
        async with self._lock:
            state = self._runs.get(run_id)
            if state is None:
                return published_seq
            state.history.append(event)
            subscribers = list(state.subscribers)
            if event.type == "completed":
                state.completed = True
        for queue in subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                metrics.count("slow_subscriber_disconnects")
                async with self._lock:
                    state = self._runs.get(run_id)
                    if state is not None:
                        state.subscribers.discard(queue)
                self._close_queue_after_overflow(queue)
        return published_seq

    @staticmethod
    def _status_for_event(event: AgentEvent) -> str | None:
        if event.type != "completed":
            # aborted 只是取消通知，收尾前仍须保留数据库中的运行锁。
            return None
        subtype = str(event.payload.get("subtype") or "")
        if subtype == "success":
            return "completed"
        if subtype == "awaiting_user_input":
            return "waiting_input"
        if subtype == "aborted":
            return "cancelled"
        if subtype.startswith("error"):
            return "failed"
        return "completed"

    async def _close_run(self, run_id: str, session_id: str) -> None:
        async with self._lock:
            state = self._runs.pop(run_id, None)
            if self._session_runs.get(session_id) == run_id:
                self._session_runs.pop(session_id, None)
            subscribers = list(state.subscribers) if state is not None else []
        for queue in subscribers:
            self._put_close(queue)

    @staticmethod
    def _put_close(queue: asyncio.Queue[AgentEvent | None]) -> None:
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            AgentRunService._close_queue_after_overflow(queue)

    @staticmethod
    def _close_queue_after_overflow(queue: asyncio.Queue[AgentEvent | None]) -> None:
        disconnect(queue)

    def _active_elapsed_ms(self, session: AgentSession) -> int:
        active_view = session.active_run_view or {}
        assistant = active_view.get("assistant")
        started_at = assistant.get("response_started_at") if isinstance(assistant, dict) else None
        if not started_at:
            started_at = active_view.get("started_at")
        if not started_at:
            return 0
        try:
            started = datetime.fromisoformat(str(started_at))
        except ValueError:
            return 0
        return max(0, int((datetime.now(timezone.utc) - started).total_seconds() * 1000))

    def _apply_event_to_active_view(self, session: AgentSession, event: AgentEvent) -> None:
        active_view = session.active_run_view
        if not active_view:
            return
        assistant = active_view.get("assistant")
        if not isinstance(assistant, dict):
            return

        active_view["updated_at"] = _utcnow_iso()
        active_view["status"] = "completed" if event.type == "completed" else "running"
        if event.type == "result":
            active_view["result"] = event.payload.get("result")
            active_view["is_error"] = bool(event.payload.get("is_error"))

        payload = event.payload
        if event.type == "context_compaction_progress":
            active_view["compaction_stage"] = payload.get("stage")
            return
        blocks = assistant.setdefault("blocks", [])
        if not isinstance(blocks, list):
            return

        from app.runtime.timeline import apply
        apply(blocks, event)
        if event.type == "assistant_visible_started":
            assistant["response_started_at"] = active_view["updated_at"]
        elif event.type == "completed":
            assistant["streaming"] = False
            assistant["elapsedMs"] = int(payload.get("elapsed_ms") or self._active_elapsed_ms(session))

    def _restore_final_history(self, session, run_id, event):
        from app.cluster.database import unit_of_work
        from app.services.context.history_store import history_store

        with unit_of_work():
            history_store.recover_attempts(session, include_run_id=run_id)
            if self._status_for_event(event) in {"failed", "cancelled", "timed_out"}:
                self._persist_aborted_projection(session, run_id, event)
            self._finalize_transcript(session)

    def _finalize_transcript(self, session: AgentSession) -> None:
        # 所有展示端从同一分支读取，运行快照只用于增量恢复。
        session.transcript = transcript_service.build_session_transcript(session)

    def _persist_aborted_projection(self, session: AgentSession, run_id: str, terminal_event: AgentEvent) -> None:
        from app.services.context.message_adapter import context_message_adapter
        view = session.active_run_view or {}
        blocks = copy.deepcopy((view.get("assistant") or {}).get("blocks") or [])
        if view.get("run_id") != run_id or not blocks:
            return
        from app.runtime import timeline
        timeline.apply(blocks, terminal_event)
        elapsed = terminal_event.payload.get("elapsed_ms")
        if elapsed is not None:
            blocks.append({"kind": "elapsed", "elapsed_ms": int(elapsed)})
        projection = context_message_adapter.make_assistant_message(content=None, blocks=blocks,
            run_id=run_id, turn_index=max((int(m.get("turn_index", 0)) for m in session.messages), default=0), status="incomplete")
        # 展示快照仅生成 UI 投影；模型历史仍只来自原始响应和真实工具结果。
        projection["projection_only"] = True
        session.messages.append(projection)


agent_run_service = AgentRunService()
