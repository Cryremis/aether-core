"""Real edge, API, scheduler, worker and database. No published ports, model network or Docker socket."""
import argparse
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from release import HERE, Stack, compose_command


def validate_load(sql, stack, streams, frames, tool_every):
    # 逐条验证真实持久化游标，防止仅凭客户端收到终帧就判定成功。
    result = json.loads(sql(stack, """WITH counts AS (
        SELECT run_id, count(*) n, max(seq) tail,
               count(*) FILTER (WHERE type='content_delta') AS frames,
               count(*) FILTER (WHERE type='completed') AS ends,
               count(*) FILTER (WHERE type='tool_finished') AS tools
        FROM run_events GROUP BY run_id
    )
    SELECT json_build_object('durable_runs',count(*),'durable_frames',sum(c.frames),
        'tools',sum(c.tools),'invalid',count(*) FILTER (WHERE c.ends IS DISTINCT FROM 1
        OR a.status <> 'completed' OR a.event_cursor <> c.n OR c.n <> c.tail),
        'start_p95_s',percentile_cont(.95) WITHIN GROUP
            (ORDER BY extract(epoch FROM a.started_at::timestamptz - a.created_at::timestamptz)),
        'unsettled',(SELECT count(*) FROM model_reservations WHERE NOT settled))
        FROM agent_runs a LEFT JOIN counts c USING(run_id)"""))
    print(json.dumps(result), flush=True)
    expected_tools = (streams + tool_every - 1) // tool_every if tool_every else 0
    if (result["durable_runs"] != streams or result["durable_frames"] != streams * frames
            or result["tools"] != expected_tools or result["invalid"] or result["unsettled"]):
        raise RuntimeError("Durable stream integrity check failed")


