"""真实压缩管线，只有模型响应使用离线替身。"""
import asyncio
from dataclasses import replace

import pytest

from app.core.config import settings
from app.runtime.engine import agent_engine
from app.services.context.epoch import rebase_context
from app.services.context.message_adapter import context_message_adapter as adapter
from app.services.context.runtime_types import ContextIntegrityError
from app.services.context.summarizer import CompactionSummaryError, compaction_summarizer
from app.services.session_types import AgentSession
from app.services.tool_service import tool_service
from test_context_compaction import make_pipeline
from test_llm_client import make_runtime_config


def runtime(window=128000):
    return replace(make_runtime_config(), sampling={"context_window": window, "max_output_tokens": 2048})


def test_default_budget_is_runtime_only(monkeypatch):
    monkeypatch.setattr(settings, "context_agent_budget_enabled", False)
    session = AgentSession("quiet")
    schemas = tool_service.list_tool_schemas(session)
    assert "get_context_remaining" not in {s["function"]["name"] for s in schemas}
    cached = [tool_service.get_context_compact_schema(), {"function": {"name": "get_context_remaining"}}]
    assert agent_engine._tools_for_context_budget(session, cached) == []
    for tool in cached:
        result = asyncio.run(tool_service.execute(session, tool["function"]["name"], {}))
        assert result.status != "success"
    p = make_pipeline()
    monkeypatch.setattr(p.budget.config, "warning_ratio", 0.001)
    messages = [adapter.make_user_message("问" * 600, turn_index=1),
                adapter.make_internal_user_message("stale budget", kind="context_budget", turn_index=1)]
    prepared = p.prepare_for_llm(session=session, messages=messages, llm_runtime=runtime(),
                                 allow_soft_compaction=False, turn_index=1)
    assert prepared.state.last_known_token_estimate > prepared.state.warning_threshold
    assert not prepared.ephemeral_warning
    assert [m["content"] for m in prepared.messages] == [messages[0]["content"]]


@pytest.mark.parametrize("window", [128000, 1048576])
def test_long_prompt_and_skill_survive_22_checkpoints(monkeypatch, window):
    rule = "开头" + "甲" * 15000 + "只给顺序，禁止启动" + "乙" * 15000 + "结尾"
    skill = "Base directory for this skill: /workspace/.aether/skills/digest"
    session = AgentSession("repeat", messages=[
        adapter.make_user_message(rule, turn_index=1),
        adapter.make_internal_user_message(skill, kind="skill_context", turn_index=1),
        adapter.make_user_message("并发从16改为32", turn_index=2),
    ])
    seen = []

    async def summarize(messages, config):
        seen.append([m["content"] for m in messages])
        return "【目标】实验【约束与事实】只读【已完成与证据】实测16【待办与疑问】核验"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    p = make_pipeline()
    for turn in range(3, 25):
        session.messages.extend([
            adapter.make_assistant_message(content="旧报告" * 2000, turn_index=turn),
            adapter.make_user_message("接着上一步", turn_index=turn),
            adapter.make_assistant_message(content=f"方案版本{turn}", turn_index=turn),
        ])
        prepared = asyncio.run(p.compact_session_async(session=session, messages=session.messages,
            llm_runtime=runtime(window), turn_index=turn, cause="user_command"))
        contents = [m["content"] for m in prepared.messages]
        assert contents.count(rule) == contents.count(skill) == 1
        assert "并发从16改为32" in contents and f"方案版本{turn}" in contents
        assert prepared.plan.requires_llm_summary
        assert sum(bool(m.get("is_compact_summary")) for m in session.messages) == 1
    assert len(seen) == 22 and rule in seen[-1]
    assert "旧报告" * 2000 in seen[0]


def test_epoch_does_not_clip_user_or_skill():
    text = "a" * 50000 + "must keep" + "b" * 50000
    session = AgentSession("switch", messages=[adapter.make_user_message(text, turn_index=1),
        adapter.make_internal_user_message(text, kind="skill_context", turn_index=1)])
    for _ in range(2):
        rebase_context(session, reason="switch")
        assert [m["content"] for m in session.messages] == [text, text]


def test_partial_chunks_are_never_reported_as_complete(monkeypatch):
    async def complete(*args):
        return {"content": "【目标】a【约束与事实】b【已完成与证据】c【待办与疑问】d"}

    monkeypatch.setattr("app.services.llm_client.llm_client.create_chat_completion", complete)
    config = runtime(12000)
    config = replace(config, sampling={**config.sampling, "compaction_max_calls": 1})
    with pytest.raises(CompactionSummaryError, match="COMPACTION_SUMMARY_INCOMPLETE"):
        asyncio.run(compaction_summarizer.summarize([{"role": "user", "content": "长" * 30000}], config))


