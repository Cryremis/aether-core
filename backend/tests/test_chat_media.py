import asyncio
import base64
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import AuthContext, get_auth_context
from app.api.routes import agent, files
from app.runtime.engine import agent_engine
from app.services import chat_media
from app.services.context.message_adapter import context_message_adapter
from app.services.context.provider_adapters import NativeStream
from app.services.file_service import file_service
from app.services.llm_client import LlmClient
from app.services.transcript_service import transcript_service
from test_agent_engine import build_session, initialize_store
from test_llm_client import make_runtime_config


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
PATH = "work/测试 (2).png"


@pytest.fixture
def session(tmp_path):
    initialize_store(tmp_path)
    value = build_session("media_" + tmp_path.name)
    (value.workspace.root / PATH).write_bytes(base64.b64decode(PNG))
    return value


@pytest.mark.parametrize(("protocol", "kind"), [
    ("openai-compatible", "image_url"), ("openai-responses", "input_image"), ("anthropic-messages", "image"),
])
def test_image_projection_and_budget(session, protocol, kind):
    config = replace(make_runtime_config(), api_format=protocol)
    source = {"role": "user", "content": "读图", "attached_files": [PATH]}
    messages = context_message_adapter.to_api_messages([source])
    client = LlmClient()
    _, estimate = client.compile_request(config, messages, [])
    hydrated = chat_media.prepare_images(session, messages)
    payload, actual = client.compile_request(config, hydrated, [])
    data = payload.get("messages", payload.get("input"))[0]
    assert data["content"][1]["type"] == kind
    assert PATH in data["content"][0]["text"]
    assert PNG in json.dumps(data)
    assert set(data) == {"role", "content"}
    assert 1900 < actual < 3200 and abs(actual - estimate) < 100
    assert PNG not in json.dumps([source, messages])
    assert transcript_service.transcript_item_from_committed_message(source)["attached_files"] == [PATH]


def test_attachments_reject_unknown_files_and_skip_invalid_data(session):
    file_id = file_service._encode_work_file_id(PATH)
    assert chat_media.attachment_paths(session, [file_id, file_id]) == [PATH]
    for invalid in ["other", "work:invalid", file_service._encode_work_file_id("work/../logs/fake.png")]:
        with pytest.raises(ValueError):
            chat_media.attachment_paths(session, [invalid])
    (session.workspace.root / PATH).write_text("invalid")
    assert chat_media.prepare_images(session, [{"content": "", "_image_refs": [PATH]}])[0]["_images"] == []
    with pytest.raises(ValueError):
        chat_media.save_generated_image(session, "bad")


def test_model_declines_images_then_returns_generated_file(session, monkeypatch):
    requests = []

    async def stream(config, messages, tools, **kwargs):
        requests.append(kwargs["prepared_payload"])
        if len(requests) == 1:
            request = httpx.Request("POST", "http://example.com")
            response = httpx.Response(400, request=request, json={"error": {"message": "image input unsupported"}})
            raise httpx.HTTPStatusError("image input unsupported", request=request, response=response)
        yield {"choices": [{"delta": {"images": [{"image_url": {"url": "data:image/png;base64," + PNG}}]},
                            "finish_reason": "stop"}]}

    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", stream)

    async def collect():
        return [event async for event in agent_engine.stream_chat(session, "重绘", attached_files=[PATH])]

    events = asyncio.run(collect())
    assert len(requests) == 2 and PNG in json.dumps(requests[0]) and PNG not in json.dumps(requests[1])
    assert any(e.type == "media_notice" for e in events)
    assert any(e.type == "content_delta" and "](work/image-" in e.payload["delta"] for e in events)
    assert PNG not in json.dumps(session.messages)
    assert next(session.workspace.work_dir.glob("image-*.png")).read_bytes() == base64.b64decode(PNG)


def test_native_generation_requires_opt_in_and_enabled_tools():
    config = replace(make_runtime_config(), api_format="openai-responses")
    tools = [{"type": "function", "function": {"name": "example", "parameters": {"type": "object"}}}]
    client = LlmClient()
    assert len(client._payload(config, [], tools, stream=True)["tools"]) == 1
    enabled = replace(config, sampling={"deployment_profile": {"image_generation": True}})
    assert client._payload(enabled, [], tools, stream=True)["tools"][-1] == {"type": "image_generation"}
    assert "tools" not in client._payload(enabled, [], [], stream=True)


def test_responses_emits_one_image_without_replaying_binary():
    stream = NativeStream(replace(make_runtime_config(), api_format="openai-responses"))
    item = {"type": "image_generation_call", "id": "ig_1", "result": PNG}
    chunks = stream.decode({"type": "response.output_item.done", "item": item, "output_index": 0})
    chunks += stream.decode({"type": "response.completed", "response": {"output": [item]}})
    assert len(chunks) == 2 and chat_media.generated_images(chunks[0]["choices"][0]["delta"]) == [PNG]
    assert PNG not in json.dumps(chunks[-1])


def test_chat_upload_to_stream_and_rerun(session, monkeypatch):
    app = FastAPI()
    app.include_router(files.router)
    app.include_router(agent.router)
    files.store_service.create_conversation(session_id=session.session_id, title="media", host_name="test", owner_user_id=8)
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(kind="user", user=SimpleNamespace(user_id=8))
    seen = []

    async def stream(config, messages, tools, **kwargs):
        seen.append(kwargs["prepared_payload"])
        yield {"choices": [{"delta": {"content": "收到图片"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", stream)
    with TestClient(app) as client:
        upload = client.post("/api/v1/agent/files/upload", params={"session_id": session.session_id},
                             files={"upload_file": ("photo.png", base64.b64decode(PNG), "image/png")})
        file_id = upload.json()["data"]["file_id"]
        body = {"session_id": session.session_id, "message": "读图"}
        assert client.post("/api/v1/agent/chat", json={**body, "file_ids": ["bad"]}).status_code == 400
        response = client.post("/api/v1/agent/chat", json={**body, "file_ids": [file_id]})
        assert response.status_code == 200 and "work/photo.png" in response.text
        assert "收到图片" in response.text and PNG not in response.text
        assert PNG in json.dumps(seen[0])
        index = next(i for i, m in enumerate(session.messages) if m.get("attached_files"))
        session.messages = session.messages[:index + 1]
        assert agent_engine._replace_last_user_message(session, content="再看", turn_index=1)
        assert session.messages[-1]["attached_files"] == ["work/photo.png"]


def test_file_ticket_is_scoped_and_supports_ranges(session, monkeypatch):
    app = FastAPI()
    app.include_router(files.router)
    monkeypatch.setattr(files.store_service, "get_conversation_by_session", lambda sid: {"owner_user_id": 8})
    client = TestClient(app)
    path = "/api/v1/agent/files/" + file_service._encode_work_file_id(PATH)
    params = {"session_id": session.session_id}
    assert client.get(path + "/link", params=params).status_code == 401
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(kind="user", user=SimpleNamespace(user_id=8))
    params["ticket"] = client.get(path + "/link", params=params).json()["data"]["ticket"]
    app.dependency_overrides.clear()
    response = client.get(path + "/download", params=params, headers={"Range": "bytes=0-3"})
    assert response.status_code == 206 and response.content == b"\x89PNG"
    assert response.headers["content-disposition"].startswith("attachment")
    assert client.get(path + "/download", params={**params, "session_id": "another"}).status_code == 403
    assert client.get(path + "x/download", params=params).status_code == 403
    assert client.get(path + "/content", params=params).status_code == 401
