"""低基数进程指标，按固定桶汇总，不保留请求、会话和工具内容。"""
from __future__ import annotations

import asyncio
import threading
from bisect import bisect_left
from collections import Counter
from contextlib import asynccontextmanager
from functools import wraps
from time import perf_counter

_BUCKETS_MS = (1, 5, 10, 25, 50, 100, 200, 250, 500, 1000, 5000, 30000)


class RuntimeMetrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._counts = Counter()
        self._histograms = {}

    def count(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counts[name] += amount

    def elapsed(self, name: str, start: float) -> None:
        self.observe_ms(name, max(0.0, (perf_counter() - start) * 1000))

    def observe_ms(self, name: str, ms: float) -> None:
        with self._lock:
            counts = self._histograms.setdefault(name, [0] * (len(_BUCKETS_MS) + 1))
            counts[bisect_left(_BUCKETS_MS, ms)] += 1

    def timed(self, name):
        def decorate(fn):
            @wraps(fn)
            async def measured(*args, **kwargs):
                start = perf_counter()
                try:
                    return await fn(*args, **kwargs)
                except Exception:
                    self.count(name + "_errors")
                    raise
                finally:
                    self.elapsed(name, start)
            return measured
        return decorate

    @asynccontextmanager
    async def monitor_loop(self):
        async def sample():
            while True:
                expected = perf_counter() + .25
                await asyncio.sleep(.25)
                self.elapsed("event_loop_lag", expected)

        task = asyncio.create_task(sample(), name="runtime-loop-lag")
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def snapshot(self) -> dict:
        with self._lock:
            return {"counts": dict(self._counts), "upper_bounds_ms": [*_BUCKETS_MS, None],
                    "histograms": {name: counts.copy() for name, counts in self._histograms.items()}}


metrics = RuntimeMetrics()
