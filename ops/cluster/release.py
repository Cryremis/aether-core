"""Explicit operations for a single, dedicated Compose canary stack."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def compose_command():
    for command in (["docker", "compose"], ["docker-compose"]):
        if not shutil.which(command[0]):
            continue
        version = subprocess.run([*command, "version", "--short"], capture_output=True, text=True, timeout=15)
        match = re.match(r"v?(\d+)\.(\d+)", version.stdout.strip())
        if not version.returncode and match and tuple(map(int, match.groups())) >= (2, 20):
            return command
    raise RuntimeError("Install Docker Compose v2.20+ as a plugin or standalone executable")


def local_images(lock):
    """Use only immutable IDs from a trusted offline manifest, never arbitrary Compose fragments."""
    images = lock["images"]
    if set(images) != {"runtime", "db", "edge", "sandbox"} or lock["arch"] not in ("amd64", "arm64"):
        raise ValueError("Invalid offline image set")
    resolved = {}
    for role, identity in images.items():
        for image in dict.fromkeys((identity, lock.get("configs", {}).get(role, identity))):
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise ValueError("Expected immutable image IDs")
            try:
                actual = subprocess.check_output(["docker", "image", "inspect", "--format",
                                                  "{{.Id}} {{.Os}}/{{.Architecture}}", image],
                                                 text=True, stderr=subprocess.PIPE)
            except subprocess.CalledProcessError:
                continue
            if actual.strip() == f"{image} linux/{lock['arch']}":
                resolved[role] = image
                break
        else:
            raise ValueError("Local image identity or platform mismatch")
    return resolved


PROBE_ENDPOINTS = """
import time, httpx
end = time.monotonic() + 20
with httpx.Client(trust_env=False, timeout=2) as c:
    while True:
        try:
            c.get('http://edge:8080/api/v1/health/ready').raise_for_status()
            c.get('http://monitor:9100/ready').raise_for_status()
            if c.get('http://edge:8080/api/v1/internal/lifecycle/metrics').status_code != 404:
                raise RuntimeError("Internal metrics must not be exposed")
            break
        except httpx.HTTPError:
            if time.monotonic() >= end:
                raise
            time.sleep(.2)
