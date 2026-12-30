# backend/app/services/session_service.py
"""会话上下文服务。

AgentSession 只代表上下文；文件、基线与 runtime 归 Workspace 所有。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
from itertools import count
import json
import os
import shutil
import time
import threading
import uuid
from pathlib import Path
from typing import Any, Callable
from weakref import WeakValueDictionary

from app.core.config import settings
from app.sandbox.manager import sandbox_manager
from app.services.context.bootstrap import configure_context_runtime
from app.services.durable_io import durable_io
from app.services.session_cache import SessionCache
from app.services.session_types import AgentSession
from app.services.session_identity import IDENTITY_FIELDS, identity_updates
from app.services.store import store_service
from app.services.transcript_service import transcript_service
from app.services.tool_catalog_service import tool_catalog_service
from app.services.workspace_service import workspace_service

_checkpoint_generations = count(1)
_checkpoint_capture_lock = threading.Lock()


class SessionService:
    """管理会话上下文与共享 Workspace 的引用关系。"""

    def __init__(self) -> None:
        self._sessions = SessionCache()
        self._metadata_locks = WeakValueDictionary()
        self._metadata_locks_guard = threading.Lock()
        self._async_writes = WeakValueDictionary()

    def get_or_create(
        self,
        session_id: str | None = None,
        workspace_id: str | None = None,
        *,
        role: str = "owner",
        parent_session_id: str | None = None,
    ) -> AgentSession:
        # 同一进程首次加载、懒修复和快照写入共享锁，避免创建两个旧内存实例。
        resolved_id = session_id or f"sess_{uuid.uuid4().hex}"
        with self._metadata_lock(resolved_id):
            return self._get_or_create_locked(resolved_id, workspace_id, role=role, parent_session_id=parent_session_id)

    def load_claim(self, session_id: str, workspace_id: str) -> AgentSession:
        """执行者只读取已提交的绑定，不能在恢复时创建、覆盖或迁移工作区。"""
        from app.cluster.database import unit_of_work
        from app.services.context.history_store import history_store

        with self._metadata_lock(session_id):
            with unit_of_work() as tx:
                binding = tx.execute("""SELECT w.owner_session_id,s.revision,s.payload,row_to_json(c) AS conversation,
                      EXISTS (SELECT FROM context_attempts a WHERE a.session_id=m.session_id AND a.committed=0)
                        AS pending
                      FROM workspace_members m
                    JOIN agent_workspaces w ON w.workspace_id=m.workspace_id
                      JOIN context_snapshots s ON s.session_id=m.session_id
                      LEFT JOIN conversations c ON c.session_id=m.session_id
                    WHERE m.session_id=? AND w.workspace_id=?""", (session_id, workspace_id)).fetchone()
                if not binding:
                    raise RuntimeError("Missing workspace binding or checkpoint")
                payload = history_store.materialize_snapshot(tx, session_id, binding)
                session = self._restore_metadata(session_id, payload, binding["conversation"],
                                                 recover_attempts=binding["pending"])
                if session.workspace_id != workspace_id:
                    raise RuntimeError("Missing or changed workspace binding")
            session.workspace = workspace_service.resolve_workspace(workspace_id, binding[0] or session_id)
            self._sessions[session_id] = session
            return session

    def _get_or_create_locked(self, session_id: str, workspace_id: str | None, *,
                              role: str, parent_session_id: str | None) -> AgentSession:
        session = self._sessions.get(session_id)
        if settings.clustered and session and not session.current_run_id():
            with store_service._connect() as conn:
                row = conn.execute("SELECT revision FROM context_snapshots WHERE session_id=?", (session_id,)).fetchone()
            if not row or session.ledger_revision != row[0]:
                self._sessions.pop(session_id, None)
                session = None
        if session is not None:
            if workspace_id and session.workspace_id != workspace_id:
                raise ValueError("会话已绑定到另一个 Workspace")
            if self._reconcile_identity(session):
                self._write_metadata(session)
            session.touch()
            store_service.touch_workspace_session(session.session_id)
            return session

        new_id = session_id or f"sess_{uuid.uuid4().hex}"
        session = self._load_from_disk(new_id) or AgentSession(session_id=new_id)
        self._reconcile_identity(session)
        self.reconcile_active_run_view(session)
        resolved_workspace_id = session.workspace_id or workspace_id or self._find_workspace_id(new_id)
        if resolved_workspace_id is None:
            workspace = workspace_service.create_workspace(
                new_id,
                baseline_root=session.baseline_root,
            )
            resolved_workspace_id = str(workspace["workspace_id"])

        if workspace_id and resolved_workspace_id != workspace_id:
            raise ValueError("会话元数据与指定 Workspace 不一致")

        workspace_record = store_service.get_workspace(resolved_workspace_id)
        if workspace_record is None:
            raise LookupError("Workspace 不存在")
        if session.baseline_root and session.baseline_root != workspace_record.get("baseline_root"):
            store_service.update_workspace(
                resolved_workspace_id,
                baseline_root=session.baseline_root,
            )
        elif workspace_record.get("baseline_root"):
            session.baseline_root = str(workspace_record["baseline_root"])

        existing_member = store_service.get_workspace_member(new_id) or {}
        effective_role = str(existing_member.get("role") or role)
        effective_parent = str(existing_member.get("parent_session_id") or "") or parent_session_id
        # 缓存淘汰后重新加载已有会话时，仅刷新活跃时间，避免反复重写绑定和工作区。
        if (existing_member.get("workspace_id") == resolved_workspace_id
                and existing_member.get("conversation_id") == session.conversation_id
                and existing_member.get("role") == effective_role
                and existing_member.get("parent_session_id") == effective_parent):
            store_service.touch_workspace_session(new_id)
        else:
            store_service.attach_workspace_session(
                workspace_id=resolved_workspace_id,
                session_id=new_id,
                conversation_id=session.conversation_id,
                role=effective_role,
                parent_session_id=effective_parent,
            )
        if session.conversation_id and workspace_record.get("owner_conversation_id") != session.conversation_id:
            store_service.update_workspace(
                resolved_workspace_id,
                owner_conversation_id=session.conversation_id,
            )

        session.workspace_id = resolved_workspace_id
        session.workspace = workspace_service.resolve_workspace(
            resolved_workspace_id,
            workspace_record.get("owner_session_id") or new_id,
        )
        self._sessions[new_id] = session
        if not settings.clustered or not session.ledger_revision:
            self._write_metadata(session)
        return session

    def _reconcile_identity(self, session: AgentSession) -> bool:
        conversation = store_service.get_conversation_by_session(session.session_id)
        updates = identity_updates(session.session_id,
            {field: getattr(session, field) for field in IDENTITY_FIELDS}, conversation)
        for field, value in updates.items():
            setattr(session, field, value)
        return bool(updates)

    def _find_workspace_id(self, session_id: str) -> str | None:
        conversation = store_service.get_conversation_by_session(session_id)
        if conversation and conversation.get("workspace_id"):
            return str(conversation["workspace_id"])
        member = store_service.get_workspace_member(session_id)
        if member and member.get("workspace_id"):
            return str(member["workspace_id"])
        return None

    def _metadata_path(self, session_id: str) -> Path:
        return settings.sessions_root / "session-state" / session_id / "session.json"

    def read_for_audit(self, conversation: dict[str, Any]) -> AgentSession:
        """只读持久化审计视图：不激活会话、不创建 Workspace、不回写账本或访问时间。"""
        from app.services.context.history_store import history_store
        from app.services.context.message_adapter import context_message_adapter

        session_id = str(conversation["session_id"])
        with self._metadata_lock(session_id):
            payload = history_store.snapshot(session_id)
            metadata_path = self._metadata_path(session_id)
            if metadata_path.exists():
                try:
                    disk_payload = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if payload is None:
                        raise
                else:
                    identity_updates(session_id, disk_payload, conversation)
                    if payload is None:
                        payload = disk_payload
            if payload is None:
                raise LookupError("会话历史不存在")
            payload.update(identity_updates(session_id, payload, conversation))
            version = int(payload.get("message_schema_version", 1))
            if version > 3:
                raise RuntimeError("当前版本不能读取更新版本的会话格式")
            session = AgentSession(
                session_id=session_id, conversation_id=conversation["conversation_id"],
                workspace_id=str(payload.get("workspace_id") or conversation.get("workspace_id") or ""),
                owner_user_id=payload.get("owner_user_id"), platform_id=payload.get("platform_id"),
                external_user_id=payload.get("external_user_id"), host_name=payload.get("host_name", ""),
                messages=payload.get("messages", []), compaction_audit=payload.get("compaction_audit", []),
                branch_refs=payload.get("branch_refs", []),
                allow_network=bool(payload.get("allow_network", True)), message_schema_version=version,
            )
            context_message_adapter.normalize_session(session)
            history_store.recover_attempts(session)
            return session

    def _metadata_lock(self, session_id: str) -> threading.RLock:
        with self._metadata_locks_guard:
            return self._metadata_locks.setdefault(session_id, threading.RLock())

    def read_skill_context(self, conversation: dict[str, Any]) -> AgentSession:
        """读取预览所需的会话配置，不恢复消息或初始化沙箱。"""
        from app.services.context.history_store import history_store

        session_id = conversation["session_id"]
        with self._metadata_lock(session_id):
            live = self._sessions.get(session_id)
            payload = vars(live) if live else history_store.snapshot(session_id)
            if payload is None:
                path = self._metadata_path(session_id)
                payload = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            identity_updates(session_id, payload, conversation)
            workspace_id = self._find_workspace_id(session_id) or str(payload.get("workspace_id") or "")
            workspace = store_service.get_workspace(workspace_id) if workspace_id else None
            baseline = str(payload.get("baseline_root") or (workspace or {}).get("baseline_root") or "")
            if not baseline and conversation.get("platform_id"):
                platform = store_service.get_platform_by_id(conversation["platform_id"])
                if platform:
                    baseline = str(settings.platform_baselines_root / platform["platform_key"].strip().lower())
            return AgentSession(
                session_id=session_id, workspace_id=workspace_id, baseline_root=baseline,
                owner_user_id=conversation.get("owner_user_id"), platform_id=conversation.get("platform_id"),
                external_user_id=conversation.get("external_user_id"),
                host_skills=list(payload.get("host_skills", [])), platform_skills=list(payload.get("platform_skills", [])),
                uploaded_skills=list(payload.get("uploaded_skills", [])),
                workspace=sandbox_manager.describe_workspace(workspace_id, workspace["owner_session_id"]) if workspace else None,
            )

    def attach_host(
        self,
        session: AgentSession,
        host_name: str,
        context: dict[str, Any],
        tools: list[dict[str, Any]],
        skills: list[dict[str, Any]],
        system_prompts: list[dict[str, Any]],
        apis: list[dict[str, Any]],
        tool_source_id: str = "host:bind",
        replace_all_tools: bool = True,
        tool_refresh_policy: str = "static_run",
        replace_if_missing: bool = False,
    ) -> AgentSession:
        session.host_name = host_name
        session.host_context = context
        tool_catalog_service.replace(
            session,
            tools,
            source_id=tool_source_id,
            replace_all=replace_all_tools,
            replace_if_missing=replace_if_missing,
        )
        session.tool_refresh_policy = tool_refresh_policy
        session.host_skills = skills
        session.host_system_prompts = system_prompts
        session.host_apis = apis
        self.persist(session)
        return session

    def persist_catalog(self, session: AgentSession) -> None:
        # 集群目录已在 ToolCatalogService 的事务中提交，不得再写消息检查点。
        if not settings.clustered or not session.ledger_revision:
            self.persist(session)

    def persist(self, session: AgentSession) -> None:
        session.touch()
        store_service.touch_workspace_session(session.session_id)
        self._write_metadata(session)

    async def persist_async(self, session: AgentSession, *, enqueue: str | None = None,
                            register_child: Callable[[str], None] | None = None) -> None:
        key = (asyncio.get_running_loop(), session.session_id)
        lock = self._async_writes.get(key)
        if lock is None:
            lock = self._async_writes[key] = asyncio.Lock()
        async with lock:
            session.touch()
            # 后台线程只读取冻结的 payload，不能遍历仍在更新的 AgentSession。
            generation, payload = self._freeze_metadata(session)
            if settings.clustered:
                await durable_io(self._commit_cluster, session, payload, generation, enqueue, register_child)
            else:
                await durable_io(self._persist_snapshot, session, payload, generation)

    def _commit_cluster(self, session, payload, generation, enqueue, register_child):
        from app.cluster.database import unit_of_work
        from app.cluster.dispatch import ready

        with self._metadata_lock(session.session_id):
            try:
                with unit_of_work():
                    self._persist_snapshot(session, payload, generation)
                    if enqueue:
                        if register_child:
                            register_child(enqueue)
                        ready(enqueue, session.ledger_revision)
            except Exception:
                # 事务失败时内存版本可能领先于账本，强制下一次请求从已提交版本重建。
                self.evict_cached_session(session.session_id)
                raise

    def _persist_snapshot(self, session: AgentSession, payload: dict, generation: int) -> None:
        with self._metadata_lock(session.session_id):
            # 同一内存会话可能已由同步 bind 保存了更新的快照。旧任务不能覆盖它。
            if generation <= session.checkpoint_generation:
                return
            conversation = store_service.get_conversation_by_session(session.session_id)
            payload.update(identity_updates(session.session_id, payload, conversation))
            store_service.touch_workspace_session(session.session_id)
            self._commit_metadata(session, payload, generation)

    def clone_host_state(self, source: AgentSession, target: AgentSession) -> None:
        """克隆宿主绑定，不克隆消息历史，也不改变 Workspace 归属。"""
        tool_catalog_service.refresh(source)
        target.host_name = source.host_name
        target.owner_user_id = source.owner_user_id
        target.platform_id = source.platform_id
        target.external_user_id = source.external_user_id
        target.host_context = copy.deepcopy(source.host_context)
        target.host_tools = copy.deepcopy(source.host_tools)
        target.host_tools_revision = source.host_tools_revision
        target.host_tools_fingerprint = source.host_tools_fingerprint
        target.host_tool_sources = copy.deepcopy(source.host_tool_sources)
        target.host_tool_collections = copy.deepcopy(source.host_tool_collections)
        target.tool_refresh_policy = source.tool_refresh_policy
        target.host_skills = copy.deepcopy(source.host_skills)
        target.host_system_prompts = copy.deepcopy(source.host_system_prompts)
        target.host_apis = copy.deepcopy(source.host_apis)
        self.persist(target)

    def set_allow_network(self, session: AgentSession, allow_network: bool) -> None:
        session.allow_network = allow_network
        self.persist(session)

    def save_uploaded_skill(self, session: AgentSession, skill: dict[str, Any]) -> None:
        session.uploaded_skills = [item for item in session.uploaded_skills if item["name"] != skill["name"]]
        session.uploaded_skills.append(skill)
        self.persist(session)

    def replace_uploaded_skills(self, session: AgentSession, skills: list[dict[str, Any]]) -> None:
        session.uploaded_skills = skills
        self.persist(session)

    def replace_platform_assets(
        self,
        session: AgentSession,
        *,
        files: list[dict[str, Any]],
        skills: list[dict[str, Any]],
    ) -> None:
        session.platform_files = files
        session.platform_skills = skills
        self.persist(session)

    def bind_baseline_root(self, session: AgentSession, baseline_root: Path) -> None:
        if not session.workspace_id:
            raise RuntimeError("会话尚未绑定 Workspace")
        session.baseline_root = str(baseline_root.resolve())
        store_service.update_workspace(
            session.workspace_id,
            baseline_root=session.baseline_root,
        )
        workspace_record = store_service.get_workspace(session.workspace_id) or {}
        session.workspace = workspace_service.resolve_workspace(
            session.workspace_id,
            str(workspace_record.get("owner_session_id") or session.session_id),
        )
        self.persist(session)

    def _load_from_disk(self, session_id: str) -> AgentSession | None:
        from app.services.context.history_store import history_store
        metadata_path = self._metadata_path(session_id)
        payload = history_store.snapshot(session_id)
        if payload is None and (settings.clustered or not metadata_path.exists()):
            return None
        conversation = store_service.get_conversation_by_session(session_id)
        if not settings.clustered and payload is not None and metadata_path.exists():
            try:
                disk_payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                disk_payload = None  # 损坏的投影仍可由完整账本恢复。
            if isinstance(disk_payload, dict):
                # 即使账本正确，也不静默覆盖 JSON 中非空且冲突的身份。
                identity_updates(session_id, disk_payload, conversation)
        if payload is None:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        return self._restore_metadata(session_id, payload, conversation)

    def _restore_metadata(self, session_id, payload, conversation, *, recover_attempts=True) -> AgentSession:
        from app.services.context.history_store import history_store

        # 账本快照优先于 JSON，必须在迁移、恢复与历史重建之前统一身份。
        payload.update(identity_updates(session_id, payload, conversation))
        if int(payload.get("message_schema_version", 1)) > 3:
            raise RuntimeError("当前版本不能读取更新版本的会话格式，拒绝降级写入")
        if int(payload.get("message_schema_version", 1)) < 3:
            metadata_path = self._metadata_path(session_id)
            # 迁移前先归档原始文件和消息；重复加载不会覆盖已有备份。
            if metadata_path.exists():
                original = metadata_path.read_bytes()
                backup = metadata_path.with_name(f"session.pre-context-v3.{hashlib.sha256(original).hexdigest()[:16]}.json")
                if not backup.exists():
                    temporary = backup.with_name(f"{backup.name}.{uuid.uuid4().hex}.tmp")
                    try:
                        temporary.write_bytes(original)
                        os.replace(temporary, backup)
                    finally:
                        temporary.unlink(missing_ok=True)
            payload["ledger_revision"] = history_store.capture(session_id, payload,
                expected_revision=int(payload.get("ledger_revision", 0)))
        session = AgentSession(
            session_id=session_id,
            workspace_id=str(payload.get("workspace_id") or ""),
            conversation_id=payload.get("conversation_id"),
            owner_user_id=payload.get("owner_user_id"),
            platform_id=payload.get("platform_id"),
            external_user_id=payload.get("external_user_id"),
            host_name=payload.get("host_name", ""),
            baseline_root=payload.get("baseline_root", ""),
            messages=payload.get("messages", []),
            compaction_audit=payload.get("compaction_audit", []),
            branch_refs=payload.get("branch_refs", []),
            host_context=payload.get("host_context", {}),
            platform_files=payload.get("platform_files", []),
            platform_skills=payload.get("platform_skills", []),
            host_tools=payload.get("host_tools", []),
            host_tools_revision=int(payload.get("host_tools_revision", 0)),
            host_tools_fingerprint=str(payload.get("host_tools_fingerprint") or ""),
            host_tool_sources={
                str(key): str(value)
                for key, value in (payload.get("host_tool_sources") or {}).items()
            },
            host_tool_collections={
                str(source_id): [dict(item) for item in tools if isinstance(item, dict)]
                for source_id, tools in (payload.get("host_tool_collections") or {}).items()
                if isinstance(tools, list)
            },
            tool_refresh_policy=str(payload.get("tool_refresh_policy") or "static_run"),
            host_skills=payload.get("host_skills", []),
            host_system_prompts=payload.get("host_system_prompts", []),
            uploaded_skills=payload.get("uploaded_skills", []),
            session_mcp=payload.get("session_mcp", []),
            host_apis=payload.get("host_apis", []),
            artifacts=payload.get("artifacts", []),
            uploads=payload.get("uploads", []),
            context_state=payload.get("context_state", {}),
            provider_binding=str(payload.get("provider_binding") or ""),
            context_epoch=int(payload.get("context_epoch", 0)),
            frozen_system_messages=payload.get("frozen_system_messages", []),
            frozen_tools_hash=str(payload.get("frozen_tools_hash") or ""),
            frozen_history_prefix_hash=str(payload.get("frozen_history_prefix_hash") or ""),
            ledger_revision=int(payload.get("ledger_revision", 0)),
            message_schema_version=int(payload.get("message_schema_version", 1)),
            allow_network=bool(payload.get("allow_network", True)),
            disabled_capability_ids=[str(item) for item in payload.get("disabled_capability_ids", [])],
            loaded_skill_tools=payload.get("loaded_skill_tools", []),
            allowed_tools=[str(item) for item in payload.get("allowed_tools", [])]
            if payload.get("allowed_tools") is not None
            else None,
            subagent_tools_enabled=bool(payload.get("subagent_tools_enabled", True)),
            created_at=float(payload.get("created_at", time.time())),
            last_access=float(payload.get("last_access", time.time())),
            active_run_view=payload.get("active_run_view"),
        )
        from app.services.context.message_adapter import context_message_adapter
        if settings.clustered:
            session.admission_fingerprint = self._admission_fingerprint(payload)
        context_message_adapter.normalize_session(session)
        if recover_attempts:
            history_store.recover_attempts(session)
        # 展示历史独立于模型活动窗口；刷新或重启后也从当前分支归档重建。
        session.transcript = transcript_service.build_session_transcript(session)
        session.transcript_revision = session.ledger_revision
        return session

    def reconcile_active_run_view(self, session: AgentSession) -> None:
        """把磁盘上的运行快照与数据库 run 状态对齐，避免重启后 UI 永远显示执行中。"""
        active_view = session.active_run_view
        if not active_view:
            return
        run_id = str(active_view.get("run_id") or "")
        if not run_id:
            session.active_run_view = None
            return
        run = store_service.get_agent_run(run_id)
        if run is None or str(run.get("status")) in store_service.TERMINAL_AGENT_RUN_STATUSES | {"waiting_input"}:
            session.active_run_view = None

    def _write_metadata(self, session: AgentSession) -> None:
        # 快照采集与提交使用同一把锁，避免清理或其他线程写入后再提交旧投影。
        with self._metadata_lock(session.session_id):
            self._write_metadata_locked(session)

    def _write_metadata_locked(self, session: AgentSession) -> None:
        # 创建 conversation 后的第一次 persist 也走这里；旧内存态不能再写回空身份。
        self._reconcile_identity(session)
        generation, payload = self._freeze_metadata(session)
        self._commit_metadata(session, payload, generation)

    def _freeze_metadata(self, session: AgentSession) -> tuple[int, dict[str, Any]]:
        with _checkpoint_capture_lock:
            return next(_checkpoint_generations), copy.deepcopy(self._metadata_payload(session))

    @staticmethod
    def _admission_fingerprint(payload: dict) -> bytes:
        # 原地编辑历史、工具权限或配置都必须重新保存。访问时间由 workspace_members 维护。
        body = {key: value for key, value in payload.items()
                if key not in {"last_access", "ledger_revision", "_branch_pending", "active_run_view"}}
        return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode()).digest()

    def committed_revision(self, session: AgentSession) -> int | None:
        if not session.ledger_revision or not session.admission_fingerprint or session.branch_pending:
            return None
        if self._admission_fingerprint(self._metadata_payload(session)) == session.admission_fingerprint:
            return session.ledger_revision
        return None

    @staticmethod
    def _metadata_payload(session: AgentSession) -> dict[str, Any]:
        if not session.workspace_id:
            raise RuntimeError("会话尚未绑定 Workspace")
        return {
            "session_id": session.session_id,
            "workspace_id": session.workspace_id,
            "conversation_id": session.conversation_id,
            "owner_user_id": session.owner_user_id,
            "platform_id": session.platform_id,
            "external_user_id": session.external_user_id,
            "host_name": session.host_name,
            "baseline_root": session.baseline_root,
            "messages": session.messages,
            "compaction_audit": session.compaction_audit,
            "branch_refs": session.branch_refs,
            "_branch_pending": session.branch_pending,
            "host_context": session.host_context,
            "platform_files": session.platform_files,
            "platform_skills": session.platform_skills,
            "host_tools": session.host_tools,
            "host_tools_revision": session.host_tools_revision,
            "host_tools_fingerprint": session.host_tools_fingerprint,
            "host_tool_sources": session.host_tool_sources,
            "host_tool_collections": session.host_tool_collections,
            "tool_refresh_policy": session.tool_refresh_policy,
            "host_skills": session.host_skills,
            "host_system_prompts": session.host_system_prompts,
            "uploaded_skills": session.uploaded_skills,
            "session_mcp": session.session_mcp,
            "host_apis": session.host_apis,
            "artifacts": session.artifacts,
            "uploads": session.uploads,
            "context_state": session.context_state,
            "provider_binding": session.provider_binding,
            "context_epoch": session.context_epoch,
            "frozen_system_messages": session.frozen_system_messages,
            "frozen_tools_hash": session.frozen_tools_hash,
            "frozen_history_prefix_hash": session.frozen_history_prefix_hash,
            "message_schema_version": session.message_schema_version,
            "allow_network": session.allow_network,
            "disabled_capability_ids": session.disabled_capability_ids,
            "allowed_tools": session.allowed_tools,
            "loaded_skill_tools": session.loaded_skill_tools,
            "subagent_tools_enabled": session.subagent_tools_enabled,
            "created_at": session.created_at,
            "last_access": session.last_access,
            "active_run_view": None,
        }
    def _commit_metadata(self, session: AgentSession, payload: dict, generation: int) -> None:
        # 账本是恢复来源，磁盘 JSON 是兼容投影。版本冲突时不覆盖较新的投影。
        from app.services.context.history_store import history_store
        session.ledger_revision = history_store.capture(session.session_id, payload, expected_revision=session.ledger_revision)
        pending = payload.pop("_branch_pending", [])
        if pending and session.branch_pending[:len(pending)] == pending:
            del session.branch_pending[:len(pending)]
        session.checkpoint_generation = generation
        payload["ledger_revision"] = session.ledger_revision
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._sessions.resize(session.session_id, session, len(serialized.encode("utf-8")))
        if settings.clustered:
            # 集群只读写版本化账本，避免多个主机覆盖同一 JSON 投影。
            session.admission_fingerprint = self._admission_fingerprint(payload)
            return
        metadata_path = self._metadata_path(session.session_id)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = metadata_path.with_name(
            f"{metadata_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary_path.write_text(serialized, encoding="utf-8")
            for attempt in range(20):
                try:
                    os.replace(temporary_path, metadata_path)
                    return
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
        finally:
            temporary_path.unlink(missing_ok=True)

    def evict_cached_session(self, session_id: str) -> None:
        with self._metadata_lock(session_id):
            self._sessions.pop(session_id, None)

    def delete_session(self, session_id: str) -> bool:
        from app.services.context.history_store import history_store
        history_store.delete(session_id)
        session = self._sessions.get(session_id)
        workspace_id = (session.workspace_id if session else None) or self._find_workspace_id(session_id)
        self._sessions.pop(session_id, None)
        store_service.delete_workspace_session(session_id)

        if workspace_id and store_service.count_workspace_members(workspace_id) == 0:
            self._delete_workspace(workspace_id)

        state_path = self._metadata_path(session_id)
        existed = state_path.exists()
        if state_path.parent.exists():
            self._remove_directory(state_path.parent)
        return existed

    def _delete_workspace(self, workspace_id: str) -> None:
        from app.services.workspace_runtime_service import workspace_runtime_service

        async def cleanup() -> None:
            await workspace_runtime_service.delete_runtime(workspace_id, reason="workspace_deleted")
            from app.services.market_skill_workspace import market_skill_workspace
            await asyncio.to_thread(market_skill_workspace.delete_workspace, workspace_id)
            store_service.mark_workspace_deleted(workspace_id)
            self._remove_workspace_directory(workspace_id)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(cleanup())
        else:
            loop.create_task(cleanup())

    @staticmethod
    def _remove_workspace_directory(workspace_id: str) -> None:
        target = (settings.sessions_root / "workspaces" / workspace_id).resolve()
        root = (settings.sessions_root / "workspaces").resolve()
        if target != root and root in target.parents:
            shutil.rmtree(target, ignore_errors=True)

    @staticmethod
    def _remove_directory(target: Path) -> None:
        resolved = target.resolve()
        root = settings.sessions_root.resolve()
        if resolved == root or root not in resolved.parents:
            raise RuntimeError("拒绝删除 sessions_root 之外的目录")
        shutil.rmtree(resolved, ignore_errors=True)


session_service = SessionService()
configure_context_runtime(session_service)
