"""Offline model and alert receiver for verify.py only."""
import asyncio
import json

import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

app = FastAPI()
alerts = []


@app.post("/alerts")
def receive(payload: dict):
    alerts.append(payload)
    return {"ok": True}


@app.get("/alerts")
def history():
    return alerts


@app.post("/v1/chat/completions")
async def completions():
    async def stream():
        await asyncio.sleep(.6)
        for delta in ({"content": "fixture-ok"}, {}):
            frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": None if delta else "stop"}]}
            yield f"data: {json.dumps(frame)}\n\n"
        yield 'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":4}}\n\ndata: [DONE]\n\n'
    return StreamingResponse(stream(), media_type="text/event-stream")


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
    smoke(sys.stdin.readline().strip(), int(sys.argv[1]))
