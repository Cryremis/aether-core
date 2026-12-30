"""Offline model and alert receiver for verify.py only."""
import asyncio
import json
import math
import os
import time
from collections import Counter

import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

app = FastAPI()
alerts = []
FRAMES = int(os.environ.get("FIXTURE_FRAMES", 0))
INTERVAL = float(os.environ.get("FIXTURE_INTERVAL", .1))


@app.post("/alerts")
def receive(payload: dict):
    alerts.append(payload)
    return {"ok": True}


@app.get("/alerts")
def history():
    return alerts


@app.post("/v1/chat/completions")
async def completions(payload: dict):
    messages = payload.get("messages", [])
    invoke = FRAMES and any(m.get("role") == "user" and "fixture-tool" in str(m.get("content"))
                            for m in messages) and not any(m.get("role") == "tool" for m in messages)

    async def stream():
        if invoke:
            call = {"index": 0, "id": "call_fixture_list", "type": "function",
                    "function": {"name": "list", "arguments": "{}"}}
            for delta, reason in (({"tool_calls": [call]}, None), ({}, "tool_calls")):
                frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                yield f"data: {json.dumps(frame)}\n\n"
        elif FRAMES:
            start = time.monotonic()
            for seq in range(FRAMES):
                # 使用固定计划时间，慢消费者不会把每次延迟累加到后续帧。
                due = start + (seq + 1) * INTERVAL
                await asyncio.sleep(max(0, due - time.monotonic()))
                content = f"{seq}:{due:.6f}:{time.monotonic():.6f};"
                frame = {"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}
                yield f"data: {json.dumps(frame)}\n\n"
        else:
            await asyncio.sleep(.6)
        for delta in ([] if invoke else [{}] if FRAMES else [{"content": "fixture-ok"}, {}]):
            frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": None if delta else "stop"}]}
            yield f"data: {json.dumps(frame)}\n\n"
        yield 'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":4}}\n\ndata: [DONE]\n\n'
    return StreamingResponse(stream(), media_type="text/event-stream")


def p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1] if values else None


def overlap_seconds(first, last, count):
    if len(first) != count or len(last) != count:
        return 0
    return max(0, min(last) - max(first))


def check_load(report, hold, max_gap_ms, max_delivery_ms):
    if report["failures"] or min(report["overlap_s"], report["producer_overlap_s"]) < hold:
        raise RuntimeError("HTTP streams incomplete or insufficient simultaneous production and receipt")
    for metric, limit in (("max_gap_s", max_gap_ms), ("delivery_p95_s", max_delivery_ms)):
        if limit and (report[metric] is None or report[metric] * 1000 > limit):
            raise RuntimeError(f"{metric} exceeds {limit} ms")


