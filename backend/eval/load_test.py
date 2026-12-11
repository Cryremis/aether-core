from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import sys
import tracemalloc
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from eval.runner import add_common_arguments, isolated_runtime, percentile, run_case, write_report


class SqliteBusyCounter(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.busy = 0

    def emit(self, record):
        message = record.getMessage()
        if "SQLITE_BUSY" in message or "SQLITE_LOCKED" in message:
            self.busy += 1


def working_set() -> int | None:
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("size", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
                (name, ctypes.c_size_t) for name in ("peak_working_set", "working_set", "peak_paged", "paged",
                                                    "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile")]

        counters = Counters()
        counters.size = ctypes.sizeof(counters)
        process = ctypes.c_void_p(-1)  # 当前进程的 pseudo handle
        result = ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.size)
        return counters.working_set if result else None
    try:
        resident_pages = int(Path("/proc/self/statm").read_text().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


async def monitor_loop(stop: asyncio.Event, samples: list[float], rss_samples: list[int]) -> None:
    loop = asyncio.get_running_loop()
    interval = .02
    next_rss_at = 0.0
    while not stop.is_set():
        due = loop.time() + interval
        await asyncio.sleep(interval)
        samples.append(max(0, loop.time() - due) * 1000)
        if loop.time() >= next_rss_at:
            if (rss := working_set()) is not None:
                rss_samples.append(rss)
            next_rss_at = loop.time() + 1


async def load(args, storage: Path) -> dict:
    async with isolated_runtime(storage=storage, mock=args.mock_llm, concurrency=args.concurrency,
                                mock_delay=args.mock_latency_ms / 1000) as service:
        counter = SqliteBusyCounter()
        logger = logging.getLogger("app.services.sqlite_resilience")
        logger.addHandler(counter)
        if args.trace_python_heap:
            tracemalloc.start(1)
        baseline, _ = tracemalloc.get_traced_memory()
        baseline_rss = working_set()
        stop = asyncio.Event()
        lag: list[float] = []
        rss_samples: list[int] = []
        monitor = asyncio.create_task(monitor_loop(stop, lag, rss_samples))
        started = perf_counter()
        work = iter(range(args.sessions))
        results: list[dict] = []

        async def worker() -> None:
            for index in work:
                padding = ("工单记录用于评估长上下文。" * (args.prompt_chars // 10 + 1))[:args.prompt_chars]
                case = {"case_id": f"session-{index}", "site": "Load test", "turns": [
                    f"记录 {index + 1}/{turn + 1}。阅读下文，然后简短确认。\n{padding}" for turn in range(args.turns)],
                    "assertions": []}
                try:
                    result = await run_case(service, case, args.cache_friendly, args.timeout, retain_session=True)
                except Exception as exc:
                    results.append({"passed": False, "status": type(exc).__name__})
                else:
                    results.append(result)

        try:
            await asyncio.gather(*(worker() for _ in range(min(args.sessions, args.concurrency))))
        finally:
            stop.set()
            await monitor
            current, peak = tracemalloc.get_traced_memory()
            if args.trace_python_heap:
                tracemalloc.stop()
            logger.removeHandler(counter)
        elapsed = perf_counter() - started
        latencies = [item["elapsed_ms"] for item in results if "elapsed_ms" in item]
        ttft = [value for item in results for value in item.get("ttft_ms", [])]
        final_rss = working_set()
        return {"mode": "mock_llm" if args.mock_llm else "test_inference_endpoint", "sessions": args.sessions,
                "concurrency": args.concurrency, "turns": args.turns, "elapsed_s": round(elapsed, 2),
                "sessions_per_second": round(len(results) / elapsed, 2),
                "session_latency_ms": distribution(latencies), "ttft_ms": distribution(ttft),
                "event_loop_lag_ms": distribution(lag), "sqlite_busy_events": counter.busy,
                "rss_growth_bytes": final_rss - baseline_rss if final_rss is not None and baseline_rss is not None else None,
                "rss_peak_sampled_bytes": max(rss_samples, default=final_rss),
                "python_heap_growth_bytes": current - baseline if args.trace_python_heap else None,
                "python_heap_peak_bytes": peak if args.trace_python_heap else None,
                "errors": dict(Counter(item["status"] for item in results if not item["passed"]))}


def distribution(values: list[float]) -> dict:
    return {"p50": percentile(values, .5), "p95": percentile(values, .95), "p99": percentile(values, .99)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure AetherCore under concurrent multi-turn sessions")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--sessions", type=int, default=50)
    parser.add_argument("--turns", type=int, default=4)
    parser.add_argument("--prompt-chars", type=int, default=1200)
    parser.add_argument("--mock-latency-ms", type=float, default=2)
    parser.add_argument("--cache-friendly", action="store_true")
    parser.add_argument("--trace-python-heap", action="store_true", help="Also track Python allocations (adds profiling overhead)")
    add_common_arguments(parser)
    args = parser.parse_args()
    if min(args.concurrency, args.sessions, args.turns, args.timeout) <= 0 or min(args.prompt_chars, args.mock_latency_ms) < 0:
        parser.error("counts and timeout must be positive; prompt size and mock delay must be nonnegative")
    with TemporaryDirectory(prefix="aethercore-load-") as directory:
        result = asyncio.run(load(args, Path(directory)))
    markdown = "\n".join(["# Harness load test", "", f"{result['sessions']} sessions at concurrency {result['concurrency']}", "",
        "| Latency (ms) | P50 | P95 | P99 |", "| --- | ---: | ---: | ---: |",
        *(f"| {key} | {result[key]['p50']} | {result[key]['p95']} | {result[key]['p99']} |"
          for key in ("session_latency_ms", "ttft_ms", "event_loop_lag_ms")), "",
        *(f"- {key}: {result[key]}" for key in ("sqlite_busy_events", "rss_growth_bytes", "rss_peak_sampled_bytes", "errors"))])
    write_report(result, markdown, args.output)
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
