"""Release gates and alert boundaries, including process restarts and webhook outages."""
import importlib.util
import json
from pathlib import Path

import httpx
import pytest


def load(name):
    path = Path(__file__).resolve().parents[2] / "ops" / "cluster" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


monitor = load("monitor")
check = load("check")
release = load("release")


def test_compose_prefers_plugin_and_rejects_legacy(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(release.shutil, "which", lambda name: name)
    versions = {"docker": "v2.39.4-desktop.1", "docker-compose": "2.27.0"}
    monkeypatch.setattr(release.subprocess, "run", lambda cmd, **kw:
                        SimpleNamespace(returncode=0, stdout=versions[cmd[0]]))
    assert release.compose_command() == ["docker", "compose"]
    versions["docker"] = ""
    assert release.compose_command() == ["docker-compose"]
    versions["docker-compose"] = "1.25.0"
    with pytest.raises(RuntimeError):
        release.compose_command()


def test_platform_wheels_keep_identical_dependency_versions():
    root = Path(__file__).resolve().parents[2] / "ops" / "cluster"
    locks = []
    for arch in ("amd64", "arm64"):
        lines = (root / f"linux-{arch}.lock").read_text().splitlines()[1:]
        assert all(len(line.split("--hash=sha256:")[1]) == 64 for line in lines)
        locks.append([line.split()[0] for line in lines])
    assert locks[0] == locks[1]


def test_offline_images_require_local_pinned_platform(monkeypatch):
    image = "sha256:" + "f" * 64
    images = dict.fromkeys(("runtime", "db", "edge", "sandbox"), image)
    lock = {"arch": "arm64", "images": images}
    monkeypatch.setattr(release.subprocess, "check_output", lambda *a, **kw: image + " linux/arm64")
    assert release.local_images(lock) == images
    with pytest.raises(ValueError, match="platform"):
        release.local_images({**lock, "arch": "amd64"})
    images["edge"] = "nginx:latest"
    with pytest.raises(ValueError, match="immutable"):
        release.local_images(lock)


def test_observed_latency_thresholds():
    snapshot = {"counts": {}, "upper_bounds_ms": [200, 250, 1000, 5000, 30000, None],
                "histograms": {"ttft_ms": [1, 0, 0, 2, 1, 0], "shell_execution": [0, 0, 0, 0, 1, 2]}}
    series = monitor.series(snapshot)
    assert series["ttft_ms_samples"] == 4
    assert series["ttft_ms_slow"] == 1
    assert series["shell_execution_slow"] == 2


def sample(accepted=0, slow=0, failed=0):
    cluster = dict.fromkeys(monitor.GAUGES, 0)
    snapshot = {"counts": {}, "histograms": {"admission": [accepted, slow, 0, 0]},
                "upper_bounds_ms": [200, 250, 1000, None]}
    cluster.update(members=[{"member": "worker:one", "role": "worker",
                             "metrics": {**snapshot, "histograms": {}}}],
                   failed_5m=failed, completed_5m=999, max_inflight=20)
    return {**snapshot, "runs": {"cluster": cluster, "subscribers": 0}}


def test_alert_window_resets_and_thresholds():
    window = monitor.Window(1)
    assert not window.evaluate(sample(), 0)[1]
    assert not window.evaluate(sample(95, 5, 1), 5)[1]
    values, alerts = window.evaluate(sample(95, 6, 2), 10)
    assert alerts == {"admission_latency", "run_failures"}
    assert values["admission_samples_5m"] == 101
    values, alerts = window.evaluate(sample(1, 0), 310)
    assert not alerts and values["admission_samples_5m"] == 1
    missing = sample()
    missing["runs"]["cluster"]["members"] = []
    assert "worker_missing" in window.evaluate(missing, 320)[1]


def test_failed_webhook_retries_and_reports_recovery():
    events = []

    def handle(request):
        events.append(json.loads(request.content))
        return httpx.Response(503 if len(events) == 1 else 200)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        delivery = monitor.Delivery("https://fixture.invalid/alerts")
        assert not delivery.send(client, {"expired"}, 1)
        assert delivery.send(client, set(), 6)
        assert events[-1]["resolved"] == ["expired"]
        delivery.send(client, {"backlog"}, 10)
        delivery.send(client, {"backlog"}, 11)
        assert len(events) == 3
        delivery.send(client, set(), 20)
        assert events[-1]["resolved"] == ["backlog"]


def test_stage_requires_live_main_slots_and_failure_margin():
    worker = {"role": "worker", "metrics": {"main_slots": 112, "model_slots": 32}}
    check.validate_capacity([worker], 20, 16)
    with pytest.raises(ValueError):
        check.validate_capacity([worker], 300, 32)
    with pytest.raises(ValueError):
        check.validate_capacity([worker]*13, 1000, 500)
    with pytest.raises(ValueError, match="FAILURE_DOMAIN"):
        check.validate_capacity([worker]*14, 1000, 500)
    nodes = [dict(worker, metrics=dict(worker["metrics"], failure_domain=str(i))) for i in range(14)]
    check.validate_capacity(nodes, 1000, 500)
    nodes[-1]["metrics"]["failure_domain"] = "0"
    with pytest.raises(ValueError, match="Insufficient"):
        check.validate_capacity(nodes, 1000, 500)


def test_model_target_checks_provider_and_largest_worker_independently():
    workers = [{"role": "worker", "metrics": {"main_slots": 800, "model_slots": n, "failure_domain": str(i)}}
               for i, n in enumerate((600, 500, 500))]
    check.validate_capacity(workers, 1000, 1000, 1000)
    with pytest.raises(ValueError, match="only 999"):
        check.validate_capacity(workers, 1000, 999, 1000)
    workers[1]["metrics"]["model_slots"] = 499
    with pytest.raises(ValueError, match="only 999"):
        check.validate_capacity(workers, 1000, 2000, 1000)
    check.validate_capacity(workers[:1], 20, 20, 20)
    for invalid in (-1, 21):
        with pytest.raises(ValueError, match="target"):
            check.validate_capacity(workers, 20, 100, invalid)


def test_http_load_requires_producer_overlap_and_enforces_delivery_latency():
    fixture = load("fixture")
    assert fixture.overlap_seconds([1, 4], [6, 8], 2) == 2
    assert fixture.overlap_seconds([1, 4], [6], 2) == 0
    report = dict(failures={}, overlap_s=2, producer_overlap_s=1, max_gap_s=.8, delivery_p95_s=.25)
    fixture.check_load(report, 1, 800, 250)
    with pytest.raises(RuntimeError, match="simultaneous"):
        fixture.check_load(report, 2, 0, 0)
    with pytest.raises(RuntimeError, match="delivery"):
        fixture.check_load(report, 1, 0, 249)
    with pytest.raises(RuntimeError, match="max_gap"):
        fixture.check_load(report, 1, 799, 0)


def test_single_host_capacity_checks_headroom_without_fake_domains():
    members = [{"role": "worker", "metrics": dict(main_slots=715, model_slots=500, failure_domain="same")}] * 2
    check.validate_capacity(members, 1000, 0, 1000, "capacity")
    with pytest.raises(ValueError, match="Insufficient"):
        check.validate_capacity(members, 1000, 0)
    with pytest.raises(ValueError, match="Insufficient"):
        check.validate_capacity(members[:1], 1000, 0, policy="capacity")
    with pytest.raises(ValueError, match="only 16"):
        check.validate_capacity(members, 1000, 16, 17, "capacity")
    with pytest.raises(ValueError, match="CAPACITY_POLICY"):
        check.validate_capacity(members, 1000, 0, policy="typo")


def test_log_only_alerts_report_failure_and_recovery_without_network(capsys):
    delivery = monitor.Delivery("")
    assert delivery.send(None, {"worker_missing"}, 0)
    assert delivery.send(None, set(), 1)
    fired, resolved = map(json.loads, capsys.readouterr().out.splitlines())
    assert fired["firing"] == resolved["resolved"] == ["worker_missing"]


def test_provider_backpressure_respects_deadline_without_replay(monkeypatch):
    import asyncio
    from app.core.config import settings
    from app.services.llm_client import LlmClient

    monkeypatch.setattr(settings, "runtime_role", "worker")
    monkeypatch.setattr(settings, "max_concurrent_llm_requests_per_provider", 0)
    monkeypatch.setattr(settings, "llm_queue_timeout_seconds", 1)
    assert settings.local_model_slots == settings.max_concurrent_agent_runs
    llm = LlmClient()
    endpoint = "https://limited.invalid/model"
    response = httpx.Response(429, headers={"Retry-After": "15"}, request=httpx.Request("POST", endpoint))
    with pytest.raises(httpx.HTTPStatusError):
        llm._raise_for_status_with_detail(response)

    async def blocked():
        with pytest.raises(httpx.PoolTimeout, match="退避"):
            async with llm._connection(endpoint):
                pytest.fail("rate-limited request was sent")
    asyncio.run(blocked())


def test_hot_resize_keeps_tenants_and_never_closes_on_failure(monkeypatch):
    stack = release.Stack.__new__(release.Stack)
    before = dict(max_inflight=20, allowed=["platform:3", "user:2"], revision=7)
    writes = []

    def gate(*args):
        if args:
            writes.append(args)
        return before

    def unavailable(*args, **kwargs):
        raise RuntimeError("missing worker")

    monkeypatch.setattr(stack, "gate", gate)
    monkeypatch.setattr(stack, "preflight", unavailable)
    with pytest.raises(RuntimeError, match="missing worker"):
        stack.resize(100, 5, 7, "expand")
    with pytest.raises(ValueError, match="Stale"):
        stack.resize(100, 5, 6, "stale")
    assert not writes
    monkeypatch.setattr(stack, "preflight", lambda limit, slots, *, live: None)
    stack.resize(100, 5, 7, "expand")
    assert writes == [("--limit", "100", "--rate", "5", "--revision", "7", "--reason", "expand",
                       "--allow", "platform:3", "--allow", "user:2")]
    before["max_inflight"] = 0
    with pytest.raises(ValueError, match="closed"):
        stack.resize(20, 2, 7, "closed")
    assert len(writes) == 1


def test_monitor_advisories_do_not_mask_hard_failures():
    transient = {"run_failures", "queue_to_start_latency", "admission_latency"}
    assert monitor.monitor_ready(True, transient)
    assert not monitor.monitor_ready(False, set())
    for issue in ("worker_missing", "cluster_unavailable", "unresolved_effects", "unknown"):
        assert not monitor.monitor_ready(True, transient | {issue})


def test_storage_audit_fails_on_inaccessible_directory(tmp_path, monkeypatch):
    child = tmp_path / "unwritable"
    child.mkdir()
    check.audit_storage(tmp_path)
    monkeypatch.setattr(check.os, "access", lambda path, mode: Path(path) != child)
    with pytest.raises(ValueError, match="ownership"):
        check.audit_storage(tmp_path)


@pytest.mark.parametrize("counter", ["inflight", "pending_shell_jobs", "active_tool_leases"])
def test_stop_keeps_edge_until_drained(monkeypatch, counter):
    stack = release.Stack.__new__(release.Stack)
    idle = dict(revision=9, max_inflight=0, inflight=0, pending_shell_jobs=0, active_tool_leases=0)
    states = iter([idle, {**idle, counter: 1}, idle])
    calls = []
    monkeypatch.setattr(stack, "gate", lambda *args: next(states))
    monkeypatch.setattr(stack, "run", lambda *args: calls.append(args))
    monkeypatch.setattr(release.time, "sleep", lambda _: calls.append(("wait",)))
    stack.stop("upgrade")
    assert calls == [("wait",), ("stop", "edge"), ("stop", "monitor", "api", "scheduler", "worker")]


@pytest.mark.parametrize("change,error", [
    ({"inflight": 1}, TimeoutError),
    ({"max_inflight": 100}, RuntimeError),
    ({"revision": 10}, RuntimeError),
])
def test_stop_aborts_without_disconnecting_users(monkeypatch, change, error):
    stack = release.Stack.__new__(release.Stack)
    idle = dict(revision=9, max_inflight=0, inflight=0, pending_shell_jobs=0, active_tool_leases=0)
    states = iter([idle, {**idle, **change}])
    monkeypatch.setattr(stack, "gate", lambda *args: next(states))
    monkeypatch.setattr(stack, "run", lambda *args: pytest.fail("services stopped before drain"))
    with pytest.raises(error):
        stack.stop("upgrade", drain_timeout=0)


@pytest.mark.parametrize("failure", ["none", "check", "worker", "busy", "startup", "timeout", "reopen", "db"])
def test_refresh_preserves_admission_and_never_stops_edge(failure):
    from unittest.mock import Mock

    previous = Mock()
    previous.images = dict(runtime="old", db="db", edge="edge", sandbox="sandbox")
    previous.gate.return_value = dict(max_inflight=100, per_second=20, allowed=["platform:1", "platform:6"],
                                      revision=8)
    stack = release.Stack.__new__(release.Stack)
    stack.images = dict(previous.images, runtime="new")
    stack.run = Mock()
    stack.replace_runtime = Mock()
    stack.reopen = Mock()
    if failure == "db":
        stack.images["db"] = "other"
    if failure == "worker":
        stack.run.side_effect = RuntimeError("missing library")
    if failure == "busy":
        stack.run.side_effect = [None] * 4 + [RuntimeError("busy")]
    stack.verify_closed = Mock()
    if failure == "startup":
        stack.replace_runtime.side_effect = RuntimeError("unhealthy")
    if failure == "timeout":
        stack.replace_runtime.side_effect = release.subprocess.TimeoutExpired("up", 30)
    if failure == "reopen":
        stack.reopen.side_effect = RuntimeError("revision changed")
    if failure in {"none", "check"}:
        stack.refresh(previous, "update", check_only=failure == "check")
    else:
        with pytest.raises((RuntimeError, ValueError, release.subprocess.TimeoutExpired)):
            stack.refresh(previous, "update")
    assert all(call.args[0] == "run" for call in stack.run.call_args_list)
    assert stack.run.call_count == {"db": 0, "worker": 1, "check": 4}.get(failure, 5)
    previous.preflight.assert_not_called()
    assert previous.probe_endpoints.called == (failure != "db")
    if failure not in {"db", "worker"}:
        assert previous.run.call_count == 2
        assert stack.run.call_args_list[0].args[-3:] == ("resize", "--limit", "100")
        assert "signature(configure).bind" in stack.run.call_args_list[1].args[-1]
    rollback = failure in {"startup", "timeout"}
    assert stack.replace_runtime.called == (rollback or failure in {"none", "reopen"})
    assert previous.replace_runtime.called == rollback
    assert stack.verify_closed.called == rollback
    if rollback:
        stack.verify_closed.assert_called_once_with(9)
    assert previous.gate.call_count == (0 if failure == "db" else 1)
    assert stack.reopen.called == (failure in {"none", "reopen"})
    assert previous.reopen.called == rollback
    if failure == "none" or rollback:
        gate = previous.reopen if rollback else stack.reopen
        gate.assert_called_once_with(previous.gate.return_value, "update")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("failure", [None, "protocol", "cold-start"])
def test_refresh_legacy_peer_never_runs_new_control_commands(reverse, failure):
    from unittest.mock import Mock

    old, new = (release.Stack.__new__(release.Stack) for _ in range(2))
    for stack, image in ((old, "legacy"), (new, "modern")):
        stack.images = dict(runtime=image, db="db", edge="edge", sandbox="sandbox")
        stack.verify_running_images = Mock()
        stack.gate = Mock(return_value=dict(max_inflight=100, per_second=20, allowed=["platform:2"], revision=5))
        stack.replace_runtime = Mock()
        stack.reopen = Mock()
        stack.probe_endpoints = Mock()
        stack.run = Mock()
    target, running = (old, new) if reverse else (new, old)
    if failure == "protocol":
        new.run.side_effect = [None, RuntimeError("unsupported idle check")]
    if failure == "cold-start":
        old.run.side_effect = RuntimeError("missing docker-init")

    def switch():
        target.refresh(running, "deploy", controller="previous" if reverse else "candidate")

    if failure:
        with pytest.raises(RuntimeError, match="unsupported|missing"):
            switch()
        target.replace_runtime.assert_not_called()
        target.gate.assert_not_called()
        assert not any("reason=sys.argv" in str(c) for c in new.run.call_args_list)
    else:
        switch()
        target.replace_runtime.assert_called_once_with(100)
        assert "reason=sys.argv" in str(new.run.call_args_list[-1])
        assert new.run.call_args_list[-1].args[-2:] == ("5", "deploy")
        target.reopen.assert_called_once_with(running.gate.return_value, "deploy")
    running.gate.assert_called_once_with()
    assert all("resize" not in str(c) and "idle_only" not in str(c) for c in old.run.call_args_list)


@pytest.mark.parametrize("binary", [None, "docker"])
def test_cluster_collection_requires_confirmed_removal(monkeypatch, binary):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from app.services import workspace_runtime_service as runtime

    service = runtime.WorkspaceRuntimeService()
    record = {"container_name": "test-container", "metadata": {}}
    save = Mock()
    monkeypatch.setattr(runtime, "settings", SimpleNamespace(clustered=True))
    monkeypatch.setattr(runtime.store_service, "get_workspace_runtime", lambda _: record)
    monkeypatch.setattr(runtime.store_service, "upsert_workspace_runtime", save)
    monkeypatch.setattr(service, "_require_node", AsyncMock())
    monkeypatch.setattr(service, "_resolve_docker_binary", lambda: binary)
    process = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(None, b"daemon unavailable")))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(runtime.RuntimeBusyError, match="Docker"):
        asyncio.run(service._collect_locked("test", reason="test"))
    save.assert_not_called()