async def load(password, count, rate, hold, max_gap_ms, tool_every=0, max_delivery_ms=0):
    # 客户端和模拟上游位于同一个 fixture 容器，共用单调时钟。
    first, last, duration, ttft, gaps = [], [], [], [], []
    sent_first, sent_last = [], []
    lag, transit, failures = [], [], Counter()
    async with httpx.AsyncClient(base_url="http://edge:8080/api/v1/", timeout=90, trust_env=False,
                                 limits=httpx.Limits(max_connections=count + 10)) as client:
        login = await client.post("auth/login/password", json={"username": "admin", "password": password})
        client.headers["Authorization"] = "Bearer " + login.raise_for_status().json()["access_token"]

        async def bootstrap(i):
            await asyncio.sleep(i / 60)
            response = await client.post("agent/sessions/bootstrap")
            return response.raise_for_status().json()["data"]["session_id"]

        sessions = await asyncio.gather(*(bootstrap(i) for i in range(count)))
        if len(set(sessions)) != count:
            raise RuntimeError("Session reuse during bootstrap")
        print(f"Prepared {count} authenticated sessions", flush=True)
        start = time.monotonic()

        async def consume(index, session):
            if rate:
                await asyncio.sleep(max(0, start + index / rate - time.monotonic()))
            before = time.monotonic()
            cursor = received = ends = tools = 0
            with_tool = bool(tool_every and index % tool_every == 0)
            request = {"message": "fixture-tool" if with_tool else "hello", "session_id": session}
            previous = None
            worst = 0
            async with client.stream("POST", "agent/chat", json=request) as s:
                s.raise_for_status()
                async for line in s.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    if event["session_id"] != session or event["type"] in ("error", "aborted", "replay_expired"):
                        raise ValueError("Invalid stream")
                    if event.get("seq") is not None:
                        if event["seq"] != cursor + 1 or ends:
                            raise ValueError("Cursor gap")
                        cursor += 1
                    ends += event["type"] == "completed"
                    if event["type"] == "tool_finished":
                        if event["payload"]["result"]["status"] != "success":
                            raise ValueError("Tool failed")
                        tools += 1
                    if event["type"] != "content_delta":
                        continue
                    now = time.monotonic()
                    seq, due, sent = event["payload"]["delta"].removesuffix(";").split(":")
                    if int(seq) != received:
                        raise ValueError("Invalid content order")
                    if previous is None:
                        sent_first.append(float(sent))
                        first.append(now)
                        ttft.append(now - before)
                    else:
                        worst = max(worst, now - previous)
                    previous = now
                    received += 1
                    lag.append(float(sent) - float(due))
                    transit.append(now - float(sent))
            if ends != 1 or received != FRAMES or tools != int(with_tool):
                raise ValueError("Incomplete stream")
            sent_last.append(float(sent))
            last.append(previous)
            gaps.append(worst)
            duration.append(time.monotonic() - before)

        pending = asyncio.gather(*(consume(i, s) for i, s in enumerate(sessions)), return_exceptions=True)
        while not pending.done():
            await asyncio.wait({pending}, timeout=30)
            print(f"elapsed={time.monotonic()-start:.1f} first={len(first)} completed={len(last)} "
                  f"frames={len(transit)}", flush=True)
        results = await pending
        for error in results:
            if isinstance(error, httpx.HTTPStatusError):
                failures[str(error.response.status_code)] += 1
            elif error:
                failures[type(error).__name__] += 1
        report = dict(streams=count, completed=len(last), failures=failures, frames=len(transit),
                      tool_every=tool_every, rate=rate, overlap_s=overlap_seconds(first, last, count),
                      producer_overlap_s=overlap_seconds(sent_first, sent_last, count),
                      ttft_p95_s=p95(ttft), run_p95_s=p95(duration),
                      producer_lag_p95_s=p95(lag), delivery_p95_s=p95(transit),
                      max_gap_s=max(gaps, default=None))
        print(json.dumps(report), flush=True)
        check_load(report, hold, max_gap_ms, max_delivery_ms)


def smoke(password, expected):
    with httpx.Client(base_url="http://edge:8080/api/v1/", timeout=30, trust_env=False) as client:
        assert client.get("internal/lifecycle/metrics").status_code == 404
        assert client.get("health/ready").status_code == 200
        token = client.post("auth/login/password", json={"username": "admin", "password": password})
        client.headers["Authorization"] = "Bearer " + token.raise_for_status().json()["access_token"]
        session = client.post("agent/sessions/bootstrap").raise_for_status().json()["data"]["session_id"]
        response = client.post("agent/chat", json={"message": "hello", "session_id": session})
        assert response.status_code == expected, response.status_code
        if expected == 429:
            assert response.headers["Retry-After"] == "1"
        else:
            assert "fixture-ok" in response.text and "event: error" not in response.text
            assert response.text.count("event: completed\n") == 1
            frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            replay = client.post("agent/chat", json={"message": "hello", "session_id": session,
                                                     "run_id": frames[0]["run_id"]}).raise_for_status()
            assert "fixture-ok" in replay.text and replay.text.count("event: completed\n") == 1
        print("OK edge auth bootstrap chat", expected)


if __name__ == "__main__":
    import sys
    password = sys.stdin.readline().strip()
    if sys.argv[1] == "load":
        asyncio.run(load(password, *map(int, sys.argv[2:])))
    else:
        smoke(password, int(sys.argv[1]))
