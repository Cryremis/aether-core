from __future__ import annotations

from app.services.transcript_service import transcript_service


def test_transcript_service_merges_tool_result_into_assistant_tool_block():
    messages = [
        {
            "role": "user",
            "content": "run command",
            "message_id": "m_user",
            "visible_in_transcript": True,
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "sandbox_shell",
                        "arguments": '{"command":"echo hi"}',
                    },
                }
            ],
            "blocks": [
                {
                    "id": "call_1",
                    "kind": "tool",
                    "title": "sandbox_shell",
                    "meta": "bash",
                    "argumentsText": '{"command":"echo hi"}',
                    "outputText": "",
                    "status": "running",
                }
            ],
            "visible_in_transcript": False,
            "message_id": "m_assistant_hidden",
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "tool_name": "sandbox_shell",
            "content": '{"stdout":"hi\\n","aborted":false}',
            "message_id": "m_tool",
            "visible_in_transcript": True,
        },
        {
            "role": "assistant",
            "content": "done",
            "blocks": [
                {"id": "content_1", "kind": "content", "content": "done", "status": "done"},
                {"id": "elapsed_1", "kind": "elapsed", "elapsed_ms": 120},
            ],
            "message_id": "m_assistant_final",
            "visible_in_transcript": True,
        },
    ]

    transcript = transcript_service.build_persisted_transcript(messages)

    assert len(transcript) == 2
    assert transcript[0]["role"] == "user"
    assert transcript[1]["role"] == "assistant"
    assert transcript[1]["blocks"][0]["kind"] == "content"
    assert transcript[1]["elapsedMs"] == 120


def test_transcript_service_uses_canonical_display_for_sandbox_shell_alias():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "sandboxshell",
                        "arguments": '{"command":"npm run build","shell":"bash"}',
                    },
                }
            ],
            "message_id": "m_assistant_hidden",
            "visible_in_transcript": True,
        }
    ]

    transcript = transcript_service.build_persisted_transcript(messages)
    assert len(transcript) == 1
    block = transcript[0]["blocks"][0]
    assert block["kind"] == "tool"
    assert block["title"] == "sandboxshell"
    assert block["toolName"] == "sandboxshell"
    assert block["meta"] == "bash"


def test_transcript_service_does_not_duplicate_tool_card_when_tool_result_arrives_before_visible_assistant():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {
                        "name": "sandbox_shell",
                        "arguments": '{"command":"echo hi","shell":"bash"}',
                    },
                }
            ],
            "visible_in_transcript": False,
        },
        {
            "role": "tool",
            "tool_call_id": "call_a",
            "tool_name": "sandbox_shell",
            "content": '{"stdout":"hi\\n","aborted":false}',
            "visible_in_transcript": True,
        },
        {
            "role": "assistant",
            "content": "done",
            "blocks": [
                {"id": "reasoning_1", "kind": "reasoning", "content": "thinking"},
                {
                    "id": "call_a",
                    "kind": "tool",
                    "title": "echo",
                    "meta": "bash",
                    "argumentsText": '{"command":"echo hi","shell":"bash"}',
                    "outputText": "",
                    "status": "running",
                },
                {"id": "content_1", "kind": "content", "content": "done", "status": "done"},
            ],
            "visible_in_transcript": True,
        },
    ]

    transcript = transcript_service.build_persisted_transcript(messages)
    assert len(transcript) == 1
    assistant = transcript[0]
    tool_blocks = [block for block in assistant["blocks"] if block.get("kind") == "tool"]
    assert len(tool_blocks) == 1
    assert "stdout" in tool_blocks[0]["outputText"]
    assert tool_blocks[0]["status"] == "done"


def test_transcript_service_does_not_prepend_orphan_shell_before_reasoning_block():
    messages = [
        {
            "role": "tool",
            "tool_call_id": "call_x",
            "tool_name": "sandbox_shell",
            "content": '{"stdout":"only-once\\n","aborted":false}',
            "visible_in_transcript": True,
        },
        {
            "role": "assistant",
            "content": "after tool",
            "blocks": [
                {"id": "reasoning_1", "kind": "reasoning", "content": "thinking first"},
                {"id": "content_1", "kind": "content", "content": "after tool", "status": "done"},
            ],
            "visible_in_transcript": True,
        },
    ]

    transcript = transcript_service.build_persisted_transcript(messages)
    assert len(transcript) == 1
    # first visible assistant item should remain the reasoning/content message
    assert transcript[0]["role"] == "assistant"
    assert transcript[0]["blocks"][0]["kind"] == "reasoning"
    # orphan tool result is dropped to avoid dangling shell cards in refreshed transcript