def test_stale_summary_cannot_replace_updated_session(monkeypatch):
    session = AgentSession("stale", messages=[adapter.make_user_message("任务", turn_index=1),
        adapter.make_assistant_message(content="旧" * 5000, turn_index=1)])

    async def summarize(*args):
        session.messages.append(adapter.make_user_message("停止", turn_index=2))
        raise TimeoutError

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    with pytest.raises(ContextIntegrityError):
        asyncio.run(make_pipeline().compact_session_async(session=session, messages=session.messages,
            llm_runtime=runtime(), turn_index=2))
    assert session.messages[-1]["content"] == "停止"
    assert not session.compaction_audit


def test_cached_growth_is_counted_once_and_reset_on_model_switch():
    pipeline = make_pipeline()
    session = AgentSession("growth")
    model = replace(runtime(), api_format="anthropic-messages")
    for step in range(5):
        state = pipeline.update_api_usage(session, {
            "input_tokens": 100 + step, "cache_read_input_tokens": 8000,
        }, runtime=model)
    assert state.recent_input_growth == [1] * 4
    state.recent_input_growth = [1000000] * 4
    pipeline._refresh_state_thresholds(state, model.model, 2048, runtime=model)
    assert 0 < state.target_input_tokens < state.warning_threshold < state.effective_window
    pipeline._refresh_state_thresholds(state, "other", 2048)
    assert not state.recent_input_growth and not state.last_api_usage


def test_checkpoint_reads_exact_version_after_edit_and_prune(tmp_path, monkeypatch):
    from app.services.context.history_store import history_store
    from test_context_compaction import initialize_store, seed_history

    initialize_store(tmp_path)
    p = make_pipeline()
    session = AgentSession("exact-version")
    seed_history(session)
    adapter.normalize_session(session)
    history_store.capture(session.session_id, {"messages": session.messages})
    original = next(m for m in session.messages if m["role"] == "tool")
    session.messages, count = p._prune_history(session.messages, keep_recent=1, runtime=runtime(), tools=[])
    assert count
    history_store.capture(session.session_id, {"messages": session.messages})

    async def summarize(*args):
        return "交接"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    asyncio.run(p.compact_session_async(session=session, messages=session.messages,
        llm_runtime=runtime(), turn_index=10, cause="user_command"))
    assert session.messages[0]["compression_meta"]["source_versions"]
    history_store.capture(session.session_id, {"messages": [{**original, "content": "later revision"}]})
    restored = history_store.expand_history(session.session_id, session.messages)
    assert [m for m in restored if m.get("message_id") == original["message_id"]] == [original]


def test_soft_timeout_preserves_window_and_backs_off(monkeypatch):
    pipeline = make_pipeline()
    monkeypatch.setattr(pipeline.budget.config, "warning_ratio", 0.01)
    original = [adapter.make_user_message("要求", turn_index=1),
                adapter.make_assistant_message(content="可用原文" * 2000, turn_index=1)]
    session = AgentSession("soft", messages=list(original))
    calls = []

    async def timeout(*args):
        calls.append(1)
        raise TimeoutError

    monkeypatch.setattr(compaction_summarizer, "summarize", timeout)
    for _ in range(2):
        prepared = asyncio.run(pipeline.prepare_for_llm_async(session=session, messages=session.messages,
            llm_runtime=runtime(), turn_index=2))
        assert not prepared.compacted and session.messages == original
        assert prepared.messages[-1]["content"] == original[-1]["content"]
    assert calls == [1] and not session.compaction_audit


def test_manual_compact_is_idempotent_when_last_answer_is_omitted(monkeypatch):
    from app.services.context.runtime_types import ContextOverflowError

    async def summarize(*args):
        return "压缩结果"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    pipeline = make_pipeline()
    session = AgentSession("manual", messages=[adapter.make_user_message("要求", turn_index=1),
        adapter.make_assistant_message(content="很长的报告" * 2000, turn_index=1)])

    def compact():
        return asyncio.run(pipeline.compact_session_async(session=session, messages=session.messages,
            llm_runtime=runtime(), turn_index=2, cause="user_command"))

    assert compact().compacted
    with pytest.raises(ContextOverflowError, match="已压缩"):
        compact()
    assert len(session.compaction_audit) == 1


