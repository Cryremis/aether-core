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
    check.validate_capacity([worker]*14, 1000, 500)