@pytest.mark.parametrize("value,expected", [(None, True), ("false", False)])
def test_runtime_init_compose_switch(monkeypatch, tmp_path, value, expected):
    import os
    import subprocess

    try:
        release.compose_command()
    except RuntimeError:
        pytest.skip("Requires Compose v2.20+ to render the configuration")
    monkeypatch.delenv("RUNTIME_INIT", raising=False)
    env = dict.fromkeys(("DB_PASSWORD", "AUTH_SECRET_KEY", "ADMIN_PASSWORD", "CAPABILITY_SECRET_ENCRYPTION_KEY",
                         "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "NODE_ID", "PG_ADMIN_PASSWORD",
                         "PUBLIC_URL", "SANDBOX_IMAGE", "RUNTIME_IMAGE"), "fixture")
    env.update(BACKUP_DIR=tmp_path.as_posix(), DOCKER_GID="999")
    if value is not None:
        env["RUNTIME_INIT"] = value
    cmd = [*release.compose_command(), "--env-file", os.devnull, "-p", "aether-render",
           "-f", str(release.HERE / "compose.yaml"), "-f", str(release.HERE / "production.yaml"),
           "config", "--format", "json"]
    services = json.loads(subprocess.check_output(cmd, env={**os.environ, **env}, text=True))["services"]
    for name in ("api", "worker", "scheduler", "monitor"):
        assert services[name].get("init", False) is expected
    assert services["monitor"]["stop_signal"] == "SIGINT"
    cmd = services["monitor"]["command"]
    assert cmd[:2] == ["python", "-c"]
    compile(cmd[2], "monitor-startup", "exec")
    assert "init" not in services["edge"] and "init" not in services["db"]