def test_latest_tool_batch_survives_semantic_compaction(monkeypatch):
    async def summarize(*args):
        return "实测结果见工具回执"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    batch = [adapter.make_assistant_message(content="", turn_index=2, tool_calls=[
        {"id": key, "type": "function", "function": {"name": "test", "arguments": "{}"}}
        for key in ["a", "b"]])]
    batch.extend(adapter.make_tool_message(tool_call_id=key, content=key + "实测 16",
        tool_name="test", turn_index=2) for key in ["a", "b"])
    session = AgentSession("results", messages=[
        adapter.make_user_message("目标", turn_index=1),
        adapter.make_assistant_message(content="旧进度" * 2000, turn_index=1),
        adapter.make_user_message("改成32", turn_index=2), *batch])
    asyncio.run(make_pipeline().compact_session_async(session=session, messages=session.messages,
        llm_runtime=runtime(), turn_index=2, cause="user_command"))
    assert session.messages[-3:] == batch


def test_permission_change_invalidates_summary(monkeypatch):
    session = AgentSession("permissions", allowed_tools=["run"], messages=[
        adapter.make_user_message("只读", turn_index=1),
        adapter.make_assistant_message(content="旧进度" * 2000, turn_index=1)])

    async def summarize(*args):
        session.allowed_tools.clear()
        return "无效"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    with pytest.raises(ContextIntegrityError):
        asyncio.run(make_pipeline().compact_session_async(session=session, messages=session.messages,
            llm_runtime=runtime(), turn_index=2, cause="user_command"))
    assert not session.compaction_audit


def test_opaque_checkpoint_fallback_uses_archived_sources(tmp_path, monkeypatch):
    from app.services.context.history_store import history_store, source_metadata
    from app.services.context.provider_adapters import binding
    from test_context_compaction import initialize_store

    initialize_store(tmp_path)
    config = replace(runtime(), api_format="openai-responses")
    original = adapter.make_user_message("第一轮实测 16", turn_index=1)
    history_store.capture("opaque-fallback", {"messages": [original]})
    opaque = adapter.make_assistant_message(content="检查点", turn_index=1, provider_payload={
        "complete_window": True, "binding": binding(config),
        "items": [{"type": "compaction", "encrypted_content": "secret" * 5000}]})
    opaque.update(is_compact_summary=True, compression_meta=source_metadata([original]))
    session = AgentSession("opaque-fallback", messages=[opaque, adapter.make_user_message("改为32", turn_index=2)])
    seen = []

    async def summarize(messages, *args):
        seen.extend(messages)
        return "实测16，目标32"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    asyncio.run(make_pipeline().compact_session_async(session=session, messages=session.messages,
        llm_runtime=config, turn_index=2, cause="user_command"))
    assert [m["content"] for m in seen] == ["第一轮实测 16", "改为32"]
    rebase_context(session, reason="switch")
    assert "实测16，目标32" in session.messages[0]["content"]


def test_split_summary_keeps_tool_calls_with_results(monkeypatch):
    requests = []

    async def complete(config, messages, tools):
        requests.append(messages[1]["content"])
        return {"content": "【目标】a【约束与事实】b【已完成与证据】c【待办与疑问】d"}

    def compile_request(config, messages, tools, **kwargs):
        return {}, len(messages[1]["content"])

    monkeypatch.setattr("app.services.llm_client.llm_client.compile_request", compile_request)
    monkeypatch.setattr("app.services.llm_client.llm_client.create_chat_completion", complete)
    config = runtime(12000)
    messages = [adapter.make_user_message("a" * 4200, turn_index=1),
        adapter.make_user_message("next", turn_index=2),
        adapter.make_assistant_message(content="", turn_index=2, tool_calls=[
            {"id": "test-id", "type": "function", "function": {"name": "tool", "arguments": "{}"}}]),
        adapter.make_tool_message(tool_call_id="test-id", content="r" * 3000, tool_name="tool", turn_index=2)]
    asyncio.run(compaction_summarizer.summarize(messages, config))
    assert len(requests) == 2
    assert "test-id" not in requests[0] and requests[1].count("test-id") == 2


def test_one_legacy_message_does_not_expose_hidden_history(monkeypatch):
    hidden = adapter.make_user_message("不可见", turn_index=1)
    hidden["subagent_id"] = "destroyed"
    legacy = {"role": "user", "content": "可见旧消息"}
    reply = adapter.make_assistant_message(content="可见答复" * 2000, turn_index=2)
    session = AgentSession("legacy", messages=[hidden, legacy, reply])
    seen = []

    async def summarize(messages, *args):
        seen.extend(m["content"] for m in messages)
        return "交接"

    monkeypatch.setattr(compaction_summarizer, "summarize", summarize)
    asyncio.run(make_pipeline().compact_session_async(session=session, messages=[legacy, reply],
        llm_runtime=runtime(), turn_index=2, cause="user_command"))
    assert seen == [legacy["content"], reply["content"]]
    assert "不可见" not in str(session.messages)