def verify(image, streams=0, frames=120, interval=.1, rate=20, hold=0, workers=1, max_gap_ms=0, tool_every=0,
           max_delivery_ms=0):
    env = {key: secrets.token_hex(32) for key in ("PG_ADMIN_PASSWORD", "DB_PASSWORD", "ADMIN_PASSWORD",
           "AUTH_SECRET_KEY", "CAPABILITY_SECRET_ENCRYPTION_KEY")}
    env.update(RUNTIME_IMAGE=image, PUBLIC_URL="https://canary.invalid", LLM_BASE_URL="http://fixture:8000/v1",
               LLM_MODEL="fixture", LLM_API_KEY="isolated", ALERT_WEBHOOK="http://fixture:8000/alerts",
               MODEL_SLOTS="16", MODEL_RPM="100", MODEL_TPM="2000000", EXPECTED_WORKERS=str(workers),
               LOCAL_WORKERS=str(workers), FAILURE_DOMAIN="fixture", CAPACITY_POLICY="capacity",
               SANDBOX_IMAGE="unused:isolated", NODE_ID="fixture", CLUSTER_NETWORK="unused",
               RUN_SLOTS="128", LOCAL_MODEL_SLOTS="32", DOCKER_GID="999")
    if streams:
        env.update(RUN_SLOTS=str(1200 // workers + 8), FIXTURE_API_SLOTS="1200",
                   LOCAL_MODEL_SLOTS="0", MODEL_SLOTS="0", ALERT_WEBHOOK="",
                   MODEL_RPM="0", MODEL_TPM="0", FIXTURE_FRAMES=str(frames),
                   FIXTURE_INTERVAL=str(interval))
    with tempfile.TemporaryDirectory(prefix="aether-verify-") as tmp:
        env["BACKUP_DIR"] = Path(tmp).as_posix()
        if os.name == "posix":
            os.chmod(tmp, 0o733)
        # 只渲染生产拓扑。所有实际启动的容器限定在下面的隔离项目中。
        prod = Stack("aether-config-"+secrets.token_hex(8), test_env=env)
        prod.args = [*compose_command(), "-p", "aether-config", "-f", str(HERE/"compose.yaml"),
                     "-f", str(HERE/"production.yaml"), "-f", str(HERE/"distributed.yaml"),
                     "--env-file", os.devnull]
        prod.env.update(RUNTIME_IMAGE="fixture.invalid/canary@sha256:"+"1"*64,
                        ALERT_WEBHOOK="https://fixture.invalid/alerts")
        prod.validate_production()
        stack = Stack("aether-test-"+secrets.token_hex(8), test_env=env)
        other = Stack("aether-restore-"+secrets.token_hex(8), test_env=env)

        def smoke(expected):
            stack.run("exec", "-T", "fixture", "python", "fixture.py", str(expected), stdin=env["ADMIN_PASSWORD"]+"\n")

        def model_check(code):
            stack.run("exec", "-T", "fixture", "python", "-c",
                      "import httpx; c=httpx.Client(trust_env=False); " + code)

        def sql(target, statement):
            return target.run("exec", "-T", "db", "psql", "-U", "runtime", "-At", "-c", statement, capture=True)

        try:
            stack.run("up", "-d", "fixture")
            stack.migrate()
            stack.start()
            assert stack.gate()["max_inflight"] == 0
            smoke(429)
            if streams:
                # 单机隔离压测允许逼近单节点上限，不能用来放行生产。
                stack.gate("--limit", str(streams), "--rate", "1000", "--allow", "platform:1",
                           "--revision", "0", "--reason", "isolated HTTP load")
                try:
                    stack.run("exec", "-T", "fixture", "python", "-u", "fixture.py", "load",
                              str(streams), str(rate), str(hold), str(max_gap_ms), str(tool_every), str(max_delivery_ms),
                              stdin=env["ADMIN_PASSWORD"]+"\n", timeout=int(frames * interval + streams / max(rate, 1) + 600))
                finally:
                    # 即使超出时延门槛，也记录数据库完整性。
                    stack.gate("--limit", "0", "--reason", "end isolated load")
                    validate_load(sql, stack, streams, frames, tool_every)
                return
            stack.run("exec", "-T", "api", "python", "check.py", "storage-audit")
            stack.preflight(20)
            stack.gate("--limit", "20", "--rate", "5", "--allow", "platform:1", "--revision", "0",
                       "--reason", "smoke")
            smoke(200)
            resized = stack.resize(100, 10, 1, "live resize")
            assert resized["allowed"] == ["platform:1"] and resized["max_inflight"] == 100
            try:
                stack.resize(20, 5, 1, "stale revision")
            except ValueError:
                assert stack.gate()["max_inflight"] == 100
            else:
                raise AssertionError("Stale resize accepted")
            stack.gate("--limit", "0", "--reason", "smoke stop")
            smoke(429)
            stack.run("exec", "-T", "api", "python", "-c",
                      "open('/srv/aethercore/storage/drill','w').write('verified')")
            stack.run("stop", "worker")
            time.sleep(7)
            model_check("assert c.get('http://edge:8080/api/v1/health/ready').status_code == 503; "
                        "assert 'worker_missing' in c.get('http://fixture:8000/alerts').text")
            stack.run("start", "worker")
            time.sleep(10)
            model_check("assert any('worker_missing' in item['resolved'] for item in "
                        "c.get('http://fixture:8000/alerts').json()); "
                        "assert 'aethercore_workers 1' in c.get('http://monitor:9100/metrics').text")
            stack.stop("snapshot")
            stack.snapshot("backup", "release")
            stack.snapshot("verify", "release")
            other.run("up", "-d", "fixture")
            other.snapshot("restore", "release")
            assert sql(other, "SELECT count(*) FROM agent_runs WHERE status='completed'") == "1"
            assert sql(other, "SELECT max_inflight FROM runtime_rollout") == "0"
            other.start()
            other.run("exec", "-T", "api", "python", "-c",
                      "assert open('/srv/aethercore/storage/drill').read() == 'verified'")
            other.stop("restore verified")
            try:
                other.snapshot("restore", "release")
            except subprocess.CalledProcessError:
                assert sql(other, "SELECT count(*) FROM agent_runs WHERE status='completed'") == "1"
            else:
                raise AssertionError("Overwrote existing database")
            with (Path(tmp)/"release"/"storage.tar").open("ab") as archive:
                archive.write(b"corruption")
            try:
                other.snapshot("verify", "release")
            except subprocess.CalledProcessError:
                pass
            else:
                raise AssertionError("Corrupt archive passed verification")
            print("PASS isolated rollout, SSE, alarm/recovery, backup, restore and overwrite protection")
        except Exception:
            for project in (stack, other):
                project.run("logs", "--tail", "18", "api", "edge", "worker", "monitor", "fixture", "db")
            raise
        finally:
            try:
                stack.run("down", "-v", "--timeout", "8")
            finally:
                other.run("down", "-v", "--timeout", "8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--streams", type=int, default=0)
    parser.add_argument("--frames", type=int, default=120)
    parser.add_argument("--interval", type=float, default=.1)
    parser.add_argument("--rate", type=int, default=20, help="Chat requests per second, 0 for simultaneous burst")
    parser.add_argument("--tool-every", type=int, default=0, help="Run a read-only workspace listing every N chats")
    parser.add_argument("--hold", type=int, default=0)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--max-gap-ms", type=int, default=0)
    parser.add_argument("--max-delivery-ms", type=int, default=0, help="Bound producer-to-client p95")
    args = parser.parse_args()
    if not (0 <= args.streams <= 1000 and 2 <= args.frames <= 4096 and .05 <= args.interval <= 10
            and 0 <= args.rate <= 100 and 0 <= args.hold < args.frames * args.interval <= 3200):
        parser.error("Invalid stream count, pacing, or duration")
    if not 1 <= args.workers <= 8 or (not args.streams and args.workers != 1):
        parser.error("Use 1..8 workers for isolated load tests")
    if min(args.max_gap_ms, args.max_delivery_ms, args.tool_every) < 0:
        parser.error("Use nonnegative latency and tool settings")
    verify(**vars(args))
