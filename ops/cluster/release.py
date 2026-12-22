"""Explicit operations for a single, dedicated Compose canary stack."""
import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Stack:
    def __init__(self, project, *, env_file=None, test_env=None, distributed=False):
        if not re.fullmatch(r"aether-[a-z0-9-]+", project):
            raise ValueError("Use a dedicated aether-... project")
        self.env = {**os.environ, **(test_env or {})}
        self.args = ["docker", "compose", "-p", project, "-f", str(HERE/"compose.yaml")]
        if test_env is not None:
            self.args += ["-f", str(HERE/"isolated.yaml"), "--env-file", os.devnull]
        else:
            self.args += ["-f", str(HERE/"production.yaml"), "--env-file", str(env_file.resolve(strict=True))]
            if distributed:
                self.args += ["-f", str(HERE/"distributed.yaml")]
        self.run("config", "--quiet")

    def validate_production(self):
        # 读取实际合并的配置，不向终端、日志或异常写入密钥。
        cfg = json.loads(self.run("--profile", "ops", "config", "--format", "json", capture=True))
        services = cfg["services"]
        env = services["api"]["environment"]
        db = services["db"]["environment"]
        backup = next(v["source"] for v in services["snapshot"]["volumes"] if v["target"] == "/vault")
        if not Path(backup).is_absolute() or Path(backup).resolve().is_relative_to("/srv/aethercore/storage"):
            raise ValueError("Use a separate absolute backup directory outside live storage")
        secrets = [db["POSTGRES_PASSWORD"], db["RUNTIME_PASSWORD"], env["AUTH_SECRET_KEY"],
                   env["CAPABILITY_SECRET_ENCRYPTION_KEY"], env["AUTH_SYSTEM_ADMIN_PASSWORD"]]
        if len(set(secrets)) != len(secrets) or any(len(value) < 24 for value in secrets):
            raise ValueError("Provide independent production secrets of at least 24 characters")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", db["RUNTIME_PASSWORD"]):
            raise ValueError("Use a URL-safe database password")
        if not services["monitor"]["environment"]["ALERT_WEBHOOK"].startswith("https://"):
            raise ValueError("Require an HTTPS alert webhook")
        if not re.fullmatch(r".+@sha256:[a-f0-9]{64}", services["api"]["image"]):
            raise ValueError("Pin RUNTIME_IMAGE to a registry digest")

    def run(self, *args, capture=False, stdin=None, timeout=180):
        result = subprocess.run([*self.args, *args], env=self.env, check=True, input=stdin,
                                stdout=subprocess.PIPE if capture else None, text=True, timeout=timeout)
        if capture:
            return result.stdout.strip()

    def offline(self):
        running = self.run("ps", "--services", "--status", "running", capture=True).splitlines()
        if set(running) - {"db", "fixture"}:
            raise RuntimeError("Stop all application services first")

    def bootstrap(self):
        self.offline()
        self.run("up", "-d", "--wait", "db")
        self.run("run", "--rm", "--no-deps", "-T", "api", "python", "check.py", "bootstrap")

    def migrate(self):
        self.bootstrap()
        self.run("run", "--rm", "--no-deps", "-T", "api", "python", "-m", "app.cluster", "migrate")

    def start(self):
        self.run("run", "--rm", "--no-deps", "-T", "api", "python", "check.py", "before-start")
        self.run("up", "-d", "--wait", "--wait-timeout", "100", "edge", "monitor", "scheduler", "worker")
        self.preflight()

    def preflight(self, limit=0):
        self.run("exec", "-T", "api", "python", "check.py", "preflight", "--limit", str(limit))
        for _ in range(12):
            try:
                self.run("exec", "-T", "api", "python", "-c",
                         "import httpx; c=httpx.Client(trust_env=False); "
                         "c.get('http://edge:8080/api/v1/health/ready').raise_for_status(); "
                         "c.get('http://monitor:9100/ready').raise_for_status(); "
                         "assert c.get('http://edge:8080/api/v1/internal/lifecycle/metrics').status_code==404",
                         timeout=20)
                return
            except subprocess.CalledProcessError:
                time.sleep(2)
        raise RuntimeError("Edge or monitor unhealthy")

    def gate(self, *args):
        output = self.run("exec", "-T", "api", "python", "-m", "app.cluster", "rollout", *args, capture=True)
        state = json.loads(output.splitlines()[-1])
        print(state, flush=True)
        return state

    def stop(self, reason):
        self.gate("--limit", "0", "--reason", reason)
        self.run("stop", "edge")
        deadline = time.monotonic() + 3600
        while self.gate()["inflight"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("Still draining. Inspect work before stopping services")
            time.sleep(5)
        self.run("stop", "monitor", "api", "scheduler", "worker")

    def snapshot(self, action, name):
        if action == "restore":
            self.bootstrap()
        if action != "verify":
            self.offline()
        self.run("run", "--rm", "--no-deps", "-T", "snapshot", action, name, timeout=7200)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--distributed", action="store_true")
    actions = parser.add_subparsers(dest="action", required=True)
    for command in ("migrate", "start", "preflight", "status"):
        actions.add_parser(command)
    for command in ("backup", "restore", "verify"):
        actions.add_parser(command).add_argument("name")
    for command in ("open", "close", "stop"):
        action = actions.add_parser(command)
        action.add_argument("--reason", required=True)
        if command == "open":
            action.add_argument("--limit", type=int, choices=[20, 100, 300, 500, 1000], required=True)
            action.add_argument("--rate", type=int, required=True)
            action.add_argument("--revision", type=int, required=True)
            action.add_argument("--allow", action="append", required=True)
    opts = parser.parse_args()
    stack = Stack(opts.project, env_file=opts.env_file, distributed=opts.distributed)
    if opts.action not in ("status", "stop", "close"):
        stack.validate_production()
    if opts.action in ("backup", "verify", "restore"):
        stack.snapshot(opts.action, opts.name)
    elif opts.action == "status":
        stack.gate()
    elif opts.action == "open":
        stack.preflight(opts.limit)
        tenants = [part for key in opts.allow for part in ("--allow", key)]
        stack.gate("--limit", str(opts.limit), "--rate", str(opts.rate), "--revision", str(opts.revision),
                   "--reason", opts.reason, *tenants)
    elif opts.action == "close":
        stack.gate("--limit", "0", "--reason", opts.reason)
    elif opts.action == "stop":
        stack.stop(opts.reason)
    else:
        getattr(stack, opts.action)()