def test_refresh_replacement_bounds_monitor_only_and_requires_verified_services(monkeypatch):
    from unittest.mock import Mock

    stack = release.Stack.__new__(release.Stack)
    stack.images = dict(runtime="new", db="db", edge="edge")
    stack.seccomp = None
    roles = (*release.RUNTIME_ROLES, "db", "edge")
    stack.run = Mock(return_value="\n".join(roles))
    stack.probe_endpoints = Mock()
    stamp = "2026-01-01T00:00:00.123456789Z"
    lines = [f"{role} {stack.images.get(role, 'new')} true {stamp} null" for role in roles]
    monkeypatch.setattr(release.subprocess, "check_output", lambda *a, **kw: "\n".join(lines))
    stack.replace_runtime(100)
    calls = stack.run.call_args_list
    up = ("up", "-d", "--no-deps", "--pull", "never")
    assert {c.args for c in calls[:2]} == {("stop", "-t", "1", "monitor"), (*up, "api", "worker", "scheduler")}
    assert calls[2].args == (*up, "monitor")
    assert calls[3].args == ("ps", "-q", *roles)
    assert calls[4].args[-3:] == ("100", stamp, stamp)
    compile(calls[4].args[-4], "heartbeat-probe", "exec")
    assert release.PROBE_ENDPOINTS in calls[4].args[-4]
    lines[0] = lines[0].replace("null", '["no-new-privileges:true","seccomp={ }"]')
    with pytest.raises(RuntimeError, match="profile"):
        stack.verify_running_images()
    lines.pop(0)
    with pytest.raises(RuntimeError, match="Missing"):
        stack.verify_running_images()


