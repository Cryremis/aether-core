# backend/app/schemas/agent.py
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


class AgentChatRequest(BaseModel):
    """Agent 对话请求。"""

    message: str
    file_ids: list[str] = Field(default_factory=list, max_length=24)
    session_id: str | None = None
    allow_network: bool | None = None
    run_id: str | None = None
    replace_last_user_message: bool = False
    client_message_id: str | None = None
    reasoning_effort: str | None = None
    disabled_capability_ids: list[str] = Field(default_factory=list)


class ElicitationResponseItem(BaseModel):
    question_id: str
    selected_options: list[str] = Field(default_factory=list)
    other_text: str | None = None
    notes: str | None = None


class AgentElicitationResponseRequest(BaseModel):
    responses: list[ElicitationResponseItem] = Field(default_factory=list)
    client_message_id: str | None = None

class AgentEvent(BaseModel):
    """SSE 事件协议。"""

    type: Literal[
        "session_created",
        "reasoning_delta",
        "reasoning_completed",
        "content_delta",
        "content_completed",
        "tool_call_delta",
        "tool_call_completed",
        "tool_started",
        "tool_output_delta",
        "tool_progress",
        "tool_finished",
        "tool_catalog_changed",
        "run_started",
        "assistant_visible_started",
        "stream_retry",
        "stream_end",
        "replay_expired",
        "artifact_created",
        "files_snapshot",
        "media_notice",
        "runtime_created",
        "runtime_recreated",
        "skill_injected",
        "workboard_snapshot",
        "workboard_updated",
        "elicitation_snapshot",
        "ask_requested",
        "ask_resolved",
        "ask_cancelled",
        "message_committed",
        "context_status",
        "context_warning",
        "context_compacted",
        "context_compaction_progress",
        "context_recovered",
        "context_blocked",
        "inference_telemetry",
        "result",
        "completed",
        "error",
        "aborted",
        "run_queued",
        "run_status_changed",
        "subagent_created",
        "subagent_started",
        "subagent_status_changed",
        "subagent_result_ready",
        "subagent_completed",
        "subagent_failed",
        "handoff_started",
        "handoff_completed",
    ]
    session_id: str
    protocol_version: int = 2
    event_id: str | None = None
    turn_id: str | None = None
    step_id: str | None = None
    attempt_id: str | None = None
    message_id: str | None = None
    part_id: str | None = None
    context_epoch_id: int | None = None
    continuation_of: str | None = None
    run_id: str | None = None
    seq: int | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    payload: dict[str, Any] = Field(default_factory=dict)


class SkillCard(BaseModel):
    capability_id: str | None = None
    market_entry_id: str | None = None
    """技能卡片。"""

    name: str
    description: str
    source: Literal["built_in", "host", "platform", "user", "upload"]
    allowed_tools: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
