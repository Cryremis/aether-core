"""Private canary exporter and alert delivery. No prompts, identifiers or secrets in payloads."""
import json
import os
import threading
import time
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

LIMITS = {"admission": (200, .05), "queue_to_start": (1000, .05), "event_durable": (250, .01)}
OBSERVE = {"ttft_ms": 5000, "llm_e2e_ms": 30000, "queue_db_overhead_ms": 1000,
           "shell_execution": 30000, "tool_execution": 5000, "provider_queue": 1000,
           "claim_to_model": 5000, "io_queue": 1000, "io_execution": 1000}
COUNTERS = ("leases_lost", "heartbeat_errors", "provider_rejected", "quota_settle_errors",
            "cluster_admission_rejected", "admission_rejected", "slow_subscriber_disconnects",
            "claim_restore_errors", "local_provider_rejected", "upstream_429")
GAUGES = ("admitting", "queued", "leased", "executing", "expired", "oldest_s", "unresolved_effects",
          "max_inflight", "per_second", "revision", "completed_5m", "failed_5m")


def series(snapshot):
    values = Counter({k: snapshot["counts"].get(k, 0) for k in COUNTERS})
    for key, (limit, _) in LIMITS.items():
        counts = snapshot["histograms"].get(key, [])
        bounds = snapshot["upper_bounds_ms"]
        values[key + "_samples"] = sum(counts)
        values[key + "_slow"] = sum(counts[bounds.index(limit)+1:])
    for key, threshold in OBSERVE.items():
        counts = snapshot["histograms"].get(key, [])
        if counts and threshold in snapshot["upper_bounds_ms"]:
            values[key + "_samples"] = sum(counts)
            values[key + "_slow"] = sum(counts[snapshot["upper_bounds_ms"].index(threshold)+1:])
    return values


class Window:
    def __init__(self, workers):
        self.workers = workers
        self.last = {}
        self.samples = deque()

    def evaluate(self, data, now):
        cluster = data["runs"]["cluster"]
        gauges = {k: cluster[k] or 0 for k in GAUGES}
        gauges["workers"] = sum(m["role"] == "worker" for m in cluster["members"])
        gauges["subscribers"] = data["runs"]["subscribers"]
        current = {"api": series(data)}
        for member in cluster["members"]:
            current[member["member"]] = series(member["metrics"])
        delta = Counter()
        for name, counters in current.items():
            if name in self.last:
                for key, value in counters.items():
                    old = self.last[name][key]
                    delta[key] += value-old if value >= old else value
        self.last = current
        self.samples.append((now, delta))
        while self.samples[0][0] <= now-300:
            self.samples.popleft()
        totals = Counter()
        for _, sample in self.samples:
            totals.update(sample)
        alerts = set()
        if gauges["workers"] < self.workers:
            alerts.add("worker_missing")
        if gauges["oldest_s"] > 5:
            alerts.add("backlog")
        for key in ("expired", "unresolved_effects", "leases_lost", "heartbeat_errors",
                    "claim_restore_errors", "quota_settle_errors", "provider_rejected", "local_provider_rejected", "upstream_429"):
            if gauges.get(key) or totals[key]:
                alerts.add(key)
        for key, (_, fraction) in LIMITS.items():
            if totals[key+"_slow"] > totals[key+"_samples"] * fraction:
                alerts.add(key+"_latency")
        failed = gauges["failed_5m"]
        if failed * 1000 > failed + gauges["completed_5m"]:
            alerts.add("run_failures")
        rejected = totals["cluster_admission_rejected"] + totals["admission_rejected"]
        if gauges["max_inflight"] and rejected * 1000 > rejected + totals["admission_samples"]:
            alerts.add("admission_rejections")
        gauges.update({key+"_5m": value for key, value in totals.items()})
        return gauges, alerts


class Delivery:
    def __init__(self, url):
        self.url = url
        self.sent = set()
        self.last = 0
        self.pending = set()

    def send(self, client, alerts, now):
        if not self.pending and alerts == self.sent and (not alerts or now-self.last < 900):
            return True
        event = {"service": "aethercore", "firing": sorted(alerts),
                 "resolved": sorted((self.sent | self.pending)-alerts)}
        print(json.dumps(event), flush=True)
        if self.url:
            try:
                client.post(self.url, json=event).raise_for_status()
            except httpx.HTTPError:
                self.pending.update(alerts)
                print("Alert delivery failed. Retrying on next sample.", flush=True)
                return False
        self.pending.clear()
        self.sent = alerts.copy()
        self.last = now
        return True


# 只将明确的历史窗口指标降为提示。未知故障、失联和未决副作用仍阻止发布。
ADVISORY = {"run_failures", "admission_rejections", "admission_latency",
            "queue_to_start_latency", "event_durable_latency"}


def monitor_ready(fresh, alerts):
    return bool(fresh) and not (alerts - ADVISORY)


class Exporter(BaseHTTPRequestHandler):
    state = (0, {}, set())

    def log_message(self, *_):
        pass

    def do_GET(self):
        stamp, values, alerts = Exporter.state
        fresh = time.monotonic()-stamp < 30 and bool(stamp)
        if self.path == "/metrics":
            body = "".join(f"aethercore_{k} {v}\n" for k, v in values.items())
            body += f"aethercore_monitor_fresh {int(fresh)}\n"
            body += "".join(f'aethercore_alert{{rule="{k}"}} 1\n' for k in sorted(alerts))
        elif self.path == "/ready" and monitor_ready(fresh, alerts):
            body = "ok\n"
        else:
            self.send_error(503 if self.path == "/ready" else 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body.encode())


def main():
    url = os.getenv("ALERT_WEBHOOK", "")
    if not url:
        print("Alerts logged locally only. No external webhook configured.", flush=True)
    if url and not url.startswith("https://") and not (
        os.getenv("ISOLATED_TEST") == "1" and url == "http://fixture:8000/alerts"
    ):
        raise ValueError("Expected HTTPS alert webhook")
    window = Window(int(os.environ["EXPECTED_WORKERS"]))
    delivery = Delivery(url)
    server = ThreadingHTTPServer(("0.0.0.0", 9100), Exporter)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://api:8100/api/v1/"
    with httpx.Client(timeout=4, trust_env=False) as client:
        while True:
            now = time.monotonic()
            values, alerts = {}, set()
            try:
                token = json.loads(Path("/control/api.json").read_text())["token"]
                response = client.get(base+"internal/lifecycle/metrics", headers={"X-Aethercore-Control": token})
                values, alerts = window.evaluate(response.raise_for_status().json(), now)
                client.get(base+"health/ready").raise_for_status()
            except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
                alerts.add("cluster_unavailable")
            if not delivery.send(client, alerts, now):
                alerts.add("delivery_failed")
            Exporter.state = (now, values, alerts)
            time.sleep(5)


if __name__ == "__main__":
    main()