"""

RUNTIME_ROLES = ("api", "worker", "scheduler", "monitor")


def runtime_profile(path):
    # 只复用管理员提供的过滤策略，绝不传递 unconfined 或任意 Compose 片段。
    profile = path.resolve(strict=True)
    rules = json.loads(profile.read_text(encoding="utf-8"))
    if not isinstance(rules, dict) or rules.get("defaultAction") not in {
        "SCMP_ACT_ERRNO", "SCMP_ACT_KILL", "SCMP_ACT_KILL_THREAD", "SCMP_ACT_KILL_PROCESS", "SCMP_ACT_TRAP"
    } or not isinstance(rules.get("syscalls"), list):
        raise ValueError("Expected a restrictive Docker seccomp JSON profile")
    return str(profile)


class Stack:
    def __init__(self, project, *, env_file=None, test_env=None, distributed=False, image_lock=None,
                 runtime_seccomp=None):
        if not re.fullmatch(r"aether-[a-z0-9-]+", project):
            raise ValueError("Use a dedicated aether-... project")
        self.env = {**os.environ, **(test_env or {})}
        self.images = None
        self.seccomp = runtime_profile(runtime_seccomp) if runtime_seccomp else None
        if self.seccomp and (not image_lock or test_env is not None):
            raise ValueError("A site profile requires pinned production images")
        self.args = [*compose_command(), "-p", project, "-f", str(HERE/"compose.yaml")]
        if test_env is not None:
            self.args += ["-f", str(HERE/"isolated.yaml"), "--env-file", os.devnull]
        else:
            self.args += ["-f", str(HERE/"production.yaml"), "--env-file", str(env_file.resolve(strict=True))]
            if distributed:
                self.args += ["-f", str(HERE/"distributed.yaml")]
            if image_lock:
                self.images = local_images(json.loads(image_lock.read_text(encoding="utf-8")))
                self.env.update(RUNTIME_IMAGE=self.images["runtime"], SANDBOX_IMAGE=self.images["sandbox"])
                self._overlay = tempfile.TemporaryDirectory(prefix="aether-offline-")
                overlay = Path(self._overlay.name) / "images.json"
                roles = dict(api="runtime", worker="runtime", scheduler="runtime", monitor="runtime",
                             edge="edge", db="db", snapshot="db")
                services = {name: {"image": self.images[key], "pull_policy": "never"}
                            for name, key in roles.items()}
                if self.seccomp:
                    for name in RUNTIME_ROLES:
                        services[name]["security_opt"] = ["seccomp=" + self.seccomp]
                overlay.write_text(json.dumps({"services": services}), encoding="utf-8")
                self.args += ["-f", str(overlay)]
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
        webhook = services["monitor"]["environment"].get("ALERT_WEBHOOK", "")
        if webhook and not webhook.startswith("https://"):
            raise ValueError("Require an HTTPS alert webhook")
        if self.images:
            if services["api"]["image"] != self.images["runtime"]:
                raise ValueError("Runtime image does not match offline manifest")
        elif not re.fullmatch(r".+@sha256:[a-f0-9]{64}", services["api"]["image"]):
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

    def preflight(self, limit=0, min_model_slots=0, *, live=False):
        extra = ["--min-model-slots", str(min_model_slots)] if min_model_slots else []
        self.run("exec", "-T", "api", "python", "check.py", "resize" if live else "preflight", "--limit", str(limit), *extra)
        self.probe_endpoints()

    def probe_endpoints(self):
        # 在单个容器进程内等待入口和监控就绪，避免每轮都启动 Compose 和 Python。
        self.run("exec", "-T", "api", "python", "-c", PROBE_ENDPOINTS, timeout=30)

    def gate(self, *args):
        output = self.run("exec", "-T", "api", "python", "-m", "app.cluster", "rollout", *args, capture=True)
        state = json.loads(output.splitlines()[-1])
        print(state, flush=True)
        return state

    def resize(self, limit, rate, revision, reason, min_model_slots=0):
        # 只调整容量。并发 close 或其他操作改变 revision 时，数据库会拒绝本次更新。
        state = self.gate()
        if not state["max_inflight"] or not state["allowed"]:
            raise ValueError("Admission closed. Use open after a full preflight")
        if state["revision"] != revision:
            raise ValueError("Stale revision, check rollout status")
        self.preflight(limit, min_model_slots, live=True)
        tenants = [part for key in state["allowed"] for part in ("--allow", key)]
        return self.gate("--limit", str(limit), "--rate", str(rate), "--revision", str(revision),
                         "--reason", reason, *tenants)

    def verify_running_images(self, *, before=False):
        roles = (*RUNTIME_ROLES, "db", "edge")
        ids = self.run("ps", "-q", *roles, capture=True, timeout=10).splitlines()
        if not ids:
            raise RuntimeError("No running services")
        # 同一台主机上 Docker 与数据库共享时钟。只认可新进程启动后写入的心跳。
        template = ('{{index .Config.Labels "com.docker.compose.service"}} {{.Image}} {{.State.Running}} '
                    '{{.State.StartedAt}} {{json .HostConfig.SecurityOpt}}')
        rows = subprocess.check_output(["docker", "inspect", "--format", template, *ids],
                                       text=True, timeout=10).splitlines()
        found, starts = set(), []
        for row in rows:
            role, image, running, stamp, security = row.split(" ", 4)
            if (role not in roles or image != self.images.get(role, self.images["runtime"])
                    or running != "true" or (role != "worker" and role in found)):
                raise RuntimeError(f"Unexpected live image or state for {role}")
            if role in RUNTIME_ROLES:
                custom = any(v.startswith(("seccomp=", "seccomp:")) for v in json.loads(security) or [])
                if (custom and not self.seccomp) or (not before and self.seccomp and not custom):
                    raise RuntimeError("Preserve the active site profile via --runtime-seccomp")
            if role in ("worker", "scheduler"):
                starts.append(stamp)
            found.add(role)
        if len(rows) != len(ids) or found != set(roles):
            raise RuntimeError("Missing running services")
        return starts

    def replace_runtime(self, limit):
        # 旧 monitor 的 PID 1 可能忽略 TERM。仅限制这个无业务任务的进程，其他角色仍正常退出。
        started = time.monotonic()
        # 两个操作没有共同的目标容器。异常路径也必须等两个客户端都退出才能开始回退。
        up = ("up", "-d", "--no-deps", "--pull", "never")
        with ThreadPoolExecutor(max_workers=1) as pool:
            monitor = pool.submit(self.run, "stop", "-t", "1", "monitor", timeout=8)
            self.run(*up, "api", "worker", "scheduler", timeout=30)
            monitor.result()
        print(f"Application up: {time.monotonic() - started:.2f}s", flush=True)
        self.run(*up, "monitor", timeout=15)
        print(f"Runtime up: {time.monotonic() - started:.2f}s", flush=True)
        starts = self.verify_running_images()
        self.run("exec", "-T", "api", "python", "-c", """