@pytest.mark.parametrize("changed", [{}, {"revision": 10}, {"inflight": 1}, {"max_inflight": 1},
                                     {"pending_shell_jobs": 1}, {"active_tool_leases": 1}])
def test_rollback_requires_own_closed_gate(changed):
    from unittest.mock import Mock

    state = dict(revision=9, max_inflight=0, per_second=0, allowed=[], inflight=0, pending_shell_jobs=0,
                 active_tool_leases=0)
    stack = release.Stack.__new__(release.Stack)
    stack.run = Mock(return_value=json.dumps({**state, **changed}))
    if changed:
        with pytest.raises(RuntimeError, match="changed or busy"):
            stack.verify_closed(9)
    else:
        stack.verify_closed(9)
    assert stack.run.call_args.args[:5] == ("run", "--rm", "--no-deps", "-T", "api")


def test_runtime_profile_applies_to_pinned_applications_only(monkeypatch, tmp_path):
    profile = tmp_path / "site.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ALLOW","syscalls":[]}', encoding="utf-8")
    with pytest.raises(ValueError, match="restrictive"):
        release.runtime_profile(profile)
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO","syscalls":[]}', encoding="utf-8")
    try:
        release.compose_command()
    except RuntimeError:
        pytest.skip("Requires Compose v2.20+ to render the configuration")
    lock = tmp_path / "lock.json"
    lock.write_text("{}", encoding="utf-8")
    for key in ("DB_PASSWORD", "AUTH_SECRET_KEY", "ADMIN_PASSWORD", "CAPABILITY_SECRET_ENCRYPTION_KEY",
                "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "NODE_ID", "PG_ADMIN_PASSWORD", "PUBLIC_URL"):
        monkeypatch.setenv(key, "fixture")
    monkeypatch.setenv("BACKUP_DIR", tmp_path.as_posix())
    monkeypatch.setenv("DOCKER_GID", "999")
    monkeypatch.setenv("RUNTIME_INIT", "false")
    images = dict.fromkeys(("runtime", "db", "edge", "sandbox"), "sha256:" + "a" * 64)
    monkeypatch.setattr(release, "local_images", lambda _: images)
    env_file = tmp_path / "empty.env"
    env_file.touch()
    stack = release.Stack("aether-profile", image_lock=lock, env_file=env_file, runtime_seccomp=profile)
    try:
        cfg = json.loads(stack.run("--profile", "ops", "config", "--format", "json", capture=True))
        for name, svc in cfg["services"].items():
            opts = svc.get("security_opt", [])
            assert any(opt.startswith("seccomp=") for opt in opts) == (name in release.RUNTIME_ROLES)
            if name in release.RUNTIME_ROLES:
                assert "no-new-privileges:true" in opts
                assert not svc.get("init", False)
    finally:
        stack._overlay.cleanup()


@pytest.mark.parametrize("conflict", [False, True])
def test_reopen_checks_original_policy_and_revision(monkeypatch, conflict):
    import io
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    stack = release.Stack.__new__(release.Stack)
    stack.run = Mock()
    state = dict(revision=7, max_inflight=100, per_second=20, allowed=["platform:1", "user:3"])
    stack.reopen(state, "refresh")
    args, kwargs = stack.run.call_args
    assert args[:5] == ("exec", "-T", "api", "python", "-c")
    validate, schema, configure = Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, "app.services.runtime_guard", SimpleNamespace(validate_cluster=validate))
    monkeypatch.setitem(sys.modules, "app.cluster.database", SimpleNamespace(schema=schema))
    monkeypatch.setitem(sys.modules, "app.cluster.rollout",
                        SimpleNamespace(configure=configure, status=lambda: dict(state, revision=10 if conflict else 9)))
    monkeypatch.setattr(sys, "stdin", io.StringIO(kwargs["stdin"]))
    if conflict:
        with pytest.raises(RuntimeError, match="Check current admission"):
            exec(args[5], {})
    else:
        exec(args[5], {})
    validate.assert_called_once()
    schema.assert_called_once()
    configure.assert_called_once_with(limit=100, rate=20, tenants=state["allowed"], revision=8, reason="refresh")