def test_transcript_service_preserves_runtime_notice_block():
    messages = [
        {
            "role": "assistant",
            "content": "runtime settled",
            "blocks": [
                {
                    "id": "notice_1",
                    "kind": "runtime_notice",
                    "eventType": "runtime_recreated",
                    "title": "沙箱已重建",
                    "detail": "配置变化",
                },
                {"id": "content_1", "kind": "content", "content": "runtime settled", "status": "done"},
            ],
            "message_id": "m_runtime",
            "visible_in_transcript": True,
        }
    ]

    transcript = transcript_service.build_persisted_transcript(messages)
    assert len(transcript) == 1
    assert transcript[0]["role"] == "assistant"
    assert transcript[0]["blocks"][0]["kind"] == "runtime_notice"
    assert transcript[0]["blocks"][0]["eventType"] == "runtime_recreated"


def test_transcript_service_preserves_elicitation_response_message():
    messages = [
        {
            "role": "elicitation_response",
            "message_id": "m_elicitation_1",
            "request_id": "ask_123",
            "title": "请选择部署策略",
            "summary": "已提交给 AI，接下来会按你的回答继续执行",
            "answers": [
                {
                    "id": "q_env",
                    "header": "环境",
                    "value": "生产环境",
                },
                {
                    "id": "q_note",
                    "header": "备注",
                    "value": "灰度发布",
                },
            ],
            "visible_in_transcript": True,
        }
    ]

    transcript = transcript_service.build_persisted_transcript(messages)
    assert len(transcript) == 1
    assert transcript[0]["role"] == "elicitation_response"
    assert transcript[0]["id"] == "m_elicitation_1"
    assert transcript[0]["request_id"] == "ask_123"
    assert transcript[0]["title"] == "请选择部署策略"
    assert transcript[0]["summary"] == "已提交给 AI，接下来会按你的回答继续执行"
    assert transcript[0]["answers"][0]["header"] == "环境"
    assert transcript[0]["answers"][0]["value"] == "生产环境"


def test_transcript_service_keeps_committed_message_identity_stable():
    messages = [
        {
            "role": "user",
            "content": "first",
            "message_id": "m_user_1",
            "visible_in_transcript": True,
        },
        {
            "role": "assistant",
            "content": "done",
            "message_id": "m_assistant_1",
            "visible_in_transcript": True,
        },
    ]

    transcript = transcript_service.build_persisted_transcript(messages)

    assert transcript[0]["id"] == "m_user_1"
    assert transcript[0]["role"] == "user"
    assert transcript[0]["content"] == "first"


def test_transcript_service_preserves_message_timestamps():
    messages = [
        {
            "role": "user",
            "content": "hello",
            "message_id": "m_user",
            "timestamp": "2026-10-22T07:36:29.049440+00:00",
            "visible_in_transcript": True,
        },
        {
            "role": "assistant",
            "content": "hi",
            "message_id": "m_assistant",
            "timestamp": "2026-10-22T07:36:31.049440+00:00",
            "visible_in_transcript": True,
        },
        {
            "role": "user",
            "content": "legacy",
            "message_id": "m_legacy_user",
            "visible_in_transcript": True,
        },
    ]

    transcript = transcript_service.build_persisted_transcript(messages)

    assert transcript[0]["timestamp"] == "2026-10-22T07:36:29.049440+00:00"
    assert transcript[1]["timestamp"] == "2026-10-22T07:36:31.049440+00:00"
    assert transcript[2]["timestamp"] is None


def test_transcript_service_builds_assistant_item_from_blocks():
    item = transcript_service.assistant_item_from_blocks(
        message_id="assistant_live_1",
        blocks=[
            {"id": "reasoning_1", "kind": "reasoning", "content": "thinking"},
            {"id": "content_1", "kind": "content", "content": "done", "status": "done"},
            {
                "id": "tool_1",
                "kind": "tool",
                "title": "echo",
                "meta": "bash",
                "argumentsText": '{"command":"echo hi"}',
                "outputText": '{"stdout":"hi"}',
                "status": "done",
            },
            {"id": "elapsed_1", "kind": "elapsed", "elapsed_ms": 123},
        ],
        elapsed_ms=None,
        streaming=False,
    )

    assert item["id"] == "assistant_live_1"
    assert item["role"] == "assistant"
    assert item["elapsedMs"] == 123
    assert item["blocks"][0]["kind"] == "reasoning"
    assert item["blocks"][1]["kind"] == "content"
    assert item["blocks"][2]["kind"] == "tool"
