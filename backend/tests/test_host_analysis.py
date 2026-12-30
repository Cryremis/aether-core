from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import require_platform_secret
from app.api.routes import host
from app.services import host_analysis as analysis
from app.services.llm_config_service import RuntimeLlmConfig


def test_analysis_boundaries(monkeypatch):
    app = FastAPI()
    app.include_router(host.router)
    client = TestClient(app)
    payload = {"instruction": "Summarize", "evidence": "failed"}
    assert client.post("/api/v1/host/analyze", json=payload).status_code == 401
    app.dependency_overrides[require_platform_secret] = lambda: {"platform_id": 8}
    config = RuntimeLlmConfig("platform", "litellm", "openai-compatible", "https://example.org", "x", "test",
                              extra_body={"max_tokens": 4096})
    def resolve(context):
        assert context == {"platform_id": 8}
        return config

    monkeypatch.setattr(analysis.llm_config_service, "resolve_for_conversation", resolve)
    complete = AsyncMock(return_value={"content": " finished "})
    monkeypatch.setattr(analysis.llm_client, "create_chat_completion", complete)
    assert client.post("/api/v1/host/analyze", json=payload).json()["data"]["content"] == "finished"
    runtime, messages, tools = complete.await_args.args
    assert not tools and runtime.sampling["max_output_tokens"] == 2048
    assert messages[-1] == {"role": "user", "content": "failed"}
    assert config.extra_body == {"max_tokens": 4096}
    complete.return_value = {"tool_calls": [{}], "content": "ignore"}
    assert client.post("/api/v1/host/analyze", json=payload).status_code == 502
    assert client.post("/api/v1/host/analyze", json={**payload, "evidence": "x"*16001}).status_code == 422
