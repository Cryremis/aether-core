"""Run explicitly with pytest -n0 -s eval/dispatch_load.py. No external endpoints."""
import asyncio
import json
import statistics
import time

from app.runtime.engine import agent_engine
from app.services.session_service import session_service
from app.services.tool_catalog_service import tool_catalog_service


def test_dispatch_load(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services.store import store_service
    settings.storage_root = tmp_path / "storage"
    store_service._db_path = settings.storage_root / "bench.db"
    store_service._db_path.parent.mkdir(parents=True, exist_ok=True)
    store_service.initialize()
    session_service._sessions.clear()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    active = peak = count = 0

    async def serve(reader, writer):
        nonlocal active, peak, count
        header = await reader.readuntil(b"\r\n\r\n")
        size = int(header.lower().split(b"content-length: ")[1].splitlines()[0])
        await reader.readexactly(size)
        active += 1
        peak = max(peak, active)
        count += 1
        await asyncio.sleep(.12)
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}')
        await writer.drain()
        writer.close()
        active -= 1

    async def model(config, messages, tools, **kw):
        if any(m.get("role") == "tool" for m in messages):
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
            return
        calls = [{"index": i, "id": f"read_{i}", "function": {"name": "call_tool",
                  "arguments": json.dumps({"name": f"probe_{i}", "arguments": {}})}} for i in range(6)]
        yield {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}

    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", model)

    async def run():
        nonlocal count, peak
        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            async def one(tags):
                session = session_service.get_or_create()
                tool_catalog_service.replace(session, [
                    dict(name=f"probe_{i}", description="sample read", endpoint=f"http://127.0.0.1:{port}/read",
                         tags=tags, requires_auth=False, auth_inject=False)
                    for i in range(6)], source_id="host:base", replace_all=True)
                t = time.perf_counter()
                events = [e async for e in agent_engine.stream_chat(session, "benchmark")]
                assert sum(e.type == "tool_finished" for e in events) == 6
                assert all(e.payload["result"]["status"] == "success" for e in events if e.type == "tool_finished")
                return time.perf_counter() - t

            for mode, tags in (("serial", []), ("parallel", ["execution:parallel-read"])):
                peak = count = 0
                start = time.perf_counter()
                samples = []
                for _ in range(5):
                    samples.extend(await asyncio.gather(*(one(tags + ["resource:sample:*"]) for _ in range(4))))
                elapsed = time.perf_counter() - start
                print(mode, "requests", count, "peak", peak, "p50", statistics.median(samples),
                      "p95", sorted(samples)[18], "requests/s", count / elapsed)
                assert count == 120

    asyncio.run(run())
