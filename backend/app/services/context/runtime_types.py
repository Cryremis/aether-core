# backend/app/services/context/runtime_types.py
"""上下文运行时共享类型。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

# 重导出: app/services/context/__init__.py 通过本模块转发此常量(勿删,静态分析视为未使用)
from app.services.session_types import CONTEXT_MESSAGE_SCHEMA_VERSION as CONTEXT_MESSAGE_SCHEMA_VERSION

__all__ = ["CONTEXT_MESSAGE_SCHEMA_VERSION"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_message_id(prefix: str = "msg") -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class ContextEventType(str, Enum):
    Status = "context_status"
    Warning = "context_warning"
    Compacted = "context_compacted"
    Recovered = "context_recovered"
    Blocked = "context_blocked"


class CompactionStrategyName(str, Enum):
    NoOp = "noop"
    ToolResultTruncate = "tool_result_truncate"
    MicroCompact = "micro_compact"
    TranscriptSummary = "transcript_summary"
    ReactiveOverflow = "reactive_overflow"
    HardFail = "hard_fail"


@dataclass
class ContextSessionState:
    session_id: str
    model_id: str = ""
    context_window: int = 200_000
    budget_source: str = "catalog_or_fallback"
    effective_window: int = 180_000
    output_reserve: int | None = None
    target_input_tokens: int = 144_000
    compact_target_tokens: int = 117_000
    warning_threshold: int = 147_000
    error_threshold: int = 147_000
    blocking_limit: int = 177_000
    last_known_token_estimate: int = 0
    percent_used: float = 0.0
    last_api_usage: dict[str, int] = field(default_factory=dict)
    last_usage_semantics: str = "auto"
    recent_input_growth: list[int] = field(default_factory=list)
    compaction_count: int = 0
    consecutive_compaction_failures: int = 0
    last_compaction_at: str | None = None
    last_compaction_attempt_at: str | None = None
    last_compaction_strategy: str | None = None
    last_boundary_message_id: str | None = None
    reactive_retry_count: int = 0
    token_calibration_factor: float = 1.0
    last_heuristic_token_estimate: int = 0
    version: int = 1

    @classmethod
    def from_dict(cls, session_id: str, payload: dict[str, Any] | None) -> "ContextSessionState":
        if not payload:
            return cls(session_id=session_id)
        allowed = {field.name for field in cls.__dataclass_fields__.values()}
        data = {key: value for key, value in payload.items() if key in allowed}
        data["session_id"] = session_id
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "model_id": self.model_id,
            "context_window": self.context_window,
            "budget_source": self.budget_source,
            "effective_window": self.effective_window,
            "output_reserve": self.output_reserve,
            "target_input_tokens": self.target_input_tokens,
            "compact_target_tokens": self.compact_target_tokens,
            "warning_threshold": self.warning_threshold,
            "error_threshold": self.error_threshold,
            "blocking_limit": self.blocking_limit,
            "last_known_token_estimate": self.last_known_token_estimate,
            "percent_used": self.percent_used,
            "last_api_usage": dict(self.last_api_usage),
            "last_usage_semantics": self.last_usage_semantics,
            "recent_input_growth": list(self.recent_input_growth),
            "compaction_count": self.compaction_count,
            "consecutive_compaction_failures": self.consecutive_compaction_failures,
            "last_compaction_at": self.last_compaction_at,
            "last_compaction_attempt_at": self.last_compaction_attempt_at,
            "last_compaction_strategy": self.last_compaction_strategy,
            "last_boundary_message_id": self.last_boundary_message_id,
            "reactive_retry_count": self.reactive_retry_count,
            "token_calibration_factor": self.token_calibration_factor,
            "last_heuristic_token_estimate": self.last_heuristic_token_estimate,
            "version": self.version,
        }


@dataclass(frozen=True)
class ContextEvent:
    type: ContextEventType
    payload: dict[str, Any]


@dataclass
class CompactionPlan:
    strategy: CompactionStrategyName
    estimated_tokens_before: int
    estimated_tokens_after: int
    estimated_tokens_saved: int
    messages_affected: int
    reason: str
    integrity_risk: str = "low"
    reversible: bool = True
    requires_llm_summary: bool = False


@dataclass
class PreparedContext:
    messages: list[dict[str, Any]]
    state: ContextSessionState
    events: list[ContextEvent] = field(default_factory=list)
    compacted: bool = False
    ephemeral_warning: bool = False
    plan: CompactionPlan | None = None


class ContextIntegrityError(RuntimeError):
    """历史协议不合法；不能通过压缩或删除必要消息来修复。"""


class ContextOverflowError(RuntimeError):
    def __init__(self, message: str, *, state: ContextSessionState, token_estimate: int,
                 reason: str = "over_budget"):
        super().__init__(message)
        self.state = state
        self.token_estimate = token_estimate
        self.reason = reason

    def public_payload(self) -> dict[str, Any]:
        return {
            "message": str(self),
            "reason": self.reason,
            "estimated_tokens": self.token_estimate,
            "context_window": self.state.context_window,
            "effective_window": self.state.effective_window,
            "blocking_limit": self.state.blocking_limit,
            "suggestion": "请拆分长消息或附件，或检查部署窗口与输出额度。",
        }
