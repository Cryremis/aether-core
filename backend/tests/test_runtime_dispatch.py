import asyncio

from app.runtime.engine import AgentEngine
from app.services.session_service import session_service
from app.services.shell_jobs import ShellJobs
from app.services.tool_result_service import ToolExecutionResult
from app.services.tool_service import tool_service
from test_agent_engine import initialize_store


def initialize_isolated_runtime(tmp_path):
    session_service._sessions.clear()
    initialize_store(tmp_path)


def test_discovery_reuses_round_without_revalidation(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    session.host_tools = [
        dict(name=f"lookup_{i}", description="read scoped data", input_schema={
            "type": "object", "properties": {"field": {"type": "string"}},
        }) for i in range(128)
    ]
    catalog = tool_service.create_catalog_snapshot(session)
    monkeypatch.setattr(tool_service, "create_catalog_snapshot", lambda *_: (_ for _ in ()).throw(AssertionError()))
    result = asyncio.run(tool_service.execute(session, "discover_tools",
        {"names": ["lookup_40", "lookup_50"]}, catalog_snapshot=catalog))
    assert [tool["name"] for tool in result.data["tools"]] == ["lookup_40", "lookup_50"]


def test_parallel_reads_overlap_and_isolate_failure(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    engine = AgentEngine()

    async def exercise():
        ready = asyncio.Event()

        async def execute(session, name, args):
            if name == "a":
                await asyncio.wait_for(ready.wait(), 2)
                return ToolExecutionResult.success("sample", "ok", {})
            ready.set()
            raise ValueError("invalid")

        monkeypatch.setattr(tool_service, "execute", execute)
        completed = {}
        events = [e async for e in engine._parallel_reads(
            session, "test", [("1", "a", {}, {}), ("2", "b", {}, {})], None, completed)]
        assert [e.type for e in events] == ["tool_started"] * 2 + ["tool_finished"] * 2
        assert completed["1"][0].status == "success"
        assert completed["2"][0].error.code == "TOOL_EXECUTION_FAILED"

    asyncio.run(exercise())



def test_round_orders_history_and_serializes_barriers(tmp_path, monkeypatch):
    import json
    from app.services.tool_catalog_service import tool_catalog_service
    from test_agent_engine import collect_stream, build_session, initialize_store

    initialize_store(tmp_path)
    session = build_session("sess_parallel_round")
    order = ["alpha", "beta", "write_record", "gamma"]
    tool_catalog_service.replace(session, [
        {"name": name, "description": name, "endpoint": "/tools/" + name,
         "tags": [] if name == "write_record" else ["execution:parallel-read"]}
        for name in order
    ], source_id="host:base", replace_all=True)
    started = []
    done = []
    gate = asyncio.Event()

    async def stream(config, messages, tools, **kwargs):
        if started:
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
            return
        calls = [{"index": i, "id": "call_" + name, "function": {
            "name": "call_tool", "arguments": json.dumps({"name": name, "arguments": {}}),
        }} for i, name in enumerate(order)]
        yield {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}]}

    async def execute(session, name, arguments):
        started.append(name)
        if name == "alpha":
            await asyncio.wait_for(gate.wait(), 2)
        if name == "beta":
            gate.set()
        done.append(name)
        return ToolExecutionResult.success("host_tool.completed", "ok", {})

    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", stream)
    monkeypatch.setattr(tool_service, "execute", execute)
    events = asyncio.run(collect_stream(session, "test"))
    assert started == order
    assert done == ["beta", "alpha", "write_record", "gamma"]
    assert [m["tool_call_id"] for m in session.messages if m["role"] == "tool"] == ["call_" + n for n in order]
    assert len([e for e in events if e["type"] == "tool_finished"]) == 4


