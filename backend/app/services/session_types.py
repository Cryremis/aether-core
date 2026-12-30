# backend/app/services/session_types.py
"""会话领域模型。

该模块只定义 AetherCore 运行时共享的会话数据结构，
避免业务模块为了引用 AgentSession 而依赖 session_service。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from app.sandbox.models import SandboxWorkspace


CONTEXT_MESSAGE_SCHEMA_VERSION = 3


@dataclass
class SessionRunContext:
    """描述一次活跃对话运行的取消状态。"""

    run_id: str
    started_at: float = field(default_factory=time.time)
    abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    partial_content: str = ""
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_task: Any | None = None
    attempt_id: str | None = None
    turn_index: int = 0
    step_id: str | None = None
    message_id: str | None = None
    continuation_of: str | None = None
    reasoning_content: str | None = None
    provider_payload: dict[str, Any] | None = None
    # 只在本次运行内保存实际系统前缀和工具投影，预算查询不重建一套不同的请求。
    context_system_messages: list[dict[str, Any]] = field(default_factory=list)
    context_tail: list[dict[str, Any]] = field(default_factory=list)
    context_tools: list[dict[str, Any]] = field(default_factory=list)

    def request_abort(self) -> None:
        self.abort_event.set()

    def is_aborted(self) -> bool:
        return self.abort_event.is_set()


@dataclass
class AgentSession:
    """AetherCore 运行时会话状态；上下文隔离，Workspace 显式引用。"""

    session_id: str
    workspace_id: str = ""
    conversation_id: str | None = None
    owner_user_id: int | None = None
    platform_id: int | None = None
    external_user_id: str | None = None
    host_name: str = ""
    baseline_root: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    # Ordered immutable records before the current model window. The branch head is independent of model checkpoints.
    branch_refs: list[list[str]] = field(default_factory=list)
    branch_pending: list[dict[str, Any]] = field(default_factory=list, repr=False)
    compaction_audit: list[dict[str, Any]] = field(default_factory=list)
    host_context: dict[str, Any] = field(default_factory=dict)
    platform_files: list[dict[str, Any]] = field(default_factory=list)
    platform_skills: list[dict[str, Any]] = field(default_factory=list)
    host_tools: list[dict[str, Any]] = field(default_factory=list)
    host_tools_revision: int = 0
    host_tools_fingerprint: str = ""
    host_tool_sources: dict[str, str] = field(default_factory=dict)
    host_tool_collections: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tool_refresh_policy: str = "static_run"
    host_skills: list[dict[str, Any]] = field(default_factory=list)
    host_system_prompts: list[dict[str, Any]] = field(default_factory=list)
    uploaded_skills: list[dict[str, Any]] = field(default_factory=list)
    session_mcp: list[dict[str, Any]] = field(default_factory=list)
    host_apis: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    uploads: list[dict[str, Any]] = field(default_factory=list)
    context_state: dict[str, Any] = field(default_factory=dict)
    provider_binding: str = ""
    context_epoch: int = 0
    frozen_system_messages: list[dict[str, Any]] = field(default_factory=list)
    frozen_tools_hash: str = ""
    frozen_history_prefix_hash: str = ""
    ledger_revision: int = 0
    admission_fingerprint: bytes | None = field(default=None, init=False, repr=False)
    transcript_revision: int = -1
    checkpoint_generation: int = field(default=0, init=False, repr=False)
    message_schema_version: int = CONTEXT_MESSAGE_SCHEMA_VERSION
    allow_network: bool = True
    disabled_capability_ids: list[str] = field(default_factory=list)
    allowed_tools: list[str] | None = None
    loaded_skill_tools: list[str] = field(default_factory=list)
    subagent_tools_enabled: bool = True
    created_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.time)
    workspace: SandboxWorkspace | None = None
    active_run: SessionRunContext | None = None
    last_abort: SessionRunContext | None = None
    active_run_view: dict[str, Any] | None = None

    def touch(self) -> None:
        self.last_access = time.time()

    def begin_run(self, run_id: str) -> SessionRunContext:
        run = SessionRunContext(run_id=run_id)
        self.active_run = run
        return run

    def get_run(self, run_id: str) -> SessionRunContext | None:
        run = self.active_run
        if run is not None and run.run_id == run_id:
            return run
        return None

    def finish_run(self, run_id: str) -> None:
        run = self.get_run(run_id)
        if run is not None:
            self.active_run = None

    def request_abort(self) -> str | None:
        run = self.active_run
        if run is None:
            return None
        run.request_abort()
        self.last_abort = SessionRunContext(
            run_id=run.run_id,
            started_at=run.started_at,
            partial_content=run.partial_content,
            tool_call_id=run.tool_call_id,
            tool_name=run.tool_name,
        )
        self.last_abort.abort_event.set()
        return run.run_id

    def current_run_id(self) -> str | None:
        return self.active_run.run_id if self.active_run is not None else None

    def is_aborted(self, run_id: str) -> bool:
        run = self.get_run(run_id)
        return run.is_aborted() if run is not None else True

    def set_partial_content(self, run_id: str, content: str) -> None:
        run = self.get_run(run_id)
        if run is not None:
            run.partial_content = content

    def get_partial_content(self, run_id: str) -> str:
        run = self.get_run(run_id)
        if run is not None:
            return run.partial_content
        if self.last_abort is not None and self.last_abort.run_id == run_id:
            return self.last_abort.partial_content
        return ""

    def mark_tool_running(self, run_id: str, *, tool_call_id: str, tool_name: str) -> None:
        run = self.get_run(run_id)
        if run is not None:
            run.tool_call_id = tool_call_id
            run.tool_name = tool_name

    def clear_tool_running(self, run_id: str) -> None:
        run = self.get_run(run_id)
        if run is not None:
            run.tool_call_id = None
            run.tool_name = None
            run.tool_task = None

    def set_tool_task(self, run_id: str, task: Any | None) -> None:
        run = self.get_run(run_id)
        if run is not None:
            run.tool_task = task

    def get_tool_task(self, run_id: str) -> Any | None:
        run = self.get_run(run_id)
        return run.tool_task if run is not None else None

    def get_abort_snapshot(self) -> SessionRunContext | None:
        return self.last_abort
