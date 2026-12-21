# backend/app/schemas/session.py
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.agent import SkillCard
from app.schemas.files import FileRecord
from app.services.runtime_state.models import ElicitationState, WorkboardState


class SessionSummary(BaseModel):
    """会话摘要，用于工作台初始化与宿主调试。"""

    session_id: str
    workspace_id: str = ""
    conversation_id: str | None = None
    title: str = "新对话"
    host_name: str
    message_count: int
    allow_network: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    skills: list[SkillCard] = Field(default_factory=list)
    files: list[FileRecord] = Field(default_factory=list)
    transcript_page: dict[str, Any]
    transcript: list[dict[str, Any]] = Field(default_factory=list)
    context_state: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] | None = None
    workboard: WorkboardState = Field(default_factory=lambda: WorkboardState(session_id=""))
    elicitation: ElicitationState = Field(default_factory=lambda: ElicitationState(session_id=""))
    active_run: dict[str, Any] | None = None
    cross_chat_inbox_cursor: str | None = None
    visibility: str = "normal"
    archived_at: datetime | None = None
    pinned_at: datetime | None = None
    revision: int = 0
    subagents: list[dict[str, Any]] = Field(default_factory=list)


class WorkboardUpdateRequest(BaseModel):
    items: list[dict[str, Any]] | None = None
    ops: list[dict[str, Any]] | None = None
    archive_completed: bool = False
    status: str | None = None


class TimelineForkRequest(BaseModel):
    message_id: str


class TimelineRerunRequest(BaseModel):
    message_id: str


class TimelineEditRequest(BaseModel):
    message_id: str
    before: str | None = Field(default=None, max_length=384)
    content: str
