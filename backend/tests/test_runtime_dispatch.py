import asyncio

import pytest

from app.runtime.engine import AgentEngine
from app.services.session_service import session_service
from app.services.shell_jobs import ShellJobs
from app.services.tool_result_service import ToolExecutionResult
from app.services.tool_service import tool_service
from test_host_agent_orchestration import initialize_isolated_runtime


def test_http_chat_reuses_unchanged_capabilities_only(tmp_path, monkeypatch):
    from app.api.routes import agent
    from app.schemas.agent import AgentChatRequest

    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    monkeypatch.setattr(agent, "_ensure_session_access", lambda *_: session)
    monkeypatch.setattr(agent, "_run_stream", lambda *args: None)
    applied = []

    async def start(session, message, *, before_admission, **kwargs):
        applied.append(before_admission is not None)
        if before_admission:
            before_admission()
        return "r"

    monkeypatch.setattr(agent.agent_run_service, "start_chat_run", start)

    async def exercise():
        for disabled in ([], ["a", "a"], ["a"], []):
            request = AgentChatRequest(session_id=session.session_id, message="test",
                                       disabled_capability_ids=disabled)
            await agent.chat(request, auth=None)
            assert session.disabled_capability_ids == list(dict.fromkeys(disabled))
        await agent.chat(AgentChatRequest(session_id=session.session_id, message="test",
                                          allow_network=not session.allow_network), auth=None)

    asyncio.run(exercise())
    assert applied == [False, True, False, True, True]


def test_reloading_session_does_not_rewrite_unchanged_workspace(tmp_path, monkeypatch):
    from app.services.store import store_service

    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    session_service.evict_cached_session(session.session_id)
    monkeypatch.setattr(store_service, "attach_workspace_session", lambda **kw: pytest.fail("redundant rebind"))
    restored = session_service.get_or_create(session.session_id)
    assert restored.workspace_id == session.workspace_id


def test_workspace_admission_excludes_jobs_and_maintenance(tmp_path):
    from app.services.shell_jobs import publish, reserve, workspace_access
    from app.services.workspace_runtime_service import RuntimeBusyError, WorkspaceRuntimeService

    initialize_isolated_runtime(tmp_path)
    ws = session_service.get_or_create().workspace_id
    runtime = WorkspaceRuntimeService()

    async def exercise():
        async with workspace_access(ws), workspace_access(ws):
            assert not await asyncio.to_thread(reserve, "blocked", "owner", ws)
            with pytest.raises(RuntimeBusyError):
                await runtime.collect_runtime(ws, reason="test")
        async with workspace_access(ws, maintenance=True):
            with pytest.raises(RuntimeBusyError):
                async with workspace_access(ws):
                    pytest.fail("foreground admitted during maintenance")
            assert not reserve("blocked", "owner", ws)
        assert reserve("job", "owner", ws)
        with pytest.raises(RuntimeBusyError):
            await runtime.delete_runtime(ws, reason="test")
        with pytest.raises(RuntimeBusyError):
            async with workspace_access(ws):
                pytest.fail("foreground admitted during job")
        assert publish("job", "completed", 0, "")
        async with workspace_access(ws, maintenance=True):
            pass

    asyncio.run(exercise())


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


def test_job_isolation_output_and_cancel(tmp_path):
    from app.services.shell_jobs import identity, reserve, publish, poll
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    other = session_service.get_or_create()
    assert reserve("sample", identity(session), session.workspace_id)
    assert publish("sample", "running", 5, "hello")
    args = {"job_id": "sample", "yield_time_ms": 0}
    denied = asyncio.run(ShellJobs().handle(other, args))
    assert denied.error.code == "JOB_UNAVAILABLE"
    read = asyncio.run(ShellJobs().handle(session, args))
    assert read.data["output"] == "hello"
    jobs = asyncio.run(ShellJobs().handle(session, {"list_jobs": True}))
    assert jobs.data["jobs"][0]["job_id"] == "sample"
    assert not asyncio.run(ShellJobs().handle(other, {"list_jobs": True})).data["jobs"]
    asyncio.run(ShellJobs().handle(session, dict(args, cancel=True)))
    assert not publish("sample", "running", 5, "hello")
    publish("sample", "cancelled", 5, "hello")
    assert asyncio.run(ShellJobs().handle(session, args)).status == "aborted"
    assert not publish("sample", "completed", 0, "")


