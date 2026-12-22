"""独立执行进程与调度进程。停止信号先停止领取，随后限时排空。"""
from __future__ import annotations

import asyncio
import logging
import signal
import uuid
from contextvars import Context
from time import monotonic, perf_counter

from app.cluster import dispatch, quota
from app.cluster.database import LeaseLost, current_lease
from app.cluster.membership import role_lock
from app.core.config import settings
from app.services.agent_run_service import LiveRunState, _utcnow_iso, agent_run_service
from app.services.cross_chat_service import cross_chat_service
from app.services.lifecycle_service import lifecycle_service
from app.services.llm_client import llm_client
from app.services.runtime_metrics import metrics
from app.services.scheduling.scheduler import schedule_scheduler
from app.services.session_service import session_service
from app.services.workspace_runtime_service import workspace_runtime_service

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, service=agent_run_service):
        self.owner = uuid.uuid4().hex
        self.service = service
        self.tasks = set()
        self._renewals = {}
        self._heartbeat = None

    def _watch_lease(self, lease):
        signal = asyncio.get_running_loop().create_future()
        self._renewals[lease] = signal
        if self._heartbeat is None:
            # 心跳不继承第一个 Run 的身份。每个 Worker 只维护一个定时器。
            self._heartbeat = asyncio.create_task(self._monitor_leases(), context=Context())
        return signal

    async def _monitor_leases(self):
        try:
            while self._renewals:
                await asyncio.sleep(min(1, settings.runtime_lease_seconds / 4))
                leases = list(self._renewals)
                for offset in range(0, len(leases), 512):
                    batch = leases[offset:offset + 512]
                    started = perf_counter()
                    try:
                        states = await asyncio.to_thread(dispatch.renew_many, batch)
                    except Exception:
                        logger.exception("Worker could not verify run leases")
                        metrics.count("heartbeat_errors")
                        states = {}
                    metrics.elapsed("lease_check", started)
                    for lease in batch:
                        signal = self._renewals.get(lease)
                        if signal is None or signal.done():
                            continue
                        if lease.run_id not in states:
                            signal.set_result("lost")
                        elif states[lease.run_id]:
                            signal.set_result("cancel")
        finally:
            self._heartbeat = None

    async def execute(self, claim):
        lease, job = claim
        rid = lease.run_id
        session_id = job["session_id"]
        try:
            started = perf_counter()
            session = await asyncio.to_thread(session_service.load_claim, session_id, job["workspace_id"])
            metrics.elapsed("session_restore", started)
            if session.workspace_id != job["workspace_id"]:
                raise RuntimeError("Workspace changed during admission")
            if lease.tenant and dispatch.tenant_key(session) != lease.tenant:
                raise RuntimeError("Tenant changed during admission")
            await asyncio.to_thread(dispatch.begin, lease, session.ledger_revision)
        except Exception:
            session_service.evict_cached_session(session_id)
            metrics.count("claim_restore_errors")
            logger.exception("Worker could not load checkpoint for %s", rid)
            return
        token = current_lease.set(lease)
        try:
            session.active_run_view = self.service.new_view(rid, session_id, _utcnow_iso())
            inputs = job["input"]
            if job["checkpoint"].get("boundary") == "before_model":
                inputs = {**inputs, "emit_started": False, "resume_checkpoint": job["checkpoint"]}
            execution = lifecycle_service.create_task(
                self.service._drive_run(rid, session, **inputs), label="agent_runs")
            self.service._runs[rid] = LiveRunState(rid, session_id, execution)
            self.service._session_runs[session_id] = rid
            signal = self._watch_lease(lease)
            try:
                # 健康租约无需反复唤醒执行协程，只在结束、取消或失去所有权时通知。
                await asyncio.wait({execution, signal}, return_when=asyncio.FIRST_COMPLETED)
                if not execution.done():
                    if signal.result() == "cancel":
                        session.request_abort()
                        execution.cancel()
                    elif not await asyncio.to_thread(dispatch.finished, rid):
                        raise LeaseLost("Run lease lost")
                await execution
            except LeaseLost:
                metrics.count("leases_lost")
            finally:
                self._renewals.pop(lease, None)
                signal.cancel()
                if not execution.done():
                    execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
        finally:
            current_lease.reset(token)
            session_service.evict_cached_session(session_id)

    def _finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("Run worker failed", exc_info=task.exception())

    async def tick(self):
        capacity = settings.max_concurrent_agent_runs
        deadline = monotonic() + 1
        while len(self.tasks) < capacity and not lifecycle_service.draining and monotonic() < deadline:
            # 保留最后一组槽给子任务，避免父任务占满所有资源再等待子任务。
            child_only = capacity > 1 and len(self.tasks) >= capacity - max(1, capacity // 8)
            available = capacity if child_only or capacity == 1 else capacity - max(1, capacity // 8)
            claims = await asyncio.to_thread(dispatch.claim_many, self.owner, settings.runtime_node_id,
                                             limit=available - len(self.tasks), child_only=child_only)
            if not claims:
                return
            for claim in claims:
                task = asyncio.create_task(self.execute(claim))
                self.tasks.add(task)
                task.add_done_callback(self._finished)

    async def drain(self):
        if self.tasks:
            _, pending = await asyncio.wait(tuple(self.tasks), timeout=settings.runtime_lease_seconds)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self._heartbeat:
            await self._heartbeat


async def serve():
    worker = Worker() if settings.runtime_role == "worker" else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    with role_lock() as heartbeat:
        async with llm_client.lifespan(), metrics.monitor_loop():
            lifecycle_service.start()
            if worker:
                await workspace_runtime_service.start_background_tasks()
            else:
                await agent_run_service.start_background_tasks()
                if settings.scheduler_enabled:
                    await schedule_scheduler.start()
                await cross_chat_service.start()
            try:
                while not stop.is_set():
                    await asyncio.to_thread(heartbeat)
                    if worker:
                        await worker.tick()
                    else:
                        await asyncio.to_thread(dispatch.recover)
                        await asyncio.to_thread(quota.prune)
                    try:
                        await asyncio.wait_for(stop.wait(), .15 if worker else 1)
                    except TimeoutError:
                        pass
            finally:
                if worker:
                    await worker.drain()
                    await workspace_runtime_service.stop_background_tasks()
                else:
                    await cross_chat_service.stop()
                    await schedule_scheduler.stop()
                    await agent_run_service.stop_background_tasks()
                lifecycle_service.stop()
