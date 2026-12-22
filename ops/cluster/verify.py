"""Real edge, API, scheduler, worker and database. No published ports, model network or Docker socket."""
import argparse
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from release import HERE, Stack


def verify(image):
    env = {key: secrets.token_hex(32) for key in ("PG_ADMIN_PASSWORD", "DB_PASSWORD", "ADMIN_PASSWORD",
           "AUTH_SECRET_KEY", "CAPABILITY_SECRET_ENCRYPTION_KEY")}
    env.update(RUNTIME_IMAGE=image, PUBLIC_URL="https://canary.invalid", LLM_BASE_URL="http://fixture:8000/v1",
               LLM_MODEL="fixture", LLM_API_KEY="isolated", ALERT_WEBHOOK="http://fixture:8000/alerts",
               MODEL_SLOTS="16", MODEL_RPM="100", MODEL_TPM="2000000", EXPECTED_WORKERS="1",
               SANDBOX_IMAGE="unused:isolated", NODE_ID="fixture", CLUSTER_NETWORK="unused",
               RUN_SLOTS="128", LOCAL_MODEL_SLOTS="32", DOCKER_GID="999")
    with tempfile.TemporaryDirectory(prefix="aether-verify-") as tmp:
        env["BACKUP_DIR"] = Path(tmp).as_posix()
        if os.name == "posix":
            os.chmod(tmp, 0o733)
        # 只渲染生产拓扑。所有实际启动的容器限定在下面的隔离项目中。
        prod = Stack("aether-config-"+secrets.token_hex(8), test_env=env)
        prod.args = ["docker", "compose", "-p", "aether-config", "-f", str(HERE/"compose.yaml"),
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
            stack.preflight(20)
            stack.gate("--limit", "20", "--rate", "5", "--allow", "platform:1", "--revision", "0",
                       "--reason", "smoke")
            smoke(200)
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
            for project in (stack, other):
                project.run("down", "-v", "--timeout", "8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    verify(parser.parse_args().image)