def test_detached_executor_and_reopened_handle(tmp_path, monkeypatch):
    import sys
    from app.core.config import settings

    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    monkeypatch.setattr(settings, "sandbox_executor", "local")
    monkeypatch.setenv("SANDBOX_LOCAL_ENABLED", "true")
    args = {"command": "echo resumed", "yield_time_ms": 0,
            "shell": "powershell" if sys.platform == "win32" else "bash"}
    receipt = asyncio.run(ShellJobs().handle(session, args))
    key = receipt.data["job_id"]
    result = asyncio.run(ShellJobs().handle(session, {"job_id": key, "yield_time_ms": 15000, "cursor": 1000}))
    assert result.kind == "shell.executed", result
    assert "resumed" in result.data["stdout"]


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


def test_provider_requires_explicit_capability_and_preserves_validation(tmp_path, monkeypatch):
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


def test_resource_lease_conflict_matrix(tmp_path):
    from app.services.resource_guard import _change, contract
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    def spec(key, read=True):
        tags = ["resource:record:id"] + (["execution:parallel-read"] if read else [])
        return contract(session, {"tags": tags}, {"id": key})
    assert _change("claim", spec(1), "one")
    assert _change("claim", spec("1"), "two")
    assert not _change("claim", spec(1, False), "write")
    assert _change("claim", spec(2, False), "independent")
    assert not _change("claim", spec(None), "all")
    assert _change("renew", spec(1), "one")
    assert _change("release", spec(1), "one")
    assert not _change("renew", spec(1), "one")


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


@pytest.mark.parametrize("mismatch", ["", "disabled", "platform", "method", "url", "name", "untagged", "write"])
def test_cancelled_host_query_requires_exact_read_only_policy(tmp_path, monkeypatch, mismatch):
    from app.core.config import settings
    from app.services.context.history_store import history_store

    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create()
    session.platform_id = 3
    session.host_context = {"extras": {"host_callback_base_url": "https://example.org/"}}
    tags = {"untagged": [], "write": ["read-only", "write"]}.get(mismatch, ["read-only"])
    session.host_tools = [{"name": "wait_for_status", "endpoint": "/wait", "tags": tags, "description": "wait"}]
    rule = (4 if mismatch == "platform" else 3, "other" if mismatch == "name" else "wait_for_status",
            "GET" if mismatch == "method" else "POST", "https://other.org/wait" if mismatch == "url" else "https://example.org/wait")
    monkeypatch.setattr(settings, "verified_read_only_host_tools", [] if mismatch == "disabled" else [rule])
    catalog = tool_service.create_catalog_snapshot(session)
    started = asyncio.Event()
    calls = []

    async def wait(*args, **kwargs):
        calls.append(1)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tool_service, "_invoke_host_tool", wait)

    async def exercise():
        def invoke():
            return tool_service.execute(session, "wait_for_status", {}, run_id="run", tool_call_id="call",
                                        catalog_snapshot=catalog)

        task = asyncio.create_task(invoke())
        await asyncio.wait_for(started.wait(), 3)
        task.cancel("cancel host query")
        with pytest.raises(asyncio.CancelledError, match="cancel host query"):
            await task
        receipt = history_store.tool_receipt(session.session_id, "run", "call")
        replay = await invoke()
        if mismatch:
            assert receipt is None
            assert replay.error.code == "TOOL_EFFECT_UNKNOWN"
        else:
            assert receipt["status"] == replay.status == "aborted"
            assert replay.error.code == "TOOL_EXECUTION_ABORTED"
            assert replay.result_ref == {"run_id": "run", "tool_call_id": "call"}
        assert calls == [1]

    asyncio.run(exercise())


def test_verified_query_policy_environment(monkeypatch):
    from app.core.config import Settings

    monkeypatch.setenv("VERIFIED_READ_ONLY_HOST_TOOLS", '[[3,"wait","POST","https://example.org/wait"]]')
    assert Settings(_env_file=None).verified_read_only_host_tools == [(3, "wait", "POST", "https://example.org/wait")]
    monkeypatch.setenv("VERIFIED_READ_ONLY_HOST_TOOLS", '[]')
    assert Settings(_env_file=None).verified_read_only_host_tools == []
