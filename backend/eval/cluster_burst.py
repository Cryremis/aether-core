"""隔离的多进程突发实验。只允许使用本命令创建的临时 PostgreSQL 和模拟推理。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path


class LiveProgress:
    """按订阅端单调时钟统计完整秒。只保留当前秒的 Run 集合。"""

    def __init__(self, target, started):
        self.target = target
        self.started = started
        self.second = 0
        self.seen = set()
        self.peak = self.streak = self.longest = 0

    def advance(self, now):
        second = int(now - self.started)
        if second <= self.second:
            return
        self.streak = self.streak + 1 if len(self.seen) == self.target else 0
        self.longest = max(self.longest, self.streak)
        if second > self.second + 1:
            self.streak = 0
        self.seen.clear()
        self.second = second

    def record(self, run_id, now):
        self.advance(now)
        self.seen.add(run_id)
        self.peak = max(self.peak, len(self.seen))


@contextmanager
def isolated_db(in_container: bool):
    if in_container:
        if not Path("/.dockerenv").exists():
            raise RuntimeError("Use eval.docker_cluster to start the container workload")
        password = os.environ.pop("POSTGRES_PASSWORD")
        yield f"host=127.0.0.1 port=5432 user=postgres password={password} dbname=postgres"
    else:
        with temporary_postgres() as dsn:
            yield dsn


@contextmanager
def temporary_postgres():
    password = secrets.token_hex(20)

    def docker(*args):
        return subprocess.check_output(["docker", *args], text=True, timeout=60,
                                       env={**os.environ, "POSTGRES_PASSWORD": password}).strip()

    container = docker("run", "-d", "--rm", "--pull=never", "--tmpfs", "/var/lib/postgresql/data",
                       "-p", "127.0.0.1::5432", "-e", "POSTGRES_PASSWORD", "postgres:15-alpine")
    try:
        port = docker("port", container, "5432/tcp").rsplit(":", 1)[1]
        for _ in range(60):
            if subprocess.run(["docker", "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                              capture_output=True, timeout=10).returncode == 0:
                break
            time.sleep(.3)
        else:
            raise TimeoutError("Ephemeral PostgreSQL did not start")
        yield f"host=127.0.0.1 port={port} user=postgres password={password} dbname=postgres"
    except BaseException:
        # 只保留测试容器的服务器诊断信息，不打印 SQL、DSN 或请求内容。
        logs = subprocess.run(["docker", "logs", "--tail", "80", container], capture_output=True,
                              text=True, timeout=15)
        for line in logs.stderr.splitlines():
            if any(marker in line for marker in ("FATAL:", "PANIC:", "ERROR:", "terminating connection")):
                print(line.replace(password, "***"), file=sys.stderr)
        raise
    finally:
        docker("stop", "-t", "1", container)


async def execute_node():
    from app.cluster.database import close_pools, schema
    from app.cluster.worker import Worker
    from app.core.config import settings
    from app.services.llm_client import llm_client
    from app.services.runtime_metrics import metrics
    from eval.runner import mock_transport

    schema()
    worker = Worker()
    done = settings.resolved_storage_root / "done"
    try:
        transport = mock_transport(float(os.environ["BURST_FRAME_SECONDS"]),
                                   content_frames=int(os.environ["BURST_CONTENT_FRAMES"]))
        async with llm_client.lifespan(transport=transport), metrics.monitor_loop():
            (done.parent / (settings.runtime_node_id + ".ready")).touch()
            while not done.exists():
                await worker.tick()
                await asyncio.sleep(.1)
            await worker.drain()
            (done.parent / (settings.runtime_node_id + ".json")).write_text(
                json.dumps(metrics.snapshot()), encoding="utf-8")
    finally:
        close_pools()


async def burst(args, root):
    from app.cluster.database import close_pools, schema, transaction
    from app.cluster.streams import streams
    from app.services.agent_run_service import agent_run_service
    from app.services.session_service import session_service
    from app.services.runtime_metrics import metrics
    from eval.runner import percentile

    schema(migrate=True)
    with transaction() as tx:
        accounts = [f"platform:{n+1}" for n in range(args.tenants)] or ["user:None"]
        tx.execute("""UPDATE runtime_rollout SET allowed=?,max_inflight=?,per_second=5000,tokens=5000
            WHERE revision=0 AND max_inflight=0""", (accounts, args.runs))
    nodes = []
    watchers = []
    tasks = []
    started = time.monotonic()
    try:
        def prepare(index):
            session = session_service.get_or_create()
            if args.tenants:
                session.platform_id = index % args.tenants + 1
                session_service.persist(session)
            return session

        with ThreadPoolExecutor(max_workers=6) as pool:
            sessions = list(pool.map(prepare, range(args.runs)))
        print(f"Prepared {len(sessions)} sessions in {time.monotonic()-started:.2f}s", flush=True)
        for index in range(args.nodes):
            env = {**os.environ, "RUNTIME_ROLE": "worker", "RUNTIME_NODE_ID": f"test-{index}"}
            nodes.append(subprocess.Popen([sys.executable, "-c",
                "import asyncio; from eval.cluster_burst import execute_node; asyncio.run(execute_node())"],
                env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        # 将进程冷启动与稳定接单分开计量，避免把未就绪的实例当作在线执行容量。
        boot = time.monotonic()
        while len(list(root.glob("test-*.ready"))) < args.nodes:
            if any(p.poll() is not None for p in nodes) or time.monotonic() - boot > 60:
                raise RuntimeError("Worker startup failed")
            await asyncio.sleep(.05)
        started = time.monotonic()
        boot_seconds = started - boot
        progress = LiveProgress(args.runs, started)
        admitted = []
        from_arrival = []
        slots = asyncio.Semaphore(min(args.runs, 64))

        async def observe(run_id):
            queue, live = await agent_run_service.subscribe_from(run_id, 0)
            cursor = 0
            terminal = False

            def consume(event, *, realtime=False):
                nonlocal cursor, terminal
                if event.seq <= cursor:
                    return
                if terminal or event.seq != cursor + 1:
                    raise RuntimeError("Subscription cursor gap or event after terminal")
                cursor = event.seq
                if realtime and event.type == "content_delta":
                    progress.record(run_id, time.monotonic())
                terminal = event.type == "completed"

            try:
                async for events, _ in agent_run_service.replay_pages(run_id, 0):
                    for event in events:
                        consume(event)
                while live and not terminal:
                    event = await queue.get()
                    if event is None:
                        break
                    consume(event, realtime=True)
                return terminal
            finally:
                await agent_run_service.unsubscribe(run_id, queue)

        async def submit(index, session):
            scheduled = started + (index / args.rate if args.rate else 0)
            if args.rate:
                await asyncio.sleep(max(0, scheduled - time.monotonic()))
            async with slots:
                before = time.monotonic()
                rid = await agent_run_service.start_chat_run(session, "简短确认", emit_started=True)
                admitted.append((time.monotonic()-before)*1000)
                from_arrival.append((time.monotonic()-scheduled)*1000)
                if args.subscribe:
                    watchers.append(asyncio.create_task(observe(rid)))

        def count_states():
            with transaction(control=True) as tx:
                return dict(tx.execute("SELECT status, count(*) FROM agent_runs GROUP BY status").fetchall())

        tasks = [asyncio.create_task(submit(i, s)) for i, s in enumerate(sessions)]
        peak = 0
        at_target_since = None
        sustained = 0.0
        next_log = 0
        while True:
            if any(node.poll() is not None for node in nodes):
                raise RuntimeError("Execution node exited prematurely")
            if time.monotonic()-started > args.timeout:
                raise TimeoutError("Cluster burst deadline exceeded")
            states = await asyncio.to_thread(count_states)
            peak = max(peak, states.get("running", 0))
            if states.get("running", 0) == args.runs:
                at_target_since = at_target_since or time.monotonic()
                sustained = max(sustained, time.monotonic() - at_target_since)
            else:
                at_target_since = None
            if time.monotonic() >= next_log:
                print(f"{time.monotonic()-started:.1f}s {states}", flush=True)
                next_log = time.monotonic()+10
            if all(t.done() for t in tasks):
                await asyncio.gather(*tasks)
                if sum(states.values()) == args.runs and not states.get("queued") and not states.get("running"):
                    break
            await asyncio.sleep(.2)
        elapsed = time.monotonic()-started
        delivered = sum(await asyncio.wait_for(asyncio.gather(*watchers), timeout=30))
        progress.advance(time.monotonic())
        (root / "done").touch()
        for node in nodes:
            if await asyncio.to_thread(node.wait, timeout=30):
                raise RuntimeError("Worker shutdown failed")
        workers = [json.loads((root / f"test-{i}.json").read_text(encoding="utf-8")) for i in range(args.nodes)]
        events = [sum(bucket) for bucket in zip(*(w["histograms"].get("event_durable",
                  [0]*len(w["upper_bounds_ms"])) for w in workers), strict=True)]
        durable = sum(events[:workers[0]["upper_bounds_ms"].index(250)+1])
        deadlocks = sum(w["counts"].get("event_deadlock_retries", 0) for w in workers)
        with transaction() as tx:
            tenant_count, settled = tx.execute("""SELECT count(DISTINCT tenant),count(*) FILTER (WHERE settled)
                FROM model_reservations""").fetchone()
            persisted, content = tx.execute("""SELECT count(*), count(*) FILTER (WHERE type='content_delta')
                FROM run_events""").fetchone()
            peak_content = tx.execute("""SELECT coalesce(max(n),0) FROM (
                SELECT count(*) AS n FROM run_events WHERE type='content_delta'
                GROUP BY date_trunc('second',created_at::timestamptz)
            ) AS per_second""").fetchone()[0]
            integrity = tx.execute("""SELECT count(*) FROM agent_runs a LEFT JOIN (
                    SELECT run_id,count(*) AS n,max(seq) AS tail,count(*) FILTER (WHERE type='completed') AS ends
                    FROM run_events GROUP BY run_id) e USING(run_id)
                WHERE n IS NULL OR n<>a.event_cursor OR tail<>n OR ends<>1""").fetchone()[0]
            latency, queue = tx.execute("""SELECT percentile_cont(.95) WITHIN GROUP
                (ORDER BY extract(epoch FROM finished_at::timestamptz-created_at::timestamptz)),
                percentile_cont(.95) WITHIN GROUP
                (ORDER BY extract(epoch FROM started_at::timestamptz-created_at::timestamptz))
                FROM agent_runs""").fetchone()
        report = {"runs": args.runs, "nodes": args.nodes, "frame_seconds": args.delay, "states": states,
                  "observed_peak_running": peak, "observed_peak_seconds": round(sustained, 2),
                  "elapsed_s": round(elapsed, 2),
                  "worker_boot_s": round(boot_seconds, 2), "measured_events": sum(events),
                  "persisted_events": persisted, "tenants": tenant_count, "settled_requests": settled,
                  "event_deadlocks": deadlocks, "batch_size": args.batch_size,
                  "admission_slots": args.admission_slots, "db_pool_size": args.db_pool_size,
                  "admission_batch": args.admission_batch,
                  "content_events": content, "peak_content_events_per_second": peak_content,
                  "event_within_250ms_pct": round(100*durable/max(1,sum(events)), 4),
                  "snapshot_reuses": metrics.snapshot()["counts"].get("admission_snapshot_reused", 0),
                  "target_arrivals_per_second": args.rate, "content_frames": args.frames,
                  "arrival_to_ack_p95_ms": percentile(from_arrival, .95),
                  "admission_p95_ms": percentile(admitted, .95), "run_p95_s": round(latency or 0, 2),
                  "created_to_started_p95_s": round(queue or 0, 2),
                  "subscriptions": len(watchers), "delivered_terminals": delivered,
                  "peak_live_content_runs_1s": progress.peak if args.subscribe else None,
                  "full_live_content_seconds": progress.longest if args.subscribe else None,
                  "min_live_seconds": args.min_live_seconds,
                  "invalid_cursors_or_terminals": integrity}
        report["integrity_passed"] = (states == {"completed": args.runs} and not integrity and not deadlocks
                                      and sum(events) == persisted and settled == args.runs
                                      and content == args.runs * args.frames
                                      and tenant_count == max(1, args.tenants)
                                      and peak == args.runs and sustained >= args.min_peak_seconds
                                      and delivered == len(watchers))
        report["live_progress_passed"] = progress.longest >= args.min_live_seconds
        report["latency_passed"] = (report["admission_p95_ms"] <= 200
                                    and queue is not None and queue <= 1
                                    and sum(events) > 0 and durable*100 >= 99*sum(events)
                                    and (not args.rate or report["arrival_to_ack_p95_ms"] <= 200))
        print(json.dumps(report), flush=True)
        if args.output:
            report["api"] = metrics.snapshot()
            report["workers"] = workers
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if not report["integrity_passed"]:
            return 1
        if not report["live_progress_passed"]:
            return 3
        return 2 if args.check_latency and not report["latency_passed"] else 0
    finally:
        (root / "done").touch()
        for task in tasks + watchers:
            task.cancel()
        await asyncio.gather(*tasks, *watchers, return_exceptions=True)
        await streams.close()
        for node in nodes:
            try:
                node.wait(timeout=15)
            except subprocess.TimeoutExpired:
                node.terminate()
                node.wait(timeout=15)
        close_pools()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-container", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--runs", type=int, default=32)
    parser.add_argument("--nodes", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=32, help="Maximum events per worker transaction")
    parser.add_argument("--admission-slots", type=int, default=8, help="Reserved API admission connections")
    parser.add_argument("--admission-batch", type=int, default=32, help="Maximum snapshot admissions per transaction")
    parser.add_argument("--db-pool-size", type=int, default=10, help="Business connections per process")
    parser.add_argument("--tenants", type=int, default=0, help="Synthetic platform identities, 0 for unbound runs")
    parser.add_argument("--delay", type=float, default=.25, help="Seconds per mock SSE frame")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--min-peak-seconds", type=float, default=0,
                        help="Require this many consecutive seconds sampled at the full target")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--subscribe", action="store_true", help="Verify one service-level stream per run")
    parser.add_argument("--min-live-seconds", type=int, default=0,
                        help="Consecutive full seconds with new live content on every subscription")
    parser.add_argument("--rate", type=float, default=0, help="Target arrivals/s, 0 submits a single burst")
    parser.add_argument("--check-latency", action="store_true", help="Also fail if the latency budget is exceeded")
    parser.add_argument("--frames", type=int, default=1, help="Mock content frames per run")
    args = parser.parse_args()
    if not 0 <= args.min_live_seconds < args.timeout or (args.min_live_seconds and not args.subscribe):
        parser.error("Live progress requires --subscribe and a duration from zero to below timeout")
    if not 1 <= args.admission_batch <= 64:
        parser.error("Use 1..64 snapshot admissions per transaction")
    if not 4 <= args.db_pool_size <= 10:
        parser.error("Use a pool size of 4..10 with the disposable PostgreSQL instance")
    if not 1 <= args.admission_slots <= 32:
        parser.error("Use 1..32 admission slots")
    if not 1 <= args.batch_size <= 256:
        parser.error("Use a batch size between 1 and 256")
    if not 0 <= args.min_peak_seconds < args.timeout:
        parser.error("Require nonnegative peak time below the overall timeout")
    if not 0 <= args.tenants <= args.runs:
        parser.error("Use 0..runs platform identities")
    if not (0 <= args.rate <= 5000 and 1 <= args.frames <= 1024):
        parser.error("Use 0..5000 arrivals/s and 1..1024 content frames")
    if not (1 <= args.runs <= 5000 and 1 <= args.nodes <= 6 and 0 <= args.delay <= 120 and args.timeout > 0):
        parser.error("Use 1..5000 runs, 1..6 nodes, 0..120s per frame and positive timeout")
    with tempfile.TemporaryDirectory(prefix="aether-burst-") as tmp, isolated_db(args.local_container) as dsn:
        os.environ.update(STORAGE_ROOT=tmp, RUNTIME_ROLE="api", RUNTIME_POSTGRES_DSN=dsn,
            CAPABILITY_SECRET_ENCRYPTION_KEY=secrets.token_urlsafe(32), AUTH_SECRET_KEY=secrets.token_hex(32),
            APP_DEBUG="false", AGENT_EVENT_BATCH_SIZE=str(args.batch_size),
            RUNTIME_ADMISSION_SLOTS=str(args.admission_slots),
            RUNTIME_ADMISSION_BATCH=str(args.admission_batch),
            RUNTIME_DB_POOL_SIZE=str(args.db_pool_size), RUNTIME_PROVIDER_SLOTS=str(args.runs),
            MAX_CONCURRENT_AGENT_RUNS=str(min(4096, max(8, args.runs*2))),
            MAX_CONCURRENT_LLM_REQUESTS_PER_PROVIDER=str(min(1024, args.runs)),
            RUNTIME_TENANT_QUEUE_CAPACITY=str(args.runs), RUNTIME_QUEUE_CAPACITY=str(args.runs),
            RUNTIME_QUEUE_DEADLINE_SECONDS=str(args.timeout), RUNTIME_LEASE_SECONDS="120",
            RUNTIME_S3_BUCKET="", RUNTIME_PROVIDER_RPM="0", RUNTIME_PROVIDER_TPM="0",
            LLM_BASE_URL="http://model.eval.invalid/v1", LLM_MODEL="fixture-model", LLM_API_KEY="",
            MODELS_FETCH_ENABLED="false", LLM_MODEL_DISCOVERY_ENABLED="false", AETHERCORE_DISABLE_MODELS_FETCH="true",
            LLM_NETWORK_ENABLED="false", AGENT_MODEL_RETRY_ATTEMPTS="0", BURST_FRAME_SECONDS=str(args.delay),
            BURST_CONTENT_FRAMES=str(args.frames), BUILT_IN_SKILLS_DIR=str(Path(tmp) / "skills"))
        return asyncio.run(burst(args, Path(tmp)))


if __name__ == "__main__":
    sys.exit(main())
