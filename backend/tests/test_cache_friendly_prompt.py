from app.services.context.inference_telemetry import compare_prefix, request_prefix
from app.services.prompt_service import prompt_service
from app.services.session_types import AgentSession
from app.services.skill_service import skill_service


def test_cache_variant_keeps_system_and_tool_prefix_stable(monkeypatch):
    session = AgentSession("cache-ab", host_name="Host", host_context={"page": {"title": "First"}})
    monkeypatch.setattr(prompt_service, "_platform_prompt_template",
                        lambda *_: "Static platform policy.\n\nHost: {{host.name}}\n\nCurrent page: {{host.page.title}}")
    monkeypatch.setattr(skill_service, "_format_skill_listing", lambda *_: "No skills")
    model_tools = [{"function": {"name": "context_compact"}}]
    human = {"role": "user", "content": "What is the current page?"}

    system, snapshot = prompt_service.compile_parts(session, conversation=None, runtime_sections=["Pending: A"])
    assert "Static platform policy" in system[0]["content"]
    assert "First" in snapshot["content"] and "Pending: A" in snapshot["content"]
    assert "First" not in system[0]["content"]

    session.host_name = "Rebound"
    session.host_context["page"]["title"] = "Second"
    next_system, next_snapshot = prompt_service.compile_parts(session, conversation=None, runtime_sections=["Pending: B"])
    assert "Rebound" in next_snapshot["content"]
    assert next_system == system
    assert "Second" in next_snapshot["content"] and "Pending: B" in next_snapshot["content"]
    previous = request_prefix({"messages": [*system, human, snapshot], "tools": model_tools}, "a")
    current = request_prefix({"messages": [*next_system, human, next_snapshot], "tools": model_tools}, "a")
    assert previous["tool_schema_hash"] == current["tool_schema_hash"]
    assert compare_prefix(previous, current)["divergence_reason"] == "runtime_snapshot_changed"


def test_cache_mode_refreshes_the_actual_outbound_catalog_and_keeps_state_at_tail(tmp_path, monkeypatch):
    import asyncio

    from app.services.agent_run_service import AgentRunService
    from app.services.context.history_store import history_store
    from app.services.session_service import session_service
    from test_agent_engine import initialize_store

    initialize_store(tmp_path)
    session = session_service.get_or_create("cache-friendly-http-payload")
    session.host_context = {"page": {"title": "old page"}}
    offered = ["first_tool"]
    requests = []

    def schemas(_session):
        return [{"type": "function", "function": {"name": item, "parameters": {"type": "object"}}} for item in offered]

    async def stream(*args, prepared_payload, **kwargs):
        requests.append(prepared_payload)
        yield {"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("app.runtime.engine.tool_service.list_tool_schemas", schemas)
    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", stream)

    async def run():
        service = AgentRunService()
        for message, page in [("first", "old page"), ("second", "new page")]:
            session.host_context["page"]["title"] = page
            run_id = await service.start_chat_run(session, message)
            assert (await service.wait_for_run(run_id))["status"] == "completed"
            offered[:] = ["new_tool"]

    asyncio.run(run())
    first, second = requests
    assert first["messages"][0] == second["messages"][0]
    assert "old page" in first["messages"][-1]["content"]
    assert "new page" in second["messages"][-1]["content"]
    assert [t["function"]["name"] for t in second["tools"]] == ["new_tool"]
    assert {tool["function"]["name"] for tool in first["tools"]} == {"first_tool"}
    assert all(item.get("kind") != "request_runtime_state" for item in session.messages)
    assert history_store.inference_attempts(session.session_id)["items"][0]["telemetry"]["divergence_reason"] == "tools_changed"
