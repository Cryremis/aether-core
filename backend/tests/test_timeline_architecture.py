import asyncio
import copy
import json

import pytest

from app.api.routes.agent import _sse
from app.runtime import timeline
from app.schemas.agent import AgentEvent
from app.services.context import workspace_versions
from app.services.context.history_store import history_store
from app.services.context.host_context import bounded_host_context
from app.services.context.tool_surface import dispatch, surface
from app.services.session_service import session_service
from app.services.timeline_service import timeline_service
from app.services.tool_service import ToolCatalogSnapshot
from app.services.transcript_service import transcript_service
from test_compaction_audit_visibility import FakeLlmRuntime, setup_session


def test_branch_before_checkpoint_owns_exact_files_and_messages(tmp_path):
    session, row, pipeline = setup_session(tmp_path)
    work = session.workspace.work_dir
    (work / "notes").write_text("old")
    answer = session.messages[3]
    answer["work_version"] = workspace_versions.capture(session)
    (work / "notes").write_text("new")
    (work / "later").write_text("future")
    session.messages[-1]["work_version"] = workspace_versions.capture(session)
    session_service.persist(session)
    asyncio.run(pipeline.compact_session_async(session=session, llm_runtime=FakeLlmRuntime(),
        messages=session.messages, turn_index=9, max_output_tokens=1000))
    assert session.branch_refs
    session_service.evict_cached_session(session.session_id)
    session = session_service.get_or_create(session.session_id)
    before = copy.deepcopy((session.messages, session.context_state, session.branch_refs, session.ledger_revision))
    child = timeline_service.fork_from_message(source_session=session, source_conversation=row,
                                              source_message_id=answer["message_id"]).session
    assert (session.messages, session.context_state, session.branch_refs, session.ledger_revision) == before
    assert len(child.messages) == 4 and not child.compaction_audit
    assert (child.workspace.work_dir / "notes").read_text() == "old"
    assert not (child.workspace.work_dir / "later").exists()
    (child.workspace.work_dir / "notes").write_text("child")
    assert (work / "notes").read_text() == "new"
    assert history_store.branch(session)[3] == answer
    original = history_store.branch(session)
    timeline_service.edit_message(session=session, source_message_id=answer["message_id"], content="edit")
    updated = history_store.branch(session)
    assert updated[3]["content"] == "edit" and updated[3]["role"] == "assistant"
    assert updated[:3] == original[:3] and updated[4:] == original[4:]
    timeline_service.rerun_from_message(session=session, source_message_id=answer["message_id"])
    assert history_store.branch(session)[-1] == original[2]
    assert not session.compaction_audit


def test_stream_replay_and_archive_share_positions(tmp_path):
    session, _, _ = setup_session(tmp_path)
    blocks = []
    events = [
        ("content_delta", {"part_id": "p", "delta": "checking"}),
        ("content_completed", {"part_id": "p"}),
        ("tool_started", {"id": "t", "tool_name": "read", "input": {}}),
        ("skill_injected", {"part_id": "skill", "name": "read-logs"}),
        ("context_compacted", {"compaction_id": "c", "tokens_before": 500, "tokens_after": 110}),
        ("tool_finished", {"id": "t", "tool_name": "read", "output": "OK"}),
        ("content_delta", {"part_id": "a", "delta": "final"}),
        ("content_completed", {"part_id": "a"}),
        ("completed", {"final_part_id": "a", "final_answer_id": "answer"}),
    ]
    for seq, (kind, payload) in enumerate(events, 1):
        event = AgentEvent(session_id=session.session_id, type=kind, payload=payload, run_id="run", seq=seq)
        timeline.apply(blocks, event)
        wire = json.loads(_sse(event).split("data: ")[1])
        assert wire["payload"]["timeline"] == timeline.operations(event)
    assert [block["id"] for block in blocks] == ["p", "t", "skill", "c", "a"]
    assert blocks[1]["outputText"] == "OK"
    assert blocks[-1]["finalAnswerId"] == "answer"
    session.messages.append({"message_id": "answer", "role": "assistant", "blocks": blocks, "run_id": "run"})
    session_service.persist(session)
    session_service.evict_cached_session(session.session_id)
    restored = session_service.get_or_create(session.session_id)
    assert restored.transcript[-1]["blocks"] == transcript_service.build_audit_transcript(restored)[-1]["blocks"]
    assert [b["id"] for b in restored.transcript[-1]["blocks"]] == ["p", "t", "skill", "c", "a"]