import os, sys, time
from datetime import datetime
from app.cluster.database import transaction
from check import check
start = max(datetime.fromisoformat(t.replace("Z", "+00:00")) for t in sys.argv[2:])
for _ in range(60):
    with transaction() as tx:
        roles = [row[0] for row in tx.execute('SELECT role FROM runtime_members WHERE last_seen>=?', (start,))]
    if roles.count('worker') == int(os.environ['EXPECTED_WORKERS']) and roles.count('scheduler') == 1:
        break
    time.sleep(.2)
else:
    raise RuntimeError('Missing fresh runtime heartbeats')
check("preflight", int(sys.argv[1]))
""" + PROBE_ENDPOINTS, str(limit), *starts, timeout=40)
        print(f"Runtime ready: {time.monotonic() - started:.2f}s", flush=True)

    def reopen(self, state, reason):
        # 独立于探测，命令发出后若结果未知，绝不触发反向替换。
        # 仅导入开闸所需的模块，仍走正式 validate_cluster / schema / configure。
        payload = dict(limit=state["max_inflight"], rate=state["per_second"], tenants=state["allowed"],
                       revision=state["revision"] + 1, reason=reason)
        self.run("exec", "-T", "api", "python", "-c", """
import json, sys
from app.cluster.database import schema
from app.cluster.rollout import configure, status
from app.services.runtime_guard import validate_cluster
validate_cluster()
schema()
args = json.load(sys.stdin)
configure(**args)
result = status()
if (result["revision"] != args["revision"] + 1 or result["max_inflight"] != args["limit"]
        or result["per_second"] != args["rate"] or sorted(result["allowed"]) != sorted(args["tenants"])):
    raise RuntimeError("Check current admission before further action")
