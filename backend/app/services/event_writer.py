"""合并同一事件循环内不同 Run 的增量。每个生产者等待提交，保留背压。"""
from __future__ import annotations

import asyncio
from collections import deque
from time import perf_counter

from app.core.config import settings
from app.services.durable_io import durable_io
from app.services.runtime_metrics import metrics
from app.services.store import store_service


class EventWriter:
    def __init__(self):
        self._pending = deque()
        self._task = None

    async def append(self, **record):
        start = perf_counter()
        try:
            lease = None
            if settings.clustered:
                from app.cluster.database import current_lease
                lease = current_lease.get()
                batchable = lease and lease.run_id == record["run_id"]
                if batchable and record.get("status") is not None:
                    from app.cluster.events import commit_terminal
                    return await commit_terminal(record)
            else:
                batchable = record["event_type"] in {"content_delta", "reasoning_delta", "tool_output_delta"}
            if (not batchable or settings.agent_event_batch_size == 1 or record.get("status") is not None
                    or record.get("finalize_replay")):
                return await durable_io(store_service.append_agent_run_event, **record)
            future = asyncio.get_running_loop().create_future()
            self._pending.append((record, lease, future))
            if self._task is None:
                self._task = asyncio.create_task(self._flush())
            return await future
        finally:
            metrics.elapsed("event_commit", start)

    async def _flush(self):
        try:
            while self._pending:
                batch = [self._pending.popleft()
                         for _ in range(min(len(self._pending), settings.agent_event_batch_size))]
                try:
                    if settings.clustered:
                        from app.cluster.events import commit_batch
                        result = await commit_batch([(r, lease) for r, lease, _ in batch])
                    elif len(batch) == 1:
                        result = [await durable_io(store_service.append_agent_run_event, **batch[0][0])]
                    else:
                        result = await durable_io(store_service.append_agent_run_events, [r for r, _, _ in batch])
                    metrics.count("event_transactions")
                    metrics.count("event_records", len(batch))
                except Exception as exc:
                    for _, _, future in batch:
                        if not future.done():
                            future.set_exception(exc)
                else:
                    for (_, _, future), seq in zip(batch, result, strict=True):
                        if future.done():
                            continue
                        if isinstance(seq, Exception):
                            future.set_exception(seq)
                        else:
                            future.set_result(seq)
        finally:
            self._task = None
