from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.config import settings
from app.services.agent_run_service import agent_run_service
from app.services.durable_io import durable_io
from app.services.scheduling.executor import ScheduleExecutor
from app.services.scheduling.recurrence import next_occurrence
from app.services.session_service import session_service
from app.services.store import store_service
from app.services.lifecycle_service import lifecycle_service


logger = logging.getLogger(__name__)
MAX_CATCH_UP_PER_TASK = 32


class ScheduleScheduler:
    """持久化任务调度器。触发推进与 run 生成在 SQLite 事务内完成。"""

    def __init__(self) -> None:
        self._executor = ScheduleExecutor()
        self._tasks: list[asyncio.Task[Any]] = []
        self._running = False
        self._last_tick_at: datetime | None = None

    @property
    def last_tick_at(self) -> datetime | None:
        return self._last_tick_at

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._dispatcher(), name="schedule-dispatcher"),
            asyncio.create_task(self._lease_reaper(), name="schedule-lease-reaper"),
            *(
                asyncio.create_task(
                    self._worker(worker_index), name=f"schedule-worker-{worker_index}"
                )
                for worker_index in range(settings.scheduler_workers)
            ),
        ]

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def tick_once(self) -> int:
        if lifecycle_service.draining:
            return 0
        now = datetime.now(timezone.utc)
        created = await durable_io(
            store_service.materialize_due_schedule_tasks,
            now_iso=now.isoformat(),
            limit=64,
            build_plan=self._build_plan,
        )
        self._last_tick_at = now
        return len(created)

    async def health(self) -> dict[str, Any]:
        return {
            "enabled": settings.scheduler_enabled,
            "running": self._running,
            "last_tick_at": self._last_tick_at.isoformat() if self._last_tick_at else None,
            **await asyncio.to_thread(store_service.schedule_queue_stats),
        }

    def _build_plan(self, task: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        due = self._parse(task.get("next_run_at"))
        if due is None:
            return {"occurrences": [], "run_count_delta": 0}
        schedule = task.get("schedule") or {}
        timezone_name = str(task["timezone"])
        starts_at = self._parse(task.get("starts_at")) or due
        ends_at = self._parse(task.get("ends_at"))
        max_runs = int(task["max_runs"]) if task.get("max_runs") is not None else None
        remaining = max_runs - int(task["run_count"]) if max_runs is not None else None
        if remaining is not None and remaining <= 0:
            return {
                "occurrences": [],
                "run_count_delta": 0,
                "status": "completed",
                "next_run_at": None,
            }

        policy = str(task.get("missed_run_policy") or "skip")
        occurrences: list[datetime] = []
        cursor = due
        if policy == "catch_up":
            batch = min(MAX_CATCH_UP_PER_TASK, remaining) if remaining is not None else MAX_CATCH_UP_PER_TASK
            while cursor <= now and len(occurrences) < batch:
                occurrences.append(cursor)
                cursor = next_occurrence(
                    schedule, after=cursor, timezone_name=timezone_name
                )
        else:
            occurrences.append(due)
            cursor = (
                next_occurrence(schedule, after=now, timezone_name=timezone_name)
                if policy in {"skip", "run_once"}
                else next_occurrence(schedule, after=due, timezone_name=timezone_name)
            )

        if ends_at is not None:
            occurrences = [item for item in occurrences if item <= ends_at]
            if cursor > ends_at:
                cursor_dt = None
            else:
                cursor_dt = cursor
        else:
            cursor_dt = cursor

        if remaining is not None:
            occurrences = occurrences[:remaining]
        if not occurrences:
            return {
                "occurrences": [],
                "run_count_delta": 0,
                "status": "expired",
                "next_run_at": None,
            }

        if max_runs is not None and int(task["run_count"]) + len(occurrences) >= max_runs:
            next_run_at = None
            status = "completed"
        else:
            next_run_at = cursor_dt.isoformat() if cursor_dt else None
            status = "expired" if cursor_dt is None else None
        return {
            "occurrences": [item.isoformat() for item in occurrences],
            "run_count_delta": len(occurrences),
            "next_run_at": next_run_at,
            "status": status,
        }

    async def _dispatcher(self) -> None:
        while self._running:
            try:
                await self.tick_once()
            except Exception:  # noqa: BLE001 - 调度循环不能因单次异常退出
                logger.exception("定时任务调度 tick 失败")
            await asyncio.sleep(settings.scheduler_tick_seconds)

    async def _lease_reaper(self) -> None:
        while self._running:
            try:
                await self._recover_expired_runs()
            except Exception:
                logger.exception("定时任务租约巡检失败")
            await asyncio.sleep(settings.scheduler_tick_seconds)

    async def _worker(self, worker_index: int) -> None:
        while self._running:
            try:
                if lifecycle_service.draining:
                    await asyncio.sleep(0.5)
                    continue
                lease_owner = f"{uuid.uuid4().hex}:{worker_index}"
                run = await durable_io(
                    store_service.claim_next_schedule_run,
                    lease_owner=lease_owner,
                    lease_expires_at=self._lease_expiry(),
                )
                if run is not None:
                    with lifecycle_service.operation("schedule_runs"):
                        await self._execute_with_lease(run, lease_owner)
                else:
                    await asyncio.sleep(min(0.5, settings.scheduler_tick_seconds))
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - worker 必须持续服务后续任务
                logger.exception("定时任务 worker 执行失败")
                await asyncio.sleep(min(0.5, settings.scheduler_tick_seconds))

    @staticmethod
    def _lease_expiry() -> str:
        return (datetime.now(timezone.utc) + timedelta(seconds=settings.scheduler_lease_seconds)).isoformat()

    async def _execute_with_lease(self, run: dict[str, Any], lease_owner: str) -> None:
        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(min(30, settings.scheduler_lease_seconds / 3))
                renewed = await durable_io(
                    store_service.renew_schedule_run_lease, run["run_id"], lease_owner, self._lease_expiry(),
                )
                if not renewed:
                    return

        execution = asyncio.create_task(self._executor.execute(run))
        renewal = asyncio.create_task(heartbeat())
        try:
            done, _ = await asyncio.wait({execution, renewal}, return_when=asyncio.FIRST_COMPLETED)
            if renewal in done:
                await renewal
            if execution in done:
                await execution
        finally:
            for task in (renewal, execution):
                if not task.done():
                    task.cancel()
            await asyncio.gather(renewal, execution, return_exceptions=True)

    async def _recover_expired_runs(self) -> None:
        expired = await durable_io(store_service.recover_expired_schedule_run_leases)
        if expired:
            logger.warning("恢复 %d 个过期的定时任务执行租约", len(expired))
        async def cancel(run: dict[str, Any]) -> None:
            try:
                session = await asyncio.to_thread(session_service.get_or_create, run["session_id"])
                await agent_run_service.cancel_run(session, run["agent_run_id"])
            except Exception:
                logger.exception("取消租约过期的 Agent run %s 失败，将重试", run["agent_run_id"])

        stale = await asyncio.to_thread(store_service.list_expired_schedule_agents)
        size = settings.scheduler_workers
        for index in range(0, len(stale), size):
            await asyncio.gather(*(cancel(run) for run in stale[index:index + size]))

    @staticmethod
    def _parse(value: Any) -> datetime | None:
        if value in (None, ""):
            return None
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)


schedule_scheduler = ScheduleScheduler()
