from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.agent_run_service import AgentRunService, agent_run_service
from app.services.host_control_service import host_control_service
from app.runtime.event_protocol import make_event
from app.services.session_service import session_service
from app.services.session_types import AgentSession
from app.services.store import store_service
from app.services.subagent_service import subagent_service
from app.services.runtime_state.service import runtime_state_service
from app.services.tool_service import SUBAGENT_TOOL_NAMES, tool_service


def initialize_isolated_runtime(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    store_service._db_path = storage_root / "aethercore-test.db"
    store_service._db_path.parent.mkdir(parents=True, exist_ok=True)
    session_service._sessions.clear()
    settings.storage_root = storage_root
    store_service.initialize()


def create_platform(platform_key: str = "host-control") -> dict:
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    return store_service.create_platform(
        platform_key=platform_key,
        display_name=f"Host {platform_key}",
        host_type="embedded",
        description="host control test",
        owner_user_id=admin.user_id,
    )


def test_host_cancel_targets_requested_run_and_reports_unowned_active_run_as_conflict(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="cancel_target", title="Cancel target", host_name="Host",
        platform_id=platform["platform_id"], external_user_id="test",
    )
    session = session_service.get_or_create(conversation["session_id"])
    store_service.create_agent_run(
        run_id="run_before", session_id=session.session_id, conversation_id=conversation["conversation_id"],
    )
    get_session = session_service.get_or_create

    def switch_run(session_id):
        if store_service.get_agent_run("run_after") is None:
            store_service.fail_agent_run("run_before", message="previous run closed")
            store_service.create_agent_run(
                run_id="run_after", session_id=session_id, conversation_id=conversation["conversation_id"],
            )
        return get_session(session_id)

    monkeypatch.setattr(session_service, "get_or_create", switch_run)
    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    old = client.post("/api/v1/host/runs/run_before/cancel", headers=headers)
    assert old.status_code == 200
    assert old.json()["data"] == {"run_id": "run_before", "status": "failed"}

    current = client.post("/api/v1/host/runs/run_after/cancel", headers=headers)
    assert current.status_code == 409
    assert "不在此进程" in current.json()["detail"]
    assert store_service.get_agent_run("run_after")["status"] == "running"
    assert not store_service.list_agent_run_events("run_after")


def test_host_conversation_lifecycle_supports_hidden_creation_and_soft_delete(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}

    created = client.post(
        "/api/v1/host/conversations",
        headers=headers,
        json={
            "external_user_id": "user-1",
            "external_user_name": "User One",
            "title": "Hidden case",
            "visibility": "hidden",
        },
    )
    assert created.status_code == 200
    conversation_id = created.json()["data"]["conversation_id"]
    assert store_service.get_conversation(conversation_id)["visibility"] == "hidden"

    default_list = client.get(
        "/api/v1/host/conversations",
        headers=headers,
        params={"external_user_id": "user-1"},
    )
    assert default_list.status_code == 200
    assert default_list.json()["data"]["items"] == []

    hidden_list = client.get(
        "/api/v1/host/conversations",
        headers=headers,
        params={"external_user_id": "user-1", "include_hidden": True},
    )
    assert [item["conversation_id"] for item in hidden_list.json()["data"]["items"]] == [conversation_id]

    restored = client.post(f"/api/v1/host/conversations/{conversation_id}/restore", headers=headers)
    assert restored.status_code == 200
    assert restored.json()["data"]["visibility"] == "normal"

    deleted = client.delete(f"/api/v1/host/conversations/{conversation_id}", headers=headers)
    assert deleted.status_code == 200
    assert store_service.get_conversation(conversation_id)["deleted_at"] is not None


def test_host_event_requests_signal_expired_cursor_and_keep_the_run_result(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    monkeypatch.setattr(settings, "agent_run_event_retention_seconds", 86400)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="expired_replay", title="Replay", host_name="Host",
        platform_id=platform["platform_id"], external_user_id="test",
    )
    run_id = "expired_run"
    store_service.create_agent_run(
        run_id=run_id, session_id=conversation["session_id"], conversation_id=conversation["conversation_id"],
    )
    store_service.append_agent_run_event(run_id=run_id, event_type="result", payload={}, result="saved result")
    store_service.append_agent_run_event(
        run_id=run_id, event_type="completed", payload={}, status="completed", finalize_replay=True,
    )
    with store_service._connect() as conn:
        conn.execute("UPDATE agent_runs SET replay_expires_at = ? WHERE run_id = ?", ("2000-01-01", run_id))
    assert store_service.prune_expired_agent_run_events() == 2

    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    path = f"/api/v1/host/runs/{run_id}"
    for endpoint in ("events", "events/stream"):
        response = client.get(f"{path}/{endpoint}?after_seq=1", headers=headers)
        assert response.status_code == 410
        assert response.json()["detail"] == {
            "code": "RUN_REPLAY_EXPIRED", "run_id": run_id, "pruned_through_seq": 2,
        }
    assert client.get(f"{path}/events?after_seq=2", headers=headers).json()["data"]["items"] == []
    assert client.get(path, headers=headers).json()["data"]["result"] == "saved result"


def test_run_events_are_persisted_and_replayable_after_live_state_is_gone(tmp_path):
    initialize_isolated_runtime(tmp_path)
    store_service.create_agent_run(
        run_id="run_replay",
        session_id="sess_replay",
        conversation_id=None,
        status="running",
    )
    for index, event_type in enumerate(("run_started", "content_delta", "completed"), start=1):
        seq = store_service.append_agent_run_event(
            run_id="run_replay",
            event_type=event_type,
            payload={"index": index},
            status="completed" if event_type == "completed" else None,
        )
        assert seq == index

    async def replay_events():
        queue = await agent_run_service.subscribe("run_replay")
        events = []
        while True:
            event = await queue.get()
            if event is None:
                break
            events.append(event)
        return events

    events = asyncio.run(replay_events())
    assert [event.type for event in events] == ["run_started", "content_delta", "completed"]
    assert [event.seq for event in events] == [1, 2, 3]
    assert store_service.get_agent_run("run_replay")["status"] == "completed"


def test_host_run_event_stream_replays_after_requested_sequence(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="sess_stream_replay",
        title="Stream Replay",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-stream-replay",
    )
    store_service.create_agent_run(
        run_id="run_stream_replay",
        session_id=conversation["session_id"],
        conversation_id=conversation["conversation_id"],
        status="completed",
    )
    for index, event_type in enumerate(("run_started", "content_delta", "completed"), start=1):
        store_service.append_agent_run_event(
            run_id="run_stream_replay",
            event_type=event_type,
            payload={"index": index},
            status="completed" if event_type == "completed" else None,
        )

    client = TestClient(app)
    response = client.get(
        "/api/v1/host/runs/run_stream_replay/events/stream",
        headers={"X-Aether-Platform-Secret": platform["host_secret"]},
        params={"after_seq": 1},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert "id: 2" in response.text
    assert "event: run_started" not in response.text
    assert "content_delta" in response.text
    assert "stream_end" in response.text


def test_host_replay_crosses_legacy_pause_with_contiguous_cursor(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="sess_host_historical_pause", title="Host history", host_name="Test",
        platform_id=platform["platform_id"], external_user_id="host-history-user",
    )
    run_id = "run_host_historical_pause"
    store_service.create_agent_run(
        run_id=run_id, session_id=conversation["session_id"], conversation_id=conversation["conversation_id"],
        status="running",
    )
    session = session_service.get_or_create(conversation["session_id"])
    runtime_state_service.request_user_input(session, {
        "id": "old-question", "title": "继续？", "questions": [{"id": "q", "header": "继续", "question": "继续？"}],
    })
    runtime_state_service.resolve_elicitation(session, "old-question", [])
    for event_type, payload, status in (
        ("ask_requested", {"request": {"id": "old-question"}}, None),
        ("completed", {"subtype": "awaiting_user_input"}, "waiting_input"),
        ("run_status_changed", {"reason": "elicitation_resumed"}, "running"),
        ("content_delta", {"delta": "continued"}, None),
        ("completed", {"subtype": "success"}, "completed"),
    ):
        store_service.append_agent_run_event(run_id=run_id, event_type=event_type, payload=payload, status=status)

    client = TestClient(app)
    path = f"/api/v1/host/runs/{run_id}/events"
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    page = client.get(path, headers=headers).json()["data"]["items"]
    assert [item["seq"] for item in page] == [1, 2, 3, 4, 5]
    assert [item["type"] for item in page] == ["run_status_changed"] * 3 + ["content_delta", "completed"]
    stream = client.get(path + "/stream", headers=headers)
    assert stream.status_code == 200
    assert stream.text.count("event: completed") == 1
    assert all(f"id: {seq}\n" in stream.text for seq in range(1, 6))
    assert "historical_question" in stream.text and "continued" in stream.text


def test_host_run_event_stream_pushes_live_events_and_cleans_subscription(
    tmp_path,
    monkeypatch,
):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="sess_stream_live",
        title="Stream Live",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-stream-live",
    )
    store_service.create_agent_run(
        run_id="run_stream_live",
        session_id=conversation["session_id"],
        conversation_id=conversation["conversation_id"],
        status="running",
    )
    queue: asyncio.Queue = asyncio.Queue()
    unsubscribed: list[object] = []

    async def subscribe_from(run_id, after_seq):
        assert run_id == "run_stream_live"
        assert after_seq == 0
        return queue, True

    def list_events_after(run_id, after_seq, limit):
        assert limit == 256
        assert run_id == "run_stream_live"
        assert after_seq == 0
        return []

    async def unsubscribe(run_id, subscriber):
        assert run_id == "run_stream_live"
        unsubscribed.append(subscriber)

    monkeypatch.setattr(agent_run_service, "subscribe_from", subscribe_from)
    monkeypatch.setattr(agent_run_service, "list_events_after", list_events_after)
    monkeypatch.setattr(agent_run_service, "unsubscribe", unsubscribe)

    async def scenario():
        async def produce_events():
            await asyncio.sleep(0.05)
            content_event = make_event(
                session_service.get_or_create(conversation["session_id"]),
                "content_delta",
                delta="实时结果",
            )
            content_event.seq = 1
            queue.put_nowait(content_event)
            completed = make_event(
                session_service.get_or_create(conversation["session_id"]),
                "completed",
                subtype="success",
            )
            completed.seq = 2
            queue.put_nowait(completed)
            queue.put_nowait(None)

        producer = asyncio.create_task(produce_events())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            async with client.stream(
                "GET",
                "/api/v1/host/runs/run_stream_live/events/stream",
                headers={"X-Aether-Platform-Secret": platform["host_secret"]},
            ) as response:
                assert response.status_code == 200
                text = "".join([chunk async for chunk in response.aiter_text()])
        await producer
        return text

    text = asyncio.run(scenario())
    assert "实时结果" in text
    assert "event: completed" in text
    assert "stream_end" in text
    assert unsubscribed == [queue]


def test_host_run_event_stream_rejects_missing_run_and_foreign_platform(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    foreign_platform = create_platform("host-control-foreign")
    conversation = store_service.create_conversation(
        session_id="sess_stream_forbidden",
        title="Stream Forbidden",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-stream-forbidden",
    )
    store_service.create_agent_run(
        run_id="run_stream_forbidden",
        session_id=conversation["session_id"],
        conversation_id=conversation["conversation_id"],
        status="completed",
    )
    client = TestClient(app)

    missing = client.get(
        "/api/v1/host/runs/run_missing/events/stream",
        headers={"X-Aether-Platform-Secret": platform["host_secret"]},
    )
    forbidden = client.get(
        "/api/v1/host/runs/run_stream_forbidden/events/stream",
        headers={"X-Aether-Platform-Secret": foreign_platform["host_secret"]},
    )

    assert missing.status_code == 404
    assert forbidden.status_code == 404


def test_host_event_stream_overflow_removes_slow_subscriber(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    session = session_service.get_or_create("sess_stream_overflow")

    async def scenario():
        entered = asyncio.Event()

        async def model(*args, **kwargs):
            entered.set()
            await asyncio.Future()
            yield {}

        monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", model)
        monkeypatch.setattr("app.runtime.engine.tool_service.list_tool_schemas", lambda session: [])
        monkeypatch.setattr("app.services.agent_run_service.HOST_EVENT_QUEUE_LIMIT", 1)
        service = AgentRunService()
        run_id = await service.start_chat_run(session, "执行")
        queue, live = await service.subscribe_from(run_id, 0)
        assert live is True

        first_event = make_event(session, "content_delta", delta="第一段")
        first_event.seq = 1
        queue.put_nowait(first_event)
        second_event = make_event(session, "content_delta", delta="第二段")
        await service.publish_event(run_id, second_event)

        assert await asyncio.wait_for(queue.get(), 1) is None
        await service.abort_session(session)

    asyncio.run(scenario())


def test_host_message_idempotency_key_replays_existing_run(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="sess_idempotent",
        title="Idempotent",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-idempotent",
    )

    async def fake_start_chat_run(session, message, **kwargs):
        return store_service.create_agent_run(
            run_id="run_idempotent",
            session_id=session.session_id,
            conversation_id=conversation["conversation_id"],
            status="running",
            request={"message": message},
            idempotency_key=kwargs.get("idempotency_key"),
        )["run_id"]

    monkeypatch.setattr(agent_run_service, "start_chat_run", fake_start_chat_run)

    async def send_twice():
        kwargs = {
            "platform": platform,
            "conversation_id": conversation["conversation_id"],
            "message": "hello",
            "allow_network": None,
            "client_message_id": None,
            "idempotency_key": "request-1",
            "reasoning_effort": None,
        }
        return await host_control_service.send_message(**kwargs), await host_control_service.send_message(**kwargs)

    first, second = asyncio.run(send_twice())
    assert first["run_id"] == "run_idempotent"
    assert second["run_id"] == "run_idempotent"
    assert second["idempotent_replay"] is True


def test_host_compact_is_scoped_and_idempotent(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    foreign = create_platform("foreign-compact")
    conversation = store_service.create_conversation(
        session_id="sess_host_compact",
        title="Host compact",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-compact",
    )
    calls = []

    async def start_run(session, message, **kwargs):
        calls.append((session.session_id, message, kwargs.get("client_message_id")))
        return store_service.create_agent_run(
            run_id="run_host_compact",
            session_id=session.session_id,
            conversation_id=conversation["conversation_id"],
            status="running",
            request={"message": message},
            idempotency_key=kwargs.get("idempotency_key"),
        )["run_id"]

    monkeypatch.setattr(agent_run_service, "start_chat_run", start_run)
    client = TestClient(app)
    path = f"/api/v1/host/conversations/{conversation['conversation_id']}/compact"
    payload = {"client_message_id": "compact-request", "idempotency_key": "compact-key"}

    assert client.post(path, json=payload, headers={"X-Aether-Platform-Secret": foreign["host_secret"]}).status_code == 404
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    first = client.post(path, json=payload, headers=headers)
    second = client.post(path, json=payload, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["data"]["run_id"] == second.json()["data"]["run_id"] == "run_host_compact"
    assert second.json()["data"]["idempotent_replay"] is True
    assert calls == [("sess_host_compact", "/compact", "compact-request")]


def test_session_inspection_and_refresh_stay_in_current_conversation(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    foreign = create_platform("foreign-inspection")
    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    foreign_headers = {"X-Aether-Platform-Secret": foreign["host_secret"]}

    def tool(name):
        return {"name": name, "description": name, "endpoint": f"https://host.example/{name}"}

    bind = {
        "platform_key": platform["platform_key"],
        "host_name": "Host Control",
        "context": {"user": {"id": "inspect-user"}},
        "tools": [tool("tool_old")],
    }
    created = client.post("/api/v1/host/bind", json=bind, headers=headers)
    assert created.status_code == 200, created.text
    current = created.json()["data"]
    session_id = current["session_id"]
    tools_url = f"/api/v1/host/sessions/{session_id}/effective-tools"
    targets = f"/api/v1/host/sessions/{session_id}/switch-targets"
    assert client.get(targets, headers=foreign_headers).status_code == 404
    for key, extra in [("web", {}), ("org", {"external_org_id": "another"}),
                       ("hidden", {"visibility": "hidden"}), ("other", {"context": {"user": {"id": "other"}}})]:
        res = client.post("/api/v1/host/bind", json={**bind, "conversation_key": key, **extra}, headers=headers)
        assert res.status_code == 200
        if key == "web":
            web = res.json()["data"]["session_id"]
    page = client.get(targets, headers=headers).json()["data"]
    assert {item["session_id"] for item in page["items"]} == {session_id, web}
    assert client.get(targets, params={"target": web}, headers=headers).json()["data"]["items"][0]["session_id"] == web
    context_url = f"/api/v1/host/sessions/{session_id}/context/status"
    assert client.get(tools_url, headers=foreign_headers).status_code == 404
    assert client.get(context_url, headers=foreign_headers).status_code == 404
    context = client.get(context_url, headers=headers)
    assert context.status_code == 200, context.text
    assert context.json()["data"]["estimated_tokens"] is None
    assert context.json()["data"]["output_reserve"] > 0
    embed_headers = {"Authorization": f"Bearer {current['token']}"}
    workbench_status = client.get(f"/api/v1/agent/{session_id}/context/status", headers=embed_headers)
    assert workbench_status.status_code == 200, workbench_status.text
    assert workbench_status.json()["data"] == context.json()["data"]
    extra = client.put(
        f"/api/v1/host/sessions/{session_id}/tools",
        headers=headers,
        json={"source_id": "other-source", "tools": [tool("tool_keep")]},
    )
    assert extra.status_code == 200, extra.text
    before = client.get(tools_url, headers=headers).json()["data"]
    workbench_tools = client.get(f"/api/v1/agent/{session_id}/tools", headers=embed_headers)
    assert workbench_tools.status_code == 200, workbench_tools.text
    assert workbench_tools.json()["data"] == before
    assert {tool["name"] for tool in before["tools"] if tool["source"] == "host"} == {"tool_old", "tool_keep"}
    refresh = {
        **bind,
        "session_id": session_id,
        "conversation_id": current["conversation_id"],
        "tool_refresh_revision": before["revision"],
        "tools": [tool("tool_new")],
    }
    missing_list = {key: value for key, value in refresh.items() if key != "tools"}
    assert client.post("/api/v1/host/bind", json=missing_list, headers=headers).status_code == 400

    store_service.create_agent_run(
        run_id="run_inspection_busy", session_id=session_id,
        conversation_id=current["conversation_id"], status="running",
    )
    assert client.post("/api/v1/host/bind", json=refresh, headers=headers).status_code == 409
    store_service.fail_agent_run("run_inspection_busy", message="test done")

    result = client.post("/api/v1/host/bind", json=refresh, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["data"] == {
        "session_id": session_id, "conversation_id": current["conversation_id"],
        "tool_catalog_refresh": {"revision": before["revision"] + 1, "added": 1, "updated": 0, "removed": 1},
    }
    assert client.post("/api/v1/host/bind", json=refresh, headers=headers).status_code == 409
    session_service._sessions.clear()
    after = client.get(tools_url, headers=headers).json()["data"]
    assert after["revision"] == before["revision"] + 1
    assert {tool["name"] for tool in after["tools"] if tool["source"] == "host"} == {"tool_new", "tool_keep"}


def test_host_cancel_stops_waiting_question_and_preserves_context(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="sess_host_cancel",
        title="Host Cancel",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-host-cancel",
    )
    session = session_service.get_or_create(conversation["session_id"])
    runtime_state_service.request_user_input(
        session,
        {
            "title": "确认操作",
            "blocking": True,
            "questions": [
                {
                    "id": "question",
                    "header": "确认",
                    "question": "是否继续执行？",
                    "options": [{"label": "继续"}, {"label": "取消"}],
                }
            ],
        },
    )
    run = store_service.create_agent_run(
        run_id="run_host_cancel",
        session_id=session.session_id,
        conversation_id=conversation["conversation_id"],
        status="waiting_input",
    )

    async def cancel():
        return await host_control_service.cancel_run(
            platform=platform,
            run_id=run["run_id"],
        )

    result = asyncio.run(cancel())
    assert result["status"] == "stopped"
    assert store_service.get_agent_run(run["run_id"])["status"] == "cancelled"
    assert store_service.get_active_agent_run_for_session(session.session_id) is None
    assert runtime_state_service.get_elicitation(session).pending is None
    stopped_context = session.messages[-1]
    assert stopped_context["kind"] == "elicitation_stopped"
    assert stopped_context["visible_in_transcript"] is False
    assert "是否继续执行？" in stopped_context["content"]
    assert "用户停止了当前任务，未回答下方交互提问。" in stopped_context["content"]
    session_service._sessions.pop(session.session_id, None)
    restored_session = session_service.get_or_create(session.session_id)
    assert restored_session.messages[-1]["kind"] == "elicitation_stopped"


def test_host_cancel_completed_run_leaves_nonblocking_question_untouched(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(
        session_id="sess_host_cancel_completed",
        title="Host Cancel Completed",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-host-cancel-completed",
    )
    session = session_service.get_or_create(conversation["session_id"])
    request = runtime_state_service.request_user_input(
        session,
        {"title": "后台确认", "blocking": False, "questions": [{"id": "q", "header": "确认", "question": "是否继续？"}]},
    )
    run = store_service.create_agent_run(
        run_id="run_host_cancel_completed",
        session_id=session.session_id,
        conversation_id=conversation["conversation_id"],
        status="completed",
    )

    result = asyncio.run(
        host_control_service.cancel_run(platform=platform, run_id=run["run_id"])
    )

    assert result == {"run_id": run["run_id"], "status": "completed"}
    assert runtime_state_service.get_elicitation(session).pending == request
    assert not session.messages


def test_assistant_messages_include_run_status_and_subagent_results(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    created = client.post(
        "/api/v1/host/conversations",
        headers=headers,
        json={"external_user_id": "user-2", "external_user_name": "User Two"},
    )
    conversation_id = created.json()["data"]["conversation_id"]
    conversation = store_service.get_conversation(conversation_id)
    session = session_service.get_or_create(conversation["session_id"])
    session.messages.extend(
        [
            {
                "role": "assistant",
                "content": "first answer",
                "message_id": "msg_first",
                "run_id": "run_first",
                "timestamp": "2026-01-01T00:00:01+00:00",
            },
            {
                "role": "assistant",
                "content": "second answer",
                "message_id": "msg_second",
                "run_id": "run_second",
                "timestamp": "2026-01-01T00:00:02+00:00",
            },
        ]
    )
    session_service.persist(session)
    store_service.create_agent_run(
        run_id="run_first",
        session_id=session.session_id,
        conversation_id=conversation_id,
        status="failed",
    )
    store_service.create_agent_run(
        run_id="run_second",
        session_id=session.session_id,
        conversation_id=conversation_id,
        status="completed",
    )
    store_service.create_subagent(
        subagent_id="subagent_1",
        workspace_id=session.workspace_id,
        parent_run_id="run_second",
        parent_session_id=session.session_id,
        child_session_id="sess_sub",
        name="researcher",
        task="research",
        latest_run_id="run_sub",
    )
    store_service.update_subagent(
        "subagent_1",
        status="completed",
        result_text="subagent answer",
    )

    response = client.get(
        f"/api/v1/host/conversations/{conversation_id}/assistant-messages",
        headers=headers,
        params={"limit": 10, "include_subagents": True},
    )
    assert response.status_code == 200
    items = response.json()["data"]["items"]
    by_id = {item["message_id"]: item for item in items}
    assert by_id["msg_second"]["run_status"] == "completed"
    assert by_id["msg_first"]["run_status"] == "failed"
    assert by_id["subagent_subagent_1"]["subagent_id"] == "subagent_1"
    assert by_id["subagent_subagent_1"]["run_id"] == "run_sub"
    assert by_id["subagent_subagent_1"]["content"] == "subagent answer"


def test_subagent_tools_are_hidden_from_child_sessions(tmp_path):
    initialize_isolated_runtime(tmp_path)
    parent = AgentSession(session_id="sess_parent_tools")
    child = AgentSession(session_id="sess_child_tools", subagent_tools_enabled=False)

    parent_names = {
        schema["function"]["name"]
        for schema in tool_service.list_tool_schemas(parent)
    }
    child_names = {
        schema["function"]["name"]
        for schema in tool_service.list_tool_schemas(child)
    }
    assert SUBAGENT_TOOL_NAMES & parent_names
    assert not SUBAGENT_TOOL_NAMES & child_names

    child.allowed_tools = ["read"]
    filtered_names = {
        schema["function"]["name"]
        for schema in tool_service.list_tool_schemas(child)
    }
    assert filtered_names == {"read"}


def test_all_subagent_tools_dispatch_with_tool_name_and_run_id(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    session = AgentSession(session_id="sess_subagent_dispatch")

    async def fake_execute_tool(parent_session, arguments, *, parent_run_id, tool_name):
        return {
            "tool_name": tool_name,
            "parent_run_id": parent_run_id,
            "arguments": arguments,
        }

    monkeypatch.setattr(subagent_service, "execute_tool", fake_execute_tool)
    cases = {
        "subagent_create": {"name": "researcher", "task": "analyze"},
        "subagent_send_message": {"subagent_id": "subagent_1", "message": "continue"},
        "subagent_wait": {"subagent_id": "subagent_1", "timeout_seconds": 5},
        "subagent_list": {},
        "subagent_cancel": {"subagent_id": "subagent_1"},
        "subagent_get_result": {"subagent_id": "subagent_1"},
    }

    async def execute_all():
        return {
            name: await tool_service.execute(session, name, arguments, run_id="run_parent")
            for name, arguments in cases.items()
        }

    results = asyncio.run(execute_all())
    assert set(results) == set(cases)
    assert all(result.data["parent_run_id"] == "run_parent" for result in results.values())
    assert all(result.data["tool_name"] == name for name, result in results.items())


def test_missing_subagent_id_returns_domain_error_not_internal_name_error(tmp_path):
    initialize_isolated_runtime(tmp_path)
    session = AgentSession(session_id="sess_missing_subagent")

    with pytest.raises(LookupError, match="子 Agent 不存在或不属于当前会话"):
        asyncio.run(
            tool_service.execute(
                session,
                "subagent_get_result",
                {"subagent_id": "subagent_missing"},
                run_id="run_parent",
            )
        )


def test_agent_run_service_persists_events_and_result(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    agent_run_service._runs.clear()
    agent_run_service._session_runs.clear()
    session = session_service.get_or_create("sess_persisted_run")

    async def fake_stream_chat(stream_session, message, **kwargs):
        yield make_event(stream_session, "result", subtype="success", is_error=False, result="final answer")
        yield make_event(stream_session, "completed", subtype="success", elapsed_ms=12)

    from app.runtime.engine import agent_engine

    monkeypatch.setattr(agent_engine, "stream_chat", fake_stream_chat)

    async def drive():
        run_id = await agent_run_service.start_chat_run(session, "hello")
        await agent_run_service.wait_for_run(run_id)
        return run_id

    run_id = asyncio.run(drive())
    run = agent_run_service.get_run_view(run_id)
    events = store_service.list_agent_run_events(run_id)
    assert run["status"] == "completed"
    assert run["result"] == "final answer"
    assert [event["type"] for event in events] == ["result", "completed"]
    assert events[-1]["seq"] == 2


def test_subagent_creation_uses_hidden_child_conversation_and_one_level_depth(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    parent = session_service.get_or_create("sess_parent_sub")
    parent.platform_id = platform["platform_id"]
    parent.external_user_id = "user-3"
    parent.host_name = "Host Control"
    parent.conversation_id = store_service.create_conversation(
        session_id=parent.session_id,
        title="Parent",
        host_name="Host Control",
        platform_id=platform["platform_id"],
        external_user_id="user-3",
    )["conversation_id"]
    session_service.persist(parent)

    async def fake_start_chat_run(session, message, **kwargs):
        return store_service.create_agent_run(
            run_id="run_child_sub",
            session_id=session.session_id,
            conversation_id=session.conversation_id,
            parent_run_id=kwargs.get("parent_run_id"),
            agent_kind="subagent",
            status="running",
            request={"message": message},
        )["run_id"]

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(agent_run_service, "start_chat_run", fake_start_chat_run)
    monkeypatch.setattr(subagent_service, "_start_watcher", lambda **kwargs: None)
    monkeypatch.setattr(subagent_service, "_publish_parent_event", fake_publish)

    result = asyncio.run(
        subagent_service.create_subagent(
            parent,
            parent_run_id="run_parent_sub",
            name="researcher",
            task="analyze code",
            allowed_tools=["read", "glob"],
        )
    )
    child_session_id = store_service.get_subagent(result["subagent_id"])["child_session_id"]
    assert result["subagent_id"].startswith("subagent_")
    assert result["latest_run_id"] == "run_child_sub"
    assert "run_id" not in result
    child = session_service.get_or_create(child_session_id)
    child_conversation = store_service.get_conversation_by_session(child_session_id)
    assert child.subagent_tools_enabled is False
    assert child.allowed_tools == ["read", "glob"]
    assert child_conversation["visibility"] == "hidden"
    assert store_service.get_agent_run("run_child_sub")["parent_run_id"] == "run_parent_sub"


def test_subagent_result_is_proactively_injected_into_parent_context(tmp_path):
    initialize_isolated_runtime(tmp_path)
    parent = session_service.get_or_create("sess_parent_result")
    store_service.create_agent_run(
        run_id="run_parent_result",
        session_id=parent.session_id,
        status="running",
    )
    store_service.create_subagent(
        subagent_id="subagent_result",
        workspace_id=parent.workspace_id,
        parent_run_id="run_parent_result",
        parent_session_id=parent.session_id,
        child_session_id="sess_child_result",
        name="researcher",
        task="research",
        latest_run_id="run_child_result",
    )

    asyncio.run(
        subagent_service._inject_result(
            parent_run_id="run_parent_result",
            parent_session_id=parent.session_id,
            subagent_id="subagent_result",
            latest_run_id="run_child_result",
            name="researcher",
            status="completed",
            result_text="found the answer",
        )
    )

    injected = parent.messages[-1]
    event_types = [event["type"] for event in store_service.list_agent_run_events("run_parent_result")]
    assert injected["kind"] == "subagent_result"
    assert injected["subagent_id"] == "subagent_result"
    assert "found the answer" in injected["content"]
    assert "subagent_result_ready" in event_types
    assert "subagent_completed" in event_types


def test_host_explicit_conversation_rebind_preserves_identity_with_changed_key(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    original = client.post("/api/v1/host/conversations", headers=headers, json={
        "external_user_id": "owner", "conversation_key": "old-key",
    }).json()["data"]
    rebound = client.post("/api/v1/host/conversations", headers=headers, json={
        "external_user_id": "owner", "conversation_key": "changed-key",
        "conversation_id": original["conversation_id"], "session_id": original["session_id"],
    })
    assert rebound.status_code == 200
    assert rebound.json()["data"]["conversation_id"] == original["conversation_id"]
    assert rebound.json()["data"]["session_id"] == original["session_id"]
    denied = client.post("/api/v1/host/conversations", headers=headers, json={
        "external_user_id": "other-user", "conversation_id": original["conversation_id"],
        "session_id": original["session_id"],
    })
    assert denied.status_code == 400
    missing = client.post("/api/v1/host/conversations", headers=headers, json={
        "external_user_id": "owner", "conversation_id": "missing", "conversation_key": "changed-key",
    })
    assert missing.status_code == 400


def test_host_run_recovery_identity_comes_from_owned_conversation(tmp_path):
    initialize_isolated_runtime(tmp_path)
    platform = create_platform()
    conversation = store_service.create_conversation(session_id="recovery-session", title="Recovery", host_name="WeLink", platform_id=platform["platform_id"],
        external_user_id="owner", conversation_key="original-key")
    store_service.create_agent_run(run_id="recovery-run", session_id="recovery-session",
        conversation_id=conversation["conversation_id"], status="completed")
    run = host_control_service.get_run(platform=platform, run_id="recovery-run")
    assert run["external_user_id"] == "owner"
    assert run["conversation_key"] == "original-key"
    assert run["session_id"] == "recovery-session"
    with pytest.raises(LookupError):
        host_control_service.get_run(platform=create_platform("other-platform"), run_id="recovery-run")
