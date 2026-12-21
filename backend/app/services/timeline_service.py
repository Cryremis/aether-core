from __future__ import annotations

import copy
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.services import personal_memory
from app.services.context import workspace_versions
from app.services.context.history_store import history_store
from app.services.session_service import session_service
from app.services.session_types import AgentSession
from app.services.store import store_service
from app.services.transcript_service import transcript_service


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class TimelineForkResult:
    session: AgentSession
    conversation: dict[str, Any]
    source_message_id: str


@dataclass
class TimelineRerunResult:
    rerun_prompt: str
    action: str
    source_message_id: str
    anchor_message_id: str
    rerun_message_id: str
    truncated_count: int


class TimelineService:
    """会话时间线变更服务，统一承载 fork/rerun/edit 等分支语义。"""

    _TIMELINE_HISTORY_LIMIT = 120

    def fork_from_message(
        self,
        *,
        source_session: AgentSession,
        source_conversation: dict[str, Any],
        source_message_id: str,
    ) -> TimelineForkResult:
        history = history_store.branch(source_session)
        source_index = self._require_message_index(history, source_message_id)
        forked_messages = copy.deepcopy(history[:source_index + 1])
        if forked_messages[-1].get("work_version") == "":
            raise ValueError("该位置的工作区快照未成功，不能恢复文件")

        new_session = session_service.get_or_create()
        try:
            workspace_versions.branch(source_session, new_session, forked_messages)
            session_service.clone_host_state(source_session, new_session)
        except Exception:
            session_service.delete_session(new_session.session_id)
            raise
        new_session.messages = forked_messages
        new_session.provider_binding = source_session.provider_binding
        positions = {m.get("message_id"): index for index, m in enumerate(forked_messages)}
        new_session.compaction_audit = [copy.deepcopy(record) for record in source_session.compaction_audit
            if positions.get(record.get("after_message_id"), source_index) < source_index]
        new_session.transcript = transcript_service.build_session_transcript(new_session)
        new_session.allow_network = source_session.allow_network
        new_session.allowed_tools = copy.deepcopy(source_session.allowed_tools)
        new_session.disabled_capability_ids = list(source_session.disabled_capability_ids)
        new_session.subagent_tools_enabled = source_session.subagent_tools_enabled
        new_session.message_schema_version = source_session.message_schema_version
        new_session.active_run = None
        new_session.last_abort = None
        new_session.active_run_view = None
        session_service.persist(new_session)

        # Inherit private mode before publishing the new conversation to peer searches.
        with store_service._connect() as db:
            db.execute("""INSERT OR IGNORE INTO private_sessions(session_id,subject)
                SELECT ?,subject FROM private_sessions WHERE session_id=?""",
                (new_session.session_id, source_session.session_id))
        conversation = store_service.create_conversation(
            session_id=new_session.session_id,
            title=source_conversation.get("title") or "新对话",
            host_name=new_session.host_name or source_conversation.get("host_name") or "AetherCore",
            platform_id=source_conversation.get("platform_id"),
            owner_user_id=source_conversation.get("owner_user_id"),
            external_user_id=source_conversation.get("external_user_id"),
            external_org_id=source_conversation.get("external_org_id"),
            conversation_key=None,
            metadata=self._build_fork_metadata(source_conversation, source_session, source_message_id),
        )
        new_session.conversation_id = conversation.get("conversation_id")
        session_service.persist(new_session)
        store_service.touch_conversation(new_session.session_id, message_count=len(new_session.messages))

        self._append_timeline_event(
            new_session,
            action="fork_origin",
            payload={
                "source_session_id": source_session.session_id,
                "source_conversation_id": source_session.conversation_id,
                "source_message_id": source_message_id,
                "prefix_count": len(forked_messages),
            },
        )
        session_service.persist(new_session)

        return TimelineForkResult(
            session=new_session,
            conversation=conversation,
            source_message_id=source_message_id,
        )

    def edit_message(self, *, session: AgentSession, source_message_id: str, content: str) -> None:
        if not content.strip():
            raise ValueError("编辑后的消息不能为空。")
        history = history_store.branch(session)
        index = self._require_message_index(history, source_message_id)
        message = copy.deepcopy(history[index])
        if message.get("content") == content:
            return
        if message["role"] == "assistant" and message.get("blocks"):
            answer = next((block for block in reversed(message["blocks"])
                           if block.get("kind") == "content" and block.get("finalAnswerId") == source_message_id), None)
            if not answer:
                raise ValueError("只能编辑已完成的最终回答")
            answer["content"] = content
        message["content"] = content
        for field in ("provider_payload", "reasoning_content", "reasoning", "compression_meta"):
            message.pop(field, None)
        history[index] = message
        session.messages = history
        session.branch_refs = []
        session.branch_pending = []
        # 原生签名与推理状态依赖历史前缀，编辑后只重放规范消息，保留原始角色与工具配对。
        for i in range(index + 1, len(history)):
            if any(key in history[i] for key in ("provider_payload", "reasoning_content", "reasoning")):
                history[i] = {k: v for k, v in history[i].items()
                              if k not in {"provider_payload", "reasoning_content", "reasoning"}}
        session.context_epoch += 1
        session.frozen_system_messages = []
        session.frozen_tools_hash = ""
        session.frozen_history_prefix_hash = ""
        session.context_state = {"timeline": session.context_state.get("timeline", {})}
        self._append_timeline_event(session, action="edit", payload={
            "source_message_id": source_message_id, "source_role": message["role"],
        })
        session_service.persist(session)
        personal_memory.revoke_sources(session.session_id, [source_message_id])
        transcript_service.current_transcript(session)

    def rerun_from_message(
        self,
        *,
        session: AgentSession,
        source_message_id: str,
    ) -> TimelineRerunResult:
        history = history_store.branch(session)
        source_index = self._require_message_index(history, source_message_id)
        source_role = str(history[source_index].get("role") or "")
        anchor_index = self._resolve_user_anchor_index(history, source_index)
        anchor_message = history[anchor_index]
        anchor_message_id = str(anchor_message.get("message_id") or "")
        rerun_prompt = str(anchor_message.get("content") or "")
        action = "rerun"
        before_count = len(history)
        first_changed = anchor_index + 1
        changed_ids = [m["message_id"] for m in history[first_changed:] if m.get("message_id")]
        session.messages = copy.deepcopy(history[: anchor_index + 1])
        session.branch_refs = []
        session.branch_pending = []
        earlier = {m.get("message_id") for m in history[:anchor_index]}
        session.compaction_audit = [r for r in session.compaction_audit if r.get("after_message_id") in earlier]
        rerun_message_id = anchor_message_id
        session.transcript = transcript_service.build_session_transcript(session)
        session.active_run = None
        session.last_abort = None
        session.active_run_view = None
        # 历史编辑改变签名前缀，下次生成必须建立新 epoch。
        session.provider_binding = "timeline_changed"
        self._append_timeline_event(
            session,
            action=action,
            payload={
                "source_message_id": source_message_id,
                "anchor_message_id": anchor_message_id,
                "source_role": source_role,
                "before_count": before_count,
                "after_count": len(session.messages),
                "truncated_count": max(0, before_count - len(session.messages)),
                "rerun_message_id": rerun_message_id,
            },
        )
        session_service.persist(session)
        personal_memory.revoke_sources(session.session_id, changed_ids)
        store_service.touch_conversation(session.session_id, message_count=len(session.messages))

        return TimelineRerunResult(
            rerun_prompt=rerun_prompt,
            action=action,
            source_message_id=source_message_id,
            anchor_message_id=anchor_message_id,
            rerun_message_id=rerun_message_id,
            truncated_count=max(0, before_count - len(session.messages)),
        )

    def _require_message_index(self, history, message_id: str) -> int:
        for index, item in enumerate(history):
            if item.get("message_id") != message_id.strip():
                continue
            if (item.get("role") not in {"user", "assistant"} or item.get("tool_calls")
                    or not transcript_service._is_visible(item) or item.get("is_compact_summary")
                    or item.get("projection_only") or item.get("kind") == "runtime_snapshot"
                    or item.get("status") in {"aborted", "incomplete"}):
                raise ValueError("仅可从用户消息或已完成的回答分支")
            return index
        raise ValueError("目标消息不存在")

    def _resolve_user_anchor_index(self, messages: list[dict[str, Any]], start_index: int) -> int:
        if start_index < 0 or start_index >= len(messages):
            raise ValueError("目标消息下标越界。")
        for index in range(start_index, -1, -1):
            item = messages[index]
            if str(item.get("role") or "") != "user":
                continue
            if not transcript_service._is_visible(item):
                continue
            if str(item.get("content") or "").strip():
                return index
        raise ValueError("未找到可重跑的用户消息。")

    def _build_fork_metadata(
        self,
        source_conversation: dict[str, Any],
        source_session: AgentSession,
        source_message_id: str,
    ) -> dict[str, Any]:
        metadata = self._parse_metadata_json(source_conversation.get("metadata_json"))
        metadata["fork"] = {
            "from_session_id": source_session.session_id,
            "from_conversation_id": source_session.conversation_id,
            "from_message_id": source_message_id,
            "created_at": _utcnow_iso(),
        }
        return metadata

    def _parse_metadata_json(self, raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, str):
            stripped = raw.strip()
            if not stripped:
                return {}
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    def _append_timeline_event(self, session: AgentSession, *, action: str, payload: dict[str, Any]) -> None:
        timeline = session.context_state.get("timeline")
        if not isinstance(timeline, dict):
            timeline = {"revision": 0, "history": []}
            session.context_state["timeline"] = timeline
        history = timeline.get("history")
        if not isinstance(history, list):
            history = []
            timeline["history"] = history

        history.append(
            {
                "event_id": f"timeline_evt_{uuid.uuid4().hex}",
                "action": action,
                "created_at": _utcnow_iso(),
                **payload,
            }
        )
        if len(history) > self._TIMELINE_HISTORY_LIMIT:
            overflow = len(history) - self._TIMELINE_HISTORY_LIMIT
            del history[:overflow]
        timeline["revision"] = int(timeline.get("revision") or 0) + 1


timeline_service = TimelineService()