def test_job_isolation_output_and_cancel(tmp_path):
    from app.services.shell_jobs import identity, reserve, publish
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    other = session_service.get_or_create()
    assert reserve("sample", identity(session), session.workspace_id)
    assert publish("sample", "running", 5, "hello")
    args = {"job_id": "sample", "yield_time_ms": 0}
    denied = asyncio.run(ShellJobs().handle(other, args))
    assert denied.error.code == "JOB_UNAVAILABLE"
    assert asyncio.run(ShellJobs().handle(session, args)).data["output"] == "hello"
    jobs = asyncio.run(ShellJobs().handle(session, {"list_jobs": True}))
    assert jobs.data["jobs"][0]["job_id"] == "sample"
    assert not asyncio.run(ShellJobs().handle(other, {"list_jobs": True})).data["jobs"]
    asyncio.run(ShellJobs().handle(session, dict(args, cancel=True)))
    assert not publish("sample", "running", 5, "hello")
    publish("sample", "cancelled", 5, "hello")
    assert asyncio.run(ShellJobs().handle(session, args)).status == "aborted"
    assert not publish("sample", "completed", 0, "")


def test_resource_barriers_and_cancellation():
    from app.services.resource_guard import Admission, Claim

    async def exercise():
        admission = Admission()
        read = Claim(1, "task", "1", False)
        write = Claim(1, "task", "1", True)
        async def enter(claim):
            async with admission.hold(claim):
                return True
        async with admission.hold(read):
            assert await enter(Claim(1, "task", "1", False))
            assert await enter(Claim(1, "task", "2", True))
            assert await enter(Claim(2, "task", None, True))
            waiting = asyncio.create_task(enter(write))
            await asyncio.sleep(0)
            assert not waiting.done()
            later = asyncio.create_task(enter(Claim(1, "task", None, False)))
            await asyncio.sleep(0)
            assert not later.done()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            assert await asyncio.wait_for(later, 1)
        assert not admission.claims

    asyncio.run(exercise())


def test_discovery_provider_validation(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    session.host_tools = [
        {"name": name, "description": name, "tags": tags, "endpoint": "/search",
         "input_schema": {"type": "object", "properties": {"query": {"type": "string", "maxLength": 10}}}}
        for name, tags in [("search", ["discovery:provider"]), ("untrusted", [])]
    ]
    seen = []

    async def invoke(session, descriptor, arguments, **kwargs):
        seen.append((descriptor["name"], arguments))
        return ToolExecutionResult.success("host_tool.completed", "ok", {})

    monkeypatch.setattr(tool_service, "_invoke_host_tool", invoke)
    catalog = tool_service.create_catalog_snapshot(session)

    async def lookup(provider, query):
        return await tool_service.execute(session, "discover_tools", {"provider": provider, "query": query},
                                          catalog_snapshot=catalog)

    assert asyncio.run(lookup("untrusted", "abc")).error.code == "INVALID_PROVIDER"
    assert asyncio.run(lookup("search", "a" * 11)).error.code == "TOOL_ARGUMENTS_INVALID"
    assert asyncio.run(lookup("search", "abc")).status == "success"
    assert seen == [("search", {"query": "abc"})]


def test_dynamic_catalog_only_invalidates_request_tail(tmp_path):
    from app.services.context import tool_surface
    from app.services.context.inference_telemetry import request_prefix, compare_prefix, RUNTIME_STATE_PREFIX
    from app.services.tool_catalog_service import tool_catalog_service

    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    history = [{"role": "system", "content": "synthetic rules"}] + [
        {"role": "user", "content": str(i)} for i in range(64)]

    def capture(names):
        tool_catalog_service.replace(session, [
            {"name": name, "endpoint": "/tools/" + name, "description": name}
            for name in names], source_id="host:base", replace_all=True)
        snapshot = tool_service.create_catalog_snapshot(session)
        _, direct, deferred, tools = tool_surface.compile_catalog(session, snapshot)
        tail = {"role": "user", "content": RUNTIME_STATE_PREFIX + tool_surface.listing(direct, deferred)}
        return request_prefix({"messages": history + [tail], "tools": tools}, "test")

    before = capture(["probe_alpha"])
    after = capture(["probe_alpha", "probe_beta"])
    assert before["tool_schema_hash"] == after["tool_schema_hash"]
    delta = compare_prefix(before, after)
    assert delta["shared_prefix_messages"] == len(history)
    assert delta["divergence_reason"] == "runtime_snapshot_changed"
    assert compare_prefix(before, capture(["probe_alpha"]))["divergence_reason"] == "unchanged"