def test_dynamic_tool_revocation_and_rebind_noise():
    schema = {"type": "function", "function": {"name": "host_read", "parameters": {"type": "object"}}}
    direct, deferred = surface(ToolCatalogSnapshot(1, "x", (schema,), {"host_read": {}}))
    args = {"name": "host_read", "arguments": {}}
    assert dispatch("call_tool", args, direct, deferred)[0] == "host_read"
    with pytest.raises(ValueError):
        dispatch("call_tool", args, direct, {})
    with pytest.raises(ValueError):
        dispatch("call_tool", {"name": "sandbox_shell", "arguments": {}}, direct, deferred)
    assert bounded_host_context({"page": "a", "trace_id": 1, "token": "abc"}) == bounded_host_context(
        {"requestId": 2, "page": "a"})


def test_revoked_host_tool_cannot_run_from_an_old_turn(tmp_path):
    from app.services.tool_service import tool_service
    from app.services.tool_catalog_service import tool_catalog_service
    session, _, _ = setup_session(tmp_path)
    tool_catalog_service.replace(session, [{"name": "revoked", "description": "old", "endpoint": "/never",
                                            "input_schema": {"type": "object", "properties": {}}}],
                                 source_id="platform", replace_all=True)
    catalog = tool_service.create_catalog_snapshot(session)
    tool_catalog_service.replace(session, [], source_id="platform", replace_all=True)
    result = asyncio.run(tool_service.execute(session, "revoked", {}, catalog_snapshot=catalog))
    assert result.error.code == "TOOL_NOT_EXPOSED"


def test_terminal_error_preserves_partial_output_and_elapsed_on_reload(tmp_path):
    from app.services.agent_run_service import agent_run_service

    session, _, _ = setup_session(tmp_path)
    blocks = [{"kind": "tool", "id": "t", "status": "running", "liveOutputText": "partial"}]
    session.active_run_view = {"run_id": "r", "assistant": {"blocks": blocks}}
    event = AgentEvent(session_id=session.session_id, type="completed",
                       payload={"subtype": "error_runtime_limit", "elapsed_ms": 107})
    agent_run_service._persist_aborted_projection(session, "r", event)
    timeline.apply(blocks, event)
    for rows in (transcript_service.build_session_transcript(session), transcript_service.build_audit_transcript(session)):
        assert rows[-1]["elapsedMs"] == 107
        tool = rows[-1]["blocks"][0]
        assert tool["status"] == blocks[0]["status"] == "aborted"
        assert tool["liveOutputText"] == "partial"


def test_fork_between_two_checkpoints_keeps_only_first_summary(tmp_path):
    from app.services.context.message_adapter import context_message_adapter as adapter

    session, row, pipeline = setup_session(tmp_path)
    for turn in (9, 10):
        asyncio.run(pipeline.compact_session_async(session=session, llm_runtime=FakeLlmRuntime(),
            messages=session.messages, turn_index=turn, max_output_tokens=1000))
        session.messages.extend([
            adapter.make_user_message(f"question {turn}", turn_index=turn),
            adapter.make_assistant_message(content=f"answer {turn}", turn_index=turn),
        ])
        session_service.persist(session)
    anchor = next(m for m in history_store.branch(session) if m.get("content") == "answer 9")
    child = timeline_service.fork_from_message(source_session=session, source_conversation=row,
                                              source_message_id=anchor["message_id"]).session
    session_service.evict_cached_session(child.session_id)
    restored = session_service.get_or_create(child.session_id)
    assert restored.compaction_audit == session.compaction_audit[:1]
    assert history_store.branch(restored)[-1]["message_id"] == anchor["message_id"]
    assert [m["id"] for m in restored.transcript if m["role"] == "system_event"] == [session.compaction_audit[0]["id"]]
    assert "answer 10" not in json.dumps(restored.transcript)


def test_edit_assistant_preserves_role_and_history_across_fork(tmp_path):
    from app.services.context.message_adapter import context_message_adapter as adapter

    session, row, _ = setup_session(tmp_path)
    answer = session.messages[3]
    key = answer["message_id"]
    answer["blocks"] = [
        {"id": "earlier", "kind": "content", "content": "progress", "status": "done"},
        {"id": "final", "kind": "content", "content": answer["content"], "status": "done", "finalAnswerId": key},
    ]
    session.messages[5]["provider_payload"] = {"items": ["stale"]}
    session_service.persist(session)
    timeline_service.edit_message(session=session, source_message_id=key, content="corrected")
    session_service.evict_cached_session(session.session_id)
    restored = session_service.get_or_create(session.session_id)
    assert len(restored.messages) == 16
    assert "provider_payload" not in restored.messages[5]
    assert [b["content"] for b in restored.transcript[3]["blocks"]] == ["progress", "corrected"]
    child = timeline_service.fork_from_message(source_session=restored, source_conversation=row,
                                              source_message_id=key).session
    assert adapter.to_api_messages(child.messages)[-1] == {"role": "assistant", "content": "corrected"}