print(json.dumps(result))
""", stdin=json.dumps(payload), timeout=20)

    def verify_closed(self, revision):
        # API 容器可能处于 created 状态。通过独立容器确认本次关闸仍有效，避免覆盖并发操作。
        raw = self.run("run", "--rm", "--no-deps", "-T", "api", "python", "-c",
                       "import json; from app.cluster.rollout import status; print(json.dumps(status()))",
                       capture=True, timeout=20)
        state = json.loads(raw.splitlines()[-1])
        if (state["revision"] != revision or state["allowed"] or any(state[key] for key in
                ("max_inflight", "per_second", "inflight", "pending_shell_jobs", "active_tool_leases"))):
            raise RuntimeError("Admission changed or busy, refusing automatic rollback")

    def refresh(self, previous, reason, *, check_only=False, controller="candidate"):
        if controller not in {"candidate", "previous"}:
            raise ValueError("Unknown refresh controller")
        if not self.images or not previous.images or self.images["runtime"] == previous.images["runtime"]:
            raise ValueError("Provide distinct pinned runtime images")
        if any(self.images[k] != previous.images[k] for k in ("db", "edge", "sandbox")):
            raise ValueError("Refresh only supports application updates")
        previous.verify_running_images(before=True)
        state = previous.gate()
        limit = state["max_inflight"]
        if not limit or not state["allowed"]:
            raise ValueError("Expected live admission")
        # 在线检查和原子关闸均由支持协议的锁定镜像执行。逆向回退时仍使用新版控制逻辑。
        control = self if controller == "candidate" else previous
        previous.probe_endpoints()
        probe = ("run", "--rm", "--no-deps", "-T")
        control.run(*probe, "api", "python", "check.py", "resize", "--limit", str(limit))
        control.run(*probe, "api", "python", "-c",
                    "from inspect import signature; from app.cluster.rollout import configure; "
                    "signature(configure).bind(limit=0,rate=0,tenants=[],revision=1,reason='probe',idle_only=True)")
        # 两个镜像都必须能在本次 Compose 配置下冷启动，含回退所需的旧镜像。
        for stack in (self, previous):
            stack.run(*probe, "worker", "python", "check.py", "worker")
            stack.run(*probe, "api", "python", "-c",
                      "import app.main; from app.cluster.database import schema; schema()")
        if check_only:
            return
        revision = state["revision"]
        # 新镜像在同一数据库事务内验空并关闭准入，旧版本无需预装新命令。
        start = time.monotonic()
        control.run(*probe, "api", "python", "-c",
                    "import sys; from app.cluster.rollout import configure; "
                    "configure(limit=0, rate=0, tenants=[], revision=int(sys.argv[1]), "
                    "reason=sys.argv[2], idle_only=True)", str(revision), reason)
        try:
            self.replace_runtime(limit)
        except (subprocess.SubprocessError, OSError, RuntimeError, ValueError):
            control.verify_closed(revision + 1)
            print("Candidate failed, restoring previous runtime", flush=True)
            previous.replace_runtime(limit)
            previous.reopen(state, reason)
            raise
        # 开闸结果未知时不能回滚容器，避免打断已经开始的新任务。
        self.reopen(state, reason)
        print(f"Refresh including gate transaction: {time.monotonic() - start:.2f}s", flush=True)


    def stop(self, reason, *, drain_timeout=3600):
        # 排空时仍需保留宿主回调、事件流、查询及取消入口。
        if drain_timeout < 0:
            raise ValueError("Drain timeout must be nonnegative")
        start = time.monotonic()
        closed = self.gate("--limit", "0", "--reason", reason)
        revision = closed["revision"]
        counters = ("inflight", "pending_shell_jobs", "active_tool_leases")
        while True:
            status = self.gate()
            if status["max_inflight"] != 0 or status["revision"] != revision:
                raise RuntimeError("Admission changed during drain. No services stopped")
            if all(status[key] == 0 for key in counters):
                break
            remaining = start + drain_timeout - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Still draining. Admission closed, services still running")
            time.sleep(min(5, remaining))
        print(f"Drained in {time.monotonic() - start:.1f}s. Stopping edge", flush=True)
        self.run("stop", "edge")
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
    parser.add_argument("--image-lock", type=Path, help="Trusted offline images.json, after docker load")
    parser.add_argument("--runtime-seccomp", type=Path, help="Existing restrictive site profile for pinned images")
    actions = parser.add_subparsers(dest="action", required=True)
    for command in ("migrate", "start", "preflight", "status"):
        actions.add_parser(command)
    refresh = actions.add_parser("refresh")
    refresh.add_argument("--previous-lock", required=True, type=Path)
    refresh.add_argument("--reason", required=True)
    refresh.add_argument("--check-only", action="store_true")
    refresh.add_argument("--controller", choices=("candidate", "previous"), default="candidate",
                         help="Pinned image providing live checks and idle close. Use previous for legacy rollback")
    for command in ("backup", "restore", "verify"):
        actions.add_parser(command).add_argument("name")
    for command in ("open", "resize", "close", "stop"):
        action = actions.add_parser(command)
        action.add_argument("--reason", required=True)
        if command == "stop":
            action.add_argument("--drain-timeout", type=int, default=3600,
                                help="Seconds to wait before aborting stop with services still running")
        if command in ("open", "resize"):
            action.add_argument("--limit", type=int, choices=[20, 100, 300, 500, 1000], required=True)
            action.add_argument("--rate", type=int, required=True)
            action.add_argument("--min-model-slots", type=int, default=0,
                                help="Required concurrent requests to a single model upstream")
            action.add_argument("--revision", type=int, required=True)
            if command == "open":
                action.add_argument("--allow", action="append", required=True)
    opts = parser.parse_args()
    # 紧急关流只依赖在线 API，不能要求所有离线镜像仍在本机。
    control = opts.action in ("status", "close", "stop")
    stack = Stack(opts.project, env_file=opts.env_file, distributed=opts.distributed,
                  image_lock=None if control else opts.image_lock,
                  runtime_seccomp=None if control else opts.runtime_seccomp)
    if opts.action not in ("status", "stop", "close"):
        stack.validate_production()
    if opts.action in ("backup", "verify", "restore"):
        stack.snapshot(opts.action, opts.name)
    elif opts.action == "status":
        stack.gate()
    elif opts.action == "refresh":
        if opts.distributed or not opts.image_lock:
            parser.error("Refresh requires a single host and --image-lock")
        previous = Stack(opts.project, env_file=opts.env_file, image_lock=opts.previous_lock,
                         runtime_seccomp=opts.runtime_seccomp)
        previous.validate_production()
        stack.refresh(previous, opts.reason, check_only=opts.check_only, controller=opts.controller)
    elif opts.action == "resize":
        stack.resize(opts.limit, opts.rate, opts.revision, opts.reason, opts.min_model_slots)
    elif opts.action == "open":
        stack.preflight(opts.limit, opts.min_model_slots)
        tenants = [part for key in opts.allow for part in ("--allow", key)]
        stack.gate("--limit", str(opts.limit), "--rate", str(opts.rate), "--revision", str(opts.revision),
                   "--reason", opts.reason, *tenants)
    elif opts.action == "close":
        stack.gate("--limit", "0", "--reason", opts.reason)
    elif opts.action == "stop":
        stack.stop(opts.reason, drain_timeout=opts.drain_timeout)
    else:
        getattr(stack, opts.action)()
