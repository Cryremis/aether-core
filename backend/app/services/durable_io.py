"""有界后台 I/O。取消调用方时，等待已开始的提交完成再释放运行。"""
from __future__ import annotations

import asyncio
from time import perf_counter
from weakref import WeakValueDictionary

from app.core.config import settings
from app.services.runtime_metrics import metrics


_slots = WeakValueDictionary()


async def finish_on_cancel(operation):
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


async def durable_io(function, *args, **kwargs):
    loop = asyncio.get_running_loop()
    capacity = max(2, settings.runtime_db_pool_size - 2) if settings.clustered else 4
    slots = _slots.setdefault(loop, asyncio.Semaphore(capacity))
    started = perf_counter()
    async with slots:
        metrics.elapsed("io_queue", started)
        started = perf_counter()
        try:
            return await finish_on_cancel(asyncio.to_thread(function, *args, **kwargs))
        finally:
            metrics.elapsed("io_execution", started)
