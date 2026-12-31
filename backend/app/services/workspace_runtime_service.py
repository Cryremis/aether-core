from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import shlex
import shutil
import subprocess
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.core.config import settings
from app.sandbox.models import SandboxCommandResult, SandboxWorkspace
from app.services.platform_runtime_image_service import platform_runtime_image_service
from app.services.platform_sandbox_proxy_service import EffectiveSandboxProxyConfig, platform_sandbox_proxy_service
from app.services.workspace_sync_service import workspace_sync_service
from app.services.shared_skill_service import shared_skill_service
from app.services.market_skill_workspace import SkillView, market_skill_workspace
from app.services.session_types import AgentSession
from app.services.store import store_service, utcnow_iso
from app.services.lifecycle_service import lifecycle_service


SandboxOutputCallback = Callable[[str, str], Awaitable[None]]


@dataclass
class RuntimeBusyError(RuntimeError):
    workspace_id: str
    summary: str
    runtime: dict[str, Any]
    suggested_actions: tuple[str, ...] = ("retry_wait", "rebuild_runtime")

    def __str__(self) -> str:
        return self.summary


@dataclass
class RuntimeStartError(RuntimeError):
    workspace_id: str
    summary: str
    runtime: dict[str, Any]

    def __str__(self) -> str:
        return self.summary


def _node_slot(function):
    @wraps(function)
    async def guarded(self, workspace, *args, **kwargs):
        if not settings.clustered:
            return await function(self, workspace, *args, **kwargs)
        try:
            await asyncio.wait_for(self._command_slots.acquire(), settings.sandbox_runtime_busy_wait_seconds)
        except TimeoutError:
            raise RuntimeBusyError(workspace.workspace_id, "节点沙箱并发已满", {}) from None
        try:
            return await function(self, workspace, *args, **kwargs)
        finally:
            self._command_slots.release()
    return guarded


class WorkspaceRuntimeService:
    """管理 Workspace 级持久化容器 runtime，支持多个上下文并发执行。"""

    _DEFAULT_SANDBOX_UID = 10001
    _DEFAULT_SANDBOX_GID = 10001
    def __init__(self) -> None:
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._active_commands: defaultdict[str, int] = defaultdict(int)
        self._running_commands: defaultdict[str, int] = defaultdict(int)
        self._gc_task: asyncio.Task[None] | None = None
        self._gc_cursor = ""
        self._command_slots = asyncio.Semaphore(settings.runtime_sandbox_slots)
        self._host_dns_servers_cache: tuple[str, ...] | None = None
        self._host_dns_lock = asyncio.Lock()

    async def start_background_tasks(self) -> None:
        if self._gc_task and not self._gc_task.done():
            return
        self._gc_task = asyncio.create_task(self._gc_loop())

    async def stop_background_tasks(self) -> None:
        if self._gc_task is None:
            return
        self._gc_task.cancel()
        try:
            await self._gc_task
        except asyncio.CancelledError:
            pass
        self._gc_task = None

    @lifecycle_service.admitted("sandbox_commands")
    @_node_slot
    async def run_shell(
        self,
        workspace: SandboxWorkspace,
        *,
        command: str,
        shell: str,
        timeout_seconds: int | None = None,
        allow_network_recovery: bool = True,
        session: AgentSession | None = None,
        run_id: str | None = None,
        output_callback: SandboxOutputCallback | None = None,
    ) -> SandboxCommandResult:
        from app.services.shell_jobs import workspace_access
        async with workspace_access(workspace.workspace_id):
            return await self._run_admitted(workspace, command=command, shell=shell,
                timeout_seconds=timeout_seconds, allow_network_recovery=allow_network_recovery,
                session=session, run_id=run_id, output_callback=output_callback)

    async def _run_admitted(self, workspace, *, command, shell, timeout_seconds,
                            allow_network_recovery, session, run_id, output_callback):
        workspace_id = workspace.workspace_id
        lock = self._locks[workspace_id]
        self._active_commands[workspace_id] += 1
        admitted = False
        try:
            async with lock:
                runtime_state = await self._ensure_runtime_locked(workspace)
                runtime = runtime_state["runtime"]
                was_terminating = str(runtime.get("status") or "") == "terminating"
                runtime = await self._wait_for_runtime_ready(workspace, runtime)
                if was_terminating and str(runtime.get("status") or "") != "running":
                    raise RuntimeBusyError(
                        workspace_id=workspace.workspace_id,
                        summary="前一个命令仍在退出中，当前沙箱暂时不可用。可以继续等待，或调用 rebuild_runtime 重建沙箱。",
                        runtime={
                            "status": runtime.get("status"),
                            "generation": runtime.get("generation"),
                            "container_name": runtime.get("container_name"),
                            "destroy_reason": runtime.get("destroy_reason"),
                        },
                    )
                marker = workspace.metadata_dir / "workspace_sync_failed.json"
                if marker.exists():
                    await workspace_sync_service.capture_container_delta(
                        docker_binary=self._require_docker_binary(), container_name=str(runtime["container_name"]), workspace=workspace,
                    )
                    marker.unlink(missing_ok=True)
                if self._running_commands[workspace_id] == 0:
                    await workspace_sync_service.hydrate_container(
                        docker_binary=self._require_docker_binary(), container_name=str(runtime["container_name"]), workspace=workspace,
                    )
                elif workspace_sync_service.has_pending_host_changes(workspace, str(runtime["container_name"])):
                    raise RuntimeBusyError(workspace_id, "宿主文件有新变化，等待当前命令完成同步后重试。", runtime)
                self._running_commands[workspace_id] += 1
                admitted = True
            return await self._run_shell_command(
                workspace,
                runtime=runtime,
                runtime_notice=runtime_state.get("notice"),
                command=command,
                shell=shell,
                timeout_seconds=timeout_seconds,
                allow_network_recovery=allow_network_recovery,
                session=session,
                run_id=run_id,
                output_callback=output_callback,
            )
        finally:
            if admitted:
                self._running_commands[workspace_id] -= 1
                if self._running_commands[workspace_id] <= 0:
                    self._running_commands.pop(workspace_id, None)
            self._active_commands[workspace_id] -= 1
            if self._active_commands[workspace_id] <= 0:
                self._active_commands.pop(workspace_id, None)

    async def rebuild_runtime(self, workspace: SandboxWorkspace, *, reason: str) -> dict[str, Any]:
        workspace_id = workspace.workspace_id
        if self._active_commands.get(workspace_id, 0) > 0:
            raise RuntimeBusyError(
                workspace_id=workspace_id,
                summary="Workspace 仍有命令执行中，不能重建 runtime。",
                runtime=store_service.get_workspace_runtime(workspace_id) or {"workspace_id": workspace_id},
            )
        from app.services.shell_jobs import workspace_access
        lock = self._locks[workspace_id]
        async with workspace_access(workspace_id, maintenance=True), lock:
            current = await self.refresh_runtime(workspace_id)
            previous_generation = int(current.get("generation") or 0)
            previous_status = str(current.get("status") or "missing")
            if current.get("container_name"):
                await self._collect_locked(workspace_id, reason=reason)
            runtime = await self._create_runtime_locked(workspace, generation=previous_generation + 1)
            return {
                "status": "recreated" if previous_generation > 0 else "created",
                "reason": reason,
                "previous_status": previous_status,
                "previous_generation": previous_generation,
                "generation": runtime["generation"],
                "container_name": runtime["container_name"],
                "idle_expires_at": runtime["idle_expires_at"],
            }

    async def _wait_for_runtime_ready(
        self,
        workspace: SandboxWorkspace,
        runtime: dict[str, Any],
    ) -> dict[str, Any]:
        if str(runtime.get("status") or "") != "terminating":
            return runtime

        deadline = time.perf_counter() + max(0, settings.sandbox_runtime_busy_wait_seconds)
        current = runtime
        while time.perf_counter() < deadline:
            state = await self._inspect_container_state(str(current.get("container_name") or ""))
            if state == "running":
                now = self._now()
                return await self._persist_runtime(
                    workspace_id=workspace.workspace_id,
                    workspace=workspace,
                    runtime=current,
                    status="running",
                    last_used_at=now,
                    idle_expires_at=self._to_iso(
                        now + timedelta(seconds=settings.sandbox_runtime_idle_ttl_seconds)
                    ),
                )
            await asyncio.sleep(0.2)
            current = await self.refresh_runtime(workspace.workspace_id)
        return await self.refresh_runtime(workspace.workspace_id)

    async def check_availability(self) -> tuple[bool, str]:
        docker_binary = self._resolve_docker_binary()
        if not docker_binary:
            return False, "未找到 docker 可执行文件。"
        process = await asyncio.create_subprocess_exec(
            docker_binary,
            "version",
            "--format",
            "{{.Server.Version}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **self._subprocess_kwargs(),
        )
        stdout_bytes, stderr_bytes = await process.communicate()
        if process.returncode != 0:
            error_text = self._decode_output(stderr_bytes).strip() or self._decode_output(stdout_bytes).strip()
            return False, error_text or "Docker daemon 不可用。"
        return True, self._decode_output(stdout_bytes).strip() or "docker-ok"

    async def list_runtimes(self, *, refresh: bool = True) -> list[dict[str, Any]]:
        items = store_service.list_workspace_runtimes()
        if not refresh or settings.clustered:
            return items
        refreshed: list[dict[str, Any]] = []
        for item in items:
            runtime = await self.refresh_runtime(str(item["workspace_id"]))
            runtime["active_command_count"] = self.active_command_count(str(item["workspace_id"]))
            refreshed.append(runtime)
        return refreshed

    def active_command_count(self, workspace_id: str) -> int:
        return int(self._active_commands.get(workspace_id, 0))

    async def refresh_runtime(self, workspace_id: str) -> dict[str, Any]:
        record = store_service.get_workspace_runtime(workspace_id)
        if settings.clustered and not await asyncio.to_thread(self._owns_workspace, workspace_id):
            return record or {"workspace_id": workspace_id, "status": "missing"}
        if record is None:
            return {
                "workspace_id": workspace_id,
                "status": "missing",
            }

        state = await self._inspect_container_state(str(record.get("container_name") or ""))
        if state is None and record["status"] not in {"collected", "expired"}:
            now_iso = utcnow_iso()
            record = store_service.upsert_workspace_runtime(
                workspace_id=workspace_id,
                owner_session_id=str(record.get("owner_session_id") or ""),
                conversation_id=record.get("owner_conversation_id"),
                platform_id=record.get("platform_id"),
                owner_user_id=record.get("owner_user_id"),
                external_user_id=record.get("external_user_id"),
                container_name=record.get("container_name"),
                container_id=record.get("container_id"),
                image=str(record.get("image") or settings.sandbox_docker_image),
                status="failed_start" if record["status"] == "provisioning" else "failed_runtime",
                generation=int(record.get("generation") or 0),
                network_mode=str(record.get("network_mode") or self._runtime_network_mode()),
                created_at=str(record.get("created_at") or now_iso),
                updated_at=now_iso,
                last_started_at=record.get("last_started_at"),
                last_used_at=record.get("last_used_at"),
                idle_expires_at=record.get("idle_expires_at"),
                max_expires_at=record.get("max_expires_at"),
                destroyed_at=record.get("destroyed_at"),
                destroy_reason=record.get("destroy_reason") or "container_missing",
                restart_count=int(record.get("restart_count") or 0),
                workspace_root=str(record.get("workspace_root") or ""),
                home_root=str(record.get("home_root") or ""),
                metadata=record.get("metadata") or {},
            )
            return record
        if (
            state
            and state != record["status"]
            and (record["status"] != "executing" or self._active_commands.get(workspace_id, 0) == 0)
        ):
            mapped_state = self._map_container_state_to_runtime_status(state)
            now_iso = utcnow_iso()
            record = store_service.upsert_workspace_runtime(
                workspace_id=workspace_id,
                owner_session_id=str(record.get("owner_session_id") or ""),
                conversation_id=record.get("owner_conversation_id"),
                platform_id=record.get("platform_id"),
                owner_user_id=record.get("owner_user_id"),
                external_user_id=record.get("external_user_id"),
                container_name=record.get("container_name"),
                container_id=record.get("container_id"),
                image=str(record.get("image") or settings.sandbox_docker_image),
                status=mapped_state,
                generation=int(record.get("generation") or 0),
                network_mode=str(record.get("network_mode") or self._runtime_network_mode()),
                created_at=str(record.get("created_at") or now_iso),
                updated_at=now_iso,
                last_started_at=record.get("last_started_at"),
                last_used_at=record.get("last_used_at"),
                idle_expires_at=record.get("idle_expires_at"),
                max_expires_at=record.get("max_expires_at"),
                destroyed_at=record.get("destroyed_at"),
                destroy_reason=record.get("destroy_reason"),
                restart_count=int(record.get("restart_count") or 0),
                workspace_root=str(record.get("workspace_root") or ""),
                home_root=str(record.get("home_root") or ""),
                metadata=record.get("metadata") or {},
            )
        return record

    async def collect_runtime(self, workspace_id: str, *, reason: str) -> dict[str, Any] | None:
        from app.services.shell_jobs import workspace_access
        lock = self._locks[workspace_id]
        try:
            async with workspace_access(workspace_id, maintenance=True), lock:
                return await self._collect_locked(workspace_id, reason=reason)
        except RuntimeBusyError:
            if reason in {"idle_ttl_expired", "max_age_expired"}:
                return None
            raise

    async def delete_runtime(self, workspace_id: str, *, reason: str) -> None:
        from app.services.shell_jobs import workspace_access
        lock = self._locks[workspace_id]
        async with workspace_access(workspace_id, maintenance=True), lock:
            await self._collect_locked(workspace_id, reason=reason)
            store_service.delete_workspace_runtime(workspace_id)

    def _has_unsynced_files(self, runtime: dict[str, Any]) -> bool:
        root = Path(str(runtime.get("workspace_root") or "")) / "metadata"
        return any((root / name).exists() for name in ("workspace_sync_failed.json", "workspace_sync_pending.json"))

    @staticmethod
    def _owns_workspace(workspace_id):
        if settings.runtime_role != "worker" or not settings.runtime_node_id:
            return False
        with store_service._connect() as conn:
            return bool(conn.execute("SELECT 1 FROM workspace_nodes WHERE workspace_id=? AND node_id=?",
                                     (workspace_id, settings.runtime_node_id)).fetchone())

    async def _require_node(self, workspace_id):
        if settings.clustered and not await asyncio.to_thread(self._owns_workspace, workspace_id):
            raise RuntimeBusyError(workspace_id, "只能由工作区所属执行节点操作容器", {})

    async def collect_expired_runtimes(self) -> None:
        now = self._now()
        items = await asyncio.to_thread(store_service.expiring_workspace_runtimes, now.isoformat(), self._gc_cursor)
        # 未同步或长期占用的工作区仍须保留，但不能让它们永久阻塞后续页。
        self._gc_cursor = str(items[-1]["workspace_id"]) if len(items) == 512 else ""
        for item in items:
            if self._has_unsynced_files(item):
                continue
            if item.get("status") in {"executing", "provisioning", "syncing", "terminating"}:
                continue
            workspace_id = str(item["workspace_id"])
            if self._active_commands.get(workspace_id, 0) > 0:
                continue
            from app.services.shell_jobs import workspace_busy
            if await asyncio.to_thread(workspace_busy, workspace_id):
                continue
            if await asyncio.to_thread(store_service.workspace_has_active_work, workspace_id):
                continue
            idle_expires_at = self._parse_dt(item.get("idle_expires_at"))
            max_expires_at = self._parse_dt(item.get("max_expires_at"))
            if idle_expires_at and idle_expires_at <= now:
                await self.collect_runtime(workspace_id, reason="idle_ttl_expired")
                continue
            if max_expires_at and max_expires_at <= now:
                await self.collect_runtime(workspace_id, reason="max_age_expired")

    async def collect_platform_runtimes(self, platform_id: int, *, reason: str) -> int:
        items = store_service.list_workspace_runtimes()
        collected = 0
        for item in items:
            if self._has_unsynced_files(item):
                continue
            if int(item.get("platform_id") or 0) != int(platform_id):
                continue
            if item.get("status") in {"missing", "collected", "expired"}:
                continue
            if self._active_commands.get(str(item["workspace_id"]), 0) > 0:
                continue
            updated = await self.collect_runtime(str(item["workspace_id"]), reason=reason)
            if updated is not None:
                collected += 1
        return collected

    async def _gc_loop(self) -> None:
        while True:
            try:
                if not lifecycle_service.draining:
                    with lifecycle_service.operation("runtime_gc"):
                        await self.collect_expired_runtimes()
                        await asyncio.to_thread(shared_skill_service.collect_garbage)
                        await asyncio.to_thread(market_skill_workspace.collect_garbage)
            except Exception:
                logging.getLogger(__name__).exception("Workspace GC failed")
            await asyncio.sleep(max(30, settings.sandbox_runtime_gc_interval_seconds))

    async def _ensure_runtime_locked(self, workspace: SandboxWorkspace) -> dict[str, Any]:
        await self._require_node(workspace.workspace_id)
        current = await self.refresh_runtime(workspace.workspace_id)
        marker = workspace.metadata_dir / "workspace_sync_failed.json"
        pending = workspace.metadata_dir / "workspace_sync_pending.json"
        if marker.exists() or (pending.exists() and not self._running_commands.get(workspace.workspace_id, 0)):
            if self._running_commands.get(workspace.workspace_id, 0):
                raise RuntimeBusyError(workspace.workspace_id, "等待执行中的命令结束后重试同步。", current)
            await workspace_sync_service.capture_container_delta(
                docker_binary=self._require_docker_binary(), container_name=str(current.get("container_name") or ""), workspace=workspace,
            )
            marker.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)
        now = self._now()
        await self._prime_windows_dns()
        recreate_reason = self._detect_runtime_recreate_reason(current, now, workspace)
        if current.get("status") == "running" and recreate_reason is None:
            return {
                "runtime": current,
                "notice": None,
            }
        if current.get("status") == "executing" and recreate_reason is None:
            return {
                "runtime": current,
                "notice": None,
            }
        # 执行中的容器不因配置漂移(含镜像更新)被打断:
        # 状态刚被 refresh_runtime 校验过(容器确实活着),命令结束后下一次 ensure 会走重建迁移到新镜像。
        # 仅致命原因(过期/不可用)才允许打断执行中的命令。
        if recreate_reason == "runtime_config_changed" and self._active_commands.get(workspace.workspace_id, 0) > 1:
            raise RuntimeBusyError(workspace.workspace_id, "共享资源版本已变化，等待当前命令完成后重试。", current)
        if recreate_reason == "market_skill_mounts_changed" and self._running_commands.get(workspace.workspace_id, 0):
            raise RuntimeBusyError(workspace.workspace_id, "技能目录已变化，等待当前命令完成后重试。", current)

        if current.get("status") == "executing" and recreate_reason in {
            "runtime_config_changed",
            "runtime_spec_missing",
        }:
            return {
                "runtime": current,
                "notice": None,
            }

        if current.get("status") == "terminating" and recreate_reason is None:
            return {
                "runtime": current,
                "notice": None,
            }
        if recreate_reason is None and current.get("status") in {"provisioning", "syncing"}:
            return {
                "runtime": current,
                "notice": None,
            }

        previous_generation = int(current.get("generation") or 0)
        previous_status = str(current.get("status") or "missing")
        if current.get("container_name"):
            await self._collect_locked(workspace.workspace_id, reason=recreate_reason or "runtime_replaced")
        runtime = await self._create_runtime_locked(workspace, generation=previous_generation + 1)
        reason = recreate_reason or ("container_missing" if previous_status != "missing" else "fresh_start")
        notice = {
            "status": "recreated" if previous_generation > 0 else "created",
            "reason": reason,
            "previous_status": previous_status,
            "previous_generation": previous_generation,
            "generation": runtime["generation"],
            "container_name": runtime["container_name"],
            "idle_expires_at": runtime["idle_expires_at"],
        }
        return {
            "runtime": runtime,
            "notice": notice,
        }

    async def ensure_runtime(self, workspace: SandboxWorkspace) -> dict[str, Any]:
        """为需要持久双向进程的能力显式准备会话 runtime。"""
        from app.services.shell_jobs import workspace_access
        lock = self._locks[workspace.workspace_id]
        async with workspace_access(workspace.workspace_id, maintenance=True), lock:
            return await self._ensure_runtime_locked(workspace)

    @asynccontextmanager
    async def skill_edit_lock(self, workspace: SandboxWorkspace):
        async with self._locks[workspace.workspace_id]:
            if self._running_commands.get(workspace.workspace_id, 0):
                raise RuntimeError("请等待工作区命令结束后再保存个人技能。")
            yield

    async def _create_runtime_locked(self, workspace: SandboxWorkspace, *, generation: int) -> dict[str, Any]:
        await self._require_node(workspace.workspace_id)
        docker_binary = self._require_docker_binary()
        conversation = store_service.get_conversation_by_session(workspace.owner_session_id) or {}
        baseline_root = shared_skill_service.pin_baseline(workspace)
        runtime_image = await platform_runtime_image_service.ensure_workspace_runtime_image(conversation.get("platform_id"), baseline_root)
        proxy_config = platform_sandbox_proxy_service.resolve_for_platform(conversation.get("platform_id"))
        created_at = utcnow_iso()
        max_expires_at = self._to_iso(self._now() + timedelta(seconds=settings.sandbox_runtime_max_age_seconds))
        idle_expires_at = self._to_iso(self._now() + timedelta(seconds=settings.sandbox_runtime_idle_ttl_seconds))
        container_name = self._build_container_name(workspace.workspace_id, generation)
        skill_views = market_skill_workspace.views(workspace)
        run_args = await asyncio.to_thread(self._build_run_args, workspace, container_name, runtime_image,
                                           proxy_config, skill_views=skill_views)
        metadata = {"runtime_spec": await asyncio.to_thread(self._build_runtime_spec, runtime_image,
                                                            workspace, skill_views=skill_views)}
        runtime = store_service.upsert_workspace_runtime(
            workspace_id=workspace.workspace_id,
            owner_session_id=workspace.owner_session_id,
            conversation_id=conversation.get("conversation_id"),
            platform_id=conversation.get("platform_id"),
            owner_user_id=conversation.get("owner_user_id"),
            external_user_id=conversation.get("external_user_id"),
            container_name=container_name,
            container_id=None,
            image=runtime_image,
            status="provisioning",
            generation=generation,
            network_mode=self._runtime_network_mode(),
            created_at=created_at,
            updated_at=created_at,
            last_started_at=None,
            last_used_at=None,
            idle_expires_at=idle_expires_at,
            max_expires_at=max_expires_at,
            destroyed_at=None,
            destroy_reason=None,
            restart_count=0,
            workspace_root=str(workspace.root),
            home_root=str(workspace.home_dir),
            metadata=metadata,
        )
        process = await asyncio.create_subprocess_exec(
            docker_binary,
            *run_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **self._subprocess_kwargs(),
        )
        stdout_bytes, stderr_bytes = await process.communicate()
        if process.returncode != 0:
            stderr_text = self._decode_output(stderr_bytes).strip() or self._decode_output(stdout_bytes).strip()
            store_service.upsert_workspace_runtime(
                workspace_id=workspace.workspace_id,
                owner_session_id=workspace.owner_session_id,
                conversation_id=conversation.get("conversation_id"),
                platform_id=conversation.get("platform_id"),
                owner_user_id=conversation.get("owner_user_id"),
                external_user_id=conversation.get("external_user_id"),
                container_name=container_name,
                container_id=None,
                image=runtime_image,
                status="failed_start",
                generation=generation,
                network_mode=self._runtime_network_mode(),
                created_at=created_at,
                updated_at=utcnow_iso(),
                last_started_at=None,
                last_used_at=None,
                idle_expires_at=idle_expires_at,
                max_expires_at=max_expires_at,
                destroyed_at=utcnow_iso(),
                destroy_reason=stderr_text or "container_create_failed",
                restart_count=0,
                workspace_root=str(workspace.root),
                home_root=str(workspace.home_dir),
                metadata=await asyncio.to_thread(self._build_runtime_metadata, runtime_image, workspace),
            )
            raise RuntimeStartError(
                workspace_id=workspace.workspace_id,
                summary=stderr_text or "创建会话 runtime 失败。",
                runtime={
                    "status": "failed_start",
                    "generation": generation,
                    "container_name": container_name,
                    "image": runtime_image,
                    "destroy_reason": stderr_text or "container_create_failed",
                },
            )
        container_id = self._decode_output(stdout_bytes).strip() or None
        runtime = store_service.upsert_workspace_runtime(
            workspace_id=workspace.workspace_id,
            owner_session_id=workspace.owner_session_id,
            conversation_id=conversation.get("conversation_id"),
            platform_id=conversation.get("platform_id"),
            owner_user_id=conversation.get("owner_user_id"),
            external_user_id=conversation.get("external_user_id"),
            container_name=container_name,
            container_id=container_id,
            image=runtime_image,
            status="running",
            generation=generation,
            network_mode=self._runtime_network_mode(),
            created_at=created_at,
            updated_at=utcnow_iso(),
            last_started_at=created_at,
            last_used_at=created_at,
            idle_expires_at=idle_expires_at,
            max_expires_at=max_expires_at,
            destroyed_at=None,
            destroy_reason=None,
            restart_count=0,
            workspace_root=str(workspace.root),
            home_root=str(workspace.home_dir),
            metadata=metadata,
        )
        try:
            if skill_views:
                await self._verify_market_skill_mounts(docker_binary, container_name, skill_views)
            await workspace_sync_service.hydrate_container(
                docker_binary=docker_binary,
                container_name=container_name,
                workspace=workspace,
            )
        except Exception as exc:
            destroy_reason = str(exc) or "workspace_hydration_failed"
            await self._collect_locked(workspace.workspace_id, reason="workspace_hydration_failed")
            store_service.upsert_workspace_runtime(
                workspace_id=workspace.workspace_id,
                owner_session_id=workspace.owner_session_id,
                conversation_id=conversation.get("conversation_id"),
                platform_id=conversation.get("platform_id"),
                owner_user_id=conversation.get("owner_user_id"),
                external_user_id=conversation.get("external_user_id"),
                container_name=container_name,
                container_id=container_id,
                image=runtime_image,
                status="failed_start",
                generation=generation,
                network_mode=self._runtime_network_mode(),
                created_at=created_at,
                updated_at=utcnow_iso(),
                last_started_at=created_at,
                last_used_at=created_at,
                idle_expires_at=idle_expires_at,
                max_expires_at=max_expires_at,
                destroyed_at=utcnow_iso(),
                destroy_reason=destroy_reason,
                restart_count=0,
                workspace_root=str(workspace.root),
                home_root=str(workspace.home_dir),
                metadata=await asyncio.to_thread(self._build_runtime_metadata, runtime_image, workspace),
            )
            raise RuntimeStartError(
                workspace_id=workspace.workspace_id,
                summary=f"初始化会话增量失败: {destroy_reason}",
                runtime={
                    "status": "failed_start",
                    "generation": generation,
                    "container_name": container_name,
                    "image": runtime_image,
                    "destroy_reason": destroy_reason,
                },
            ) from None
        return runtime

    async def _collect_locked(self, workspace_id: str, *, reason: str) -> dict[str, Any] | None:
        record = store_service.get_workspace_runtime(workspace_id)
        if record is None:
            return None
        await self._require_node(workspace_id)
        if self._has_unsynced_files(record):
            raise RuntimeBusyError(workspace_id, "同步尚未完成，保留容器以避免丢失会话文件。", record)
        container_name = str(record.get("container_name") or "")
        if container_name:
            docker_binary = self._resolve_docker_binary()
            if docker_binary:
                process = await asyncio.create_subprocess_exec(
                    docker_binary,
                    "rm",
                    "-f",
                    container_name,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    **self._subprocess_kwargs(),
                )
                _, error = await process.communicate()
                # Docker 不可用时不能把状态写成已回收，只有明确不存在才能视为幂等成功。
                missing = self._decode_output(error or b"").strip() in {
                    f"Error response from daemon: No such container: {container_name}",
                    f"Error: No such container: {container_name}",
                }
                if process.returncode == 0 or missing:
                    await asyncio.to_thread(market_skill_workspace.unmount_workspace, workspace_id)
                elif settings.clustered:
                    raise RuntimeBusyError(workspace_id, "无法确认容器已回收，请检查 Docker 后重试。", record)
                elif (record.get("metadata", {}).get("runtime_spec") or {}).get("market_skill_views"):
                    if await self._inspect_container_state(container_name) is not None:
                        raise RuntimeBusyError(workspace_id, "旧技能挂载尚未释放，请等待容器退出。", record)
                    await asyncio.to_thread(market_skill_workspace.unmount_workspace, workspace_id)
            elif settings.clustered:
                raise RuntimeBusyError(workspace_id, "未找到 Docker，无法回收容器。", record)
        destroyed_at = utcnow_iso()
        status = "expired" if reason.endswith("_expired") else "collected"
        return store_service.upsert_workspace_runtime(
            workspace_id=workspace_id,
            owner_session_id=str(record.get("owner_session_id") or ""),
            conversation_id=record.get("owner_conversation_id"),
            platform_id=record.get("platform_id"),
            owner_user_id=record.get("owner_user_id"),
            external_user_id=record.get("external_user_id"),
            container_name=record.get("container_name"),
            container_id=record.get("container_id"),
            image=str(record.get("image") or settings.sandbox_docker_image),
            status=status,
            generation=int(record.get("generation") or 0),
            network_mode=str(record.get("network_mode") or self._runtime_network_mode()),
            created_at=str(record.get("created_at") or destroyed_at),
            updated_at=destroyed_at,
            last_started_at=record.get("last_started_at"),
            last_used_at=record.get("last_used_at"),
            idle_expires_at=record.get("idle_expires_at"),
            max_expires_at=record.get("max_expires_at"),
            destroyed_at=destroyed_at,
            destroy_reason=reason,
            restart_count=int(record.get("restart_count") or 0),
            workspace_root=str(record.get("workspace_root") or ""),
            home_root=str(record.get("home_root") or ""),
            metadata=record.get("metadata") or {},
        )

    async def _persist_runtime(
        self,
        *,
        workspace_id: str,
        workspace: SandboxWorkspace,
        runtime: dict[str, Any],
        status: str,
        last_used_at: datetime,
        idle_expires_at: str,
    ) -> dict[str, Any]:
        return store_service.upsert_workspace_runtime(
            workspace_id=workspace_id,
            owner_session_id=str(runtime.get("owner_session_id") or workspace.owner_session_id),
            conversation_id=runtime.get("owner_conversation_id"),
            platform_id=runtime.get("platform_id"),
            owner_user_id=runtime.get("owner_user_id"),
            external_user_id=runtime.get("external_user_id"),
            container_name=runtime.get("container_name"),
            container_id=runtime.get("container_id"),
            image=str(runtime.get("image") or settings.sandbox_docker_image),
            status=status,
            generation=int(runtime.get("generation") or 0),
            network_mode=str(runtime.get("network_mode") or self._runtime_network_mode()),
            created_at=str(runtime.get("created_at") or utcnow_iso()),
            updated_at=utcnow_iso(),
            last_started_at=runtime.get("last_started_at"),
            last_used_at=self._to_iso(last_used_at),
            idle_expires_at=idle_expires_at,
            max_expires_at=runtime.get("max_expires_at"),
            destroyed_at=None if status in {"running", "executing", "terminating", "syncing"} else runtime.get("destroyed_at"),
            destroy_reason=None if status in {"running", "executing", "terminating", "syncing"} else runtime.get("destroy_reason"),
            restart_count=int(runtime.get("restart_count") or 0),
            workspace_root=str(workspace.root),
            home_root=str(workspace.home_dir),
            metadata=runtime.get("metadata") or await asyncio.to_thread(self._build_runtime_metadata,
                                                                       str(runtime.get("image") or ""), workspace),
        )

    def _build_run_args(
        self,
        workspace: SandboxWorkspace,
        container_name: str,
        image: str,
        proxy_config: EffectiveSandboxProxyConfig | None = None,
        *,
        skill_views: list[SkillView] | None = None,
    ) -> list[str]:
        args = [
            "run",
            "-d",
            "--name",
            container_name,
            "--workdir",
            settings.sandbox_docker_work_dir,
            "--memory",
            settings.sandbox_docker_memory,
            "--cpus",
            settings.sandbox_docker_cpus,
            "--pids-limit",
            str(settings.sandbox_docker_pids_limit),
            "--security-opt",
            "no-new-privileges:true",
            "--cap-drop",
            "ALL",
            "--mount",
            (
                "type=bind,"
                f"src={workspace.root.resolve()},"
                "dst=/aether/session-host,readonly"
            ),
            "--env",
            f"AETHER_WORKSPACE_ID={workspace.workspace_id}",
            "--env",
            f"AETHER_SANDBOX_ROOT={settings.sandbox_docker_workspace_mount}",
            "--env",
            f"AETHER_SKILLS_DIR={settings.sandbox_docker_skills_dir}",
            "--env",
            f"AETHER_WORK_DIR={settings.sandbox_docker_work_dir}",
            "--env",
            f"AETHER_LOGS_DIR={settings.sandbox_docker_logs_dir}",
            "--env",
            f"HOME={settings.sandbox_docker_home_dir}",
            "--env",
            (
                "PATH="
                f"{settings.sandbox_docker_home_dir}/.local/bin:"
                "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            ),
            "--env",
            f"XDG_CACHE_HOME={settings.sandbox_docker_cache_dir}",
            "--env",
            f"XDG_CONFIG_HOME={settings.sandbox_docker_home_dir}/.config",
            "--env",
            "PYTHONIOENCODING=utf-8",
            "--env",
            "TERM=xterm-256color",
            "--env",
            "FORCE_COLOR=1",
            "--env",
            "CLICOLOR_FORCE=1",
            "--env",
            f"PIP_CACHE_DIR={settings.sandbox_docker_cache_dir}/pip",
            "--env",
            "PIP_ROOT_USER_ACTION=ignore",
            "--env",
            f"DOTNET_CLI_HOME={settings.sandbox_docker_home_dir}",
        ]
        for env_name, env_value in self._build_proxy_env_vars(proxy_config).items():
            args.extend(["--env", f"{env_name}={env_value}"])
        if settings.sandbox_docker_read_only_rootfs:
            args.append("--read-only")
        for tmpfs in settings.sandbox_docker_tmpfs:
            args.extend(["--tmpfs", tmpfs])
        network_mode = self._runtime_network_mode()
        args.extend(["--network", network_mode])
        if network_mode != "none":
            for dns_server in self._runtime_dns_servers():
                if dns_server.strip():
                    args.extend(["--dns", dns_server.strip()])
        args.extend(shared_skill_service.mounts(workspace))
        for view in market_skill_workspace.views(workspace) if skill_views is None else skill_views:
            mounted = market_skill_workspace.mount(workspace, view)
            mode = ",readonly" if view.scope == "platform" else ""
            args.extend(["--mount", f"type=bind,src={mounted},dst={view.logical}{mode}"])
        for source, destination in ((workspace.home_dir, settings.sandbox_docker_home_dir),
                                    (workspace.cache_dir, settings.sandbox_docker_cache_dir),
                                    (workspace.logs_dir, settings.sandbox_docker_logs_dir)):
            args.extend(["--mount", f"type=bind,src={source.resolve()},dst={destination}"])
        args.append(image)
        args.extend(
            [
                "/bin/bash",
                "-lc",
                self._build_runtime_bootstrap_script(workspace),
            ]
        )
        return args

    async def _verify_market_skill_mounts(self, docker_binary: str, container_name: str, views: list[SkillView]) -> None:
        # A Docker daemon in a different mount namespace may see the empty mountpoint
        # instead of the mounted overlay. Reject it before any command can run.
        script = (
            "import sys; "
            "mounts={a.split()[4]:b.split()[0] for a,b in "
            "(line.split(' - ',1) for line in open('/proc/self/mountinfo'))}; "
            "sys.exit(0 if all(mounts.get(path)=='overlay' for path in sys.argv[1:]) else 1)"
        )
        process = await asyncio.create_subprocess_exec(
            docker_binary, "exec", container_name, "python3", "-c", script, *(view.logical for view in views),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        if await asyncio.wait_for(process.wait(), timeout=15) != 0:
            raise RuntimeError("Docker 无法看到宿主共享技能挂载，请检查挂载命名空间。")

    def _build_exec_args(
        self,
        container_name: str,
        shell: str,
        command: str,
        proxy_config: EffectiveSandboxProxyConfig | None = None,
    ) -> list[str]:
        args = [
            "exec",
            "--user",
            settings.sandbox_docker_user.strip() or f"{self._sandbox_uid()}:{self._sandbox_gid()}",
            "--workdir",
            settings.sandbox_docker_work_dir,
            "--env",
            f"HOME={settings.sandbox_docker_home_dir}",
            "--env",
            (
                "PATH="
                f"{settings.sandbox_docker_home_dir}/.local/bin:"
                "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            ),
            "--env",
            f"XDG_CACHE_HOME={settings.sandbox_docker_cache_dir}",
            "--env",
            f"XDG_CONFIG_HOME={settings.sandbox_docker_home_dir}/.config",
            "--env",
            f"PIP_CACHE_DIR={settings.sandbox_docker_cache_dir}/pip",
            "--env",
            f"PYTHONUSERBASE={settings.sandbox_docker_home_dir}/.local",
            "--env",
            f"AETHER_SANDBOX_ROOT={settings.sandbox_docker_workspace_mount}",
            "--env",
            f"AETHER_SKILLS_DIR={settings.sandbox_docker_skills_dir}",
            "--env",
            f"AETHER_WORK_DIR={settings.sandbox_docker_work_dir}",
            "--env",
            f"AETHER_LOGS_DIR={settings.sandbox_docker_logs_dir}",
            "--env",
            "TERM=xterm-256color",
            "--env",
            "COLORTERM=truecolor",
            "--env",
            "FORCE_COLOR=1",
            "--env",
            "CLICOLOR_FORCE=1",
            "--env",
            "PYTHONUNBUFFERED=1",
        ]
        for env_name, env_value in self._build_proxy_env_vars(proxy_config).items():
            args.extend(["--env", f"{env_name}={env_value}"])
        args.append(container_name)
        if shell == "bash":
            return [*args, "/bin/bash", "-lc", command]
        if shell == "powershell":
            return [*args, "pwsh", "-NoLogo", "-NoProfile", "-Command", command]
        raise RuntimeError(f"暂不支持的 shell 类型: {shell}")

    def _wrap_command_for_terminal(self, command: str) -> str:
        quoted = shlex.quote(command)
        return (
            "if command -v script >/dev/null 2>&1; then "
            f"script -q -e -f -c {quoted} /dev/null; "
            f"else exec /bin/bash -lc {quoted}; fi"
        )

    async def _inspect_container_state(self, container_name: str) -> str | None:
        if not container_name:
            return None
        docker_binary = self._resolve_docker_binary()
        if not docker_binary:
            return None
        process = await asyncio.create_subprocess_exec(
            docker_binary,
            "inspect",
            "--format",
            "{{.State.Status}}",
            container_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **self._subprocess_kwargs(),
        )
        stdout_bytes, _ = await process.communicate()
        if process.returncode != 0:
            return None
        return self._decode_output(stdout_bytes).strip() or None

    def _detect_expired_reason(self, runtime: dict[str, Any], now: datetime) -> str | None:
        if runtime.get("status") == "missing":
            return None
        if runtime.get("status") in {"failed", "collected", "expired"}:
            return runtime.get("destroy_reason") or "runtime_unavailable"
        idle_expires_at = self._parse_dt(runtime.get("idle_expires_at"))
        if idle_expires_at and idle_expires_at <= now:
            return "idle_ttl_expired"
        max_expires_at = self._parse_dt(runtime.get("max_expires_at"))
        if max_expires_at and max_expires_at <= now:
            return "max_age_expired"
        return None

    def _build_container_name(self, workspace_id: str, generation: int) -> str:
        return f"aethercore-ws-{workspace_id[:18]}-g{generation}"

    def _runtime_network_mode(self) -> str:
        if not settings.sandbox_allow_network:
            return "none"
        configured = settings.sandbox_docker_network_mode.strip()
        return configured or "bridge"

    def _build_runtime_bootstrap_script(self, workspace: SandboxWorkspace) -> str:
        if workspace.baseline_root is None:
            return (
                "mkdir -p "
                f"{shlex.quote(settings.sandbox_docker_skills_dir)} "
                f"{shlex.quote(settings.sandbox_docker_work_dir)} "
                f"{shlex.quote(settings.sandbox_docker_logs_dir)} "
                f"{shlex.quote(settings.sandbox_docker_home_dir)} "
                f"{shlex.quote(settings.sandbox_docker_cache_dir)}"
                "; while true; do sleep 3600; done"
            )

        return (
            "mkdir -p "
            f"{shlex.quote(settings.sandbox_docker_skills_dir)} "
            f"{shlex.quote(settings.sandbox_docker_work_dir)} "
            f"{shlex.quote(settings.sandbox_docker_logs_dir)} "
            f"{shlex.quote(settings.sandbox_docker_home_dir)} "
            f"{shlex.quote(settings.sandbox_docker_cache_dir)}"
            "; while true; do sleep 3600; done"
        )

    def _build_runtime_metadata(self, image: str, workspace: SandboxWorkspace) -> dict[str, Any]:
        return {
            "runtime_spec": self._build_runtime_spec(image, workspace),
        }

    def _build_runtime_spec(self, image: str | None = None, workspace: SandboxWorkspace | None = None,
                            *, skill_views: list[SkillView] | None = None) -> dict[str, Any]:
        spec = {
            "image": image or settings.sandbox_docker_image,
            "network_mode": self._runtime_network_mode(),
            "dns_servers": self._runtime_dns_servers(),
            "user": settings.sandbox_docker_user.strip() or f"{self._sandbox_uid()}:{self._sandbox_gid()}",
            "read_only_rootfs": bool(settings.sandbox_docker_read_only_rootfs),
            "workspace_mount": settings.sandbox_docker_workspace_mount,
            "work_dir": settings.sandbox_docker_work_dir,
            "home_dir": settings.sandbox_docker_home_dir,
            "cache_dir": settings.sandbox_docker_cache_dir,
            "workspace_sync_version": 2,
            "shared_skills": sorted(shared_skill_service.references(workspace)) if workspace else [],
            "baseline_mode": "image" if workspace and workspace.baseline_root is not None else "direct",
            "baseline_root": str(workspace.baseline_root.resolve()) if workspace and workspace.baseline_root is not None else "",
        }
        views = market_skill_workspace.views(workspace) if skill_views is None and workspace is not None else skill_views
        if views:
            spec["market_skill_views"] = {view.alias: [view.package_id, view.scope,
                market_skill_workspace.generation(workspace.workspace_id, view)] for view in views}
        return spec

    def _sandbox_uid(self) -> int:
        configured = settings.sandbox_docker_user.strip()
        if ":" in configured:
            user, _, _ = configured.partition(":")
            if user.isdigit():
                return int(user)
        if configured.isdigit():
            return int(configured)
        return self._DEFAULT_SANDBOX_UID

    def _sandbox_gid(self) -> int:
        configured = settings.sandbox_docker_user.strip()
        if ":" in configured:
            _, _, group = configured.partition(":")
            if group.isdigit():
                return int(group)
            user, _, _ = configured.partition(":")
            if user.isdigit():
                return int(user)
        if configured.isdigit():
            return int(configured)
        return self._DEFAULT_SANDBOX_GID

    def _detect_runtime_recreate_reason(
        self,
        runtime: dict[str, Any],
        now: datetime,
        workspace: SandboxWorkspace | None = None,
    ) -> str | None:
        expired_reason = self._detect_expired_reason(runtime, now)
        if expired_reason is not None:
            return expired_reason
        return self._detect_runtime_spec_drift(runtime, workspace)

    def _detect_runtime_spec_drift(self, runtime: dict[str, Any], workspace: SandboxWorkspace | None = None) -> str | None:
        if runtime.get("status") == "missing":
            return None
        metadata = runtime.get("metadata") or {}
        current_spec = metadata.get("runtime_spec")
        desired_spec = self._build_runtime_spec(
            self._resolve_runtime_image({"platform_id": runtime.get("platform_id")}, workspace),
            workspace,
        )
        if current_spec and current_spec.get("market_skill_views") != desired_spec.get("market_skill_views"):
            return "market_skill_mounts_changed"
        if not current_spec:
            return "runtime_spec_missing"
        if current_spec != desired_spec:
            return "runtime_config_changed"
        return None

    def _resolve_runtime_image(self, conversation: dict[str, Any], workspace: SandboxWorkspace | None = None) -> str:
        platform_id = conversation.get("platform_id")
        if workspace is not None and workspace.baseline_root is not None:
            return platform_runtime_image_service.resolve_for_workspace(
                int(platform_id) if platform_id is not None else None,
                workspace.baseline_root if workspace.baseline_root.is_dir() else shared_skill_service.baseline_root(workspace),
            )
        return platform_runtime_image_service.resolve_for_platform(int(platform_id)) if platform_id is not None else settings.sandbox_docker_image

    def _resolve_docker_binary(self) -> str | None:
        configured = settings.sandbox_docker_command.strip()
        candidates = [
            shutil.which(configured),
            shutil.which("docker.exe"),
            configured if Path(configured).suffix else None,
        ]
        for candidate in candidates:
            if not candidate:
                continue
            if Path(candidate).exists() or shutil.which(candidate):
                return candidate
        return None

    def _require_docker_binary(self) -> str:
        docker_binary = self._resolve_docker_binary()
        if not docker_binary:
            raise RuntimeError("未找到 docker 可执行文件，无法启动容器沙箱。")
        return docker_binary

    def _subprocess_kwargs(self) -> dict[str, Any]:
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            return {"creationflags": subprocess.CREATE_NO_WINDOW}
        return {}

    def _decode_output(self, value: bytes) -> str:
        if not value:
            return ""
        for encoding in ("utf-8", "utf-16-le", "utf-16", "gbk"):
            try:
                decoded = value.decode(encoding)
                if "\x00" in decoded:
                    decoded = decoded.replace("\x00", "")
                return decoded
            except UnicodeDecodeError:
                continue
        return value.decode("utf-8", errors="replace").replace("\x00", "")

    def _truncate(self, value: str) -> str:
        if len(value) <= settings.sandbox_output_char_limit:
            return value
        return f"{value[:settings.sandbox_output_char_limit]}\n\n[输出已截断]"

    async def _run_shell_command(
        self,
        workspace: SandboxWorkspace,
        *,
        runtime: dict[str, Any],
        runtime_notice: dict[str, Any] | None,
        command: str,
        shell: str,
        timeout_seconds: int | None,
        allow_network_recovery: bool,
        session: AgentSession | None,
        run_id: str | None,
        output_callback: SandboxOutputCallback | None,
    ) -> SandboxCommandResult:
        effective_timeout = self._effective_timeout_seconds(timeout_seconds)
        runtime_status = str(runtime.get("status") or "")
        if runtime_status in {"failed_start", "failed_runtime", "exited"}:
            raise RuntimeStartError(
                workspace_id=workspace.workspace_id,
                summary="沙箱 runtime 未能处于可执行状态，请重建运行环境。",
                runtime={
                    "status": runtime_status,
                    "generation": runtime.get("generation"),
                    "container_name": runtime.get("container_name"),
                    "destroy_reason": runtime.get("destroy_reason"),
                    "image": runtime.get("image"),
                },
            )
        container_name = str(runtime["container_name"])
        now = self._now()
        await self._persist_runtime(
            workspace_id=workspace.workspace_id,
            workspace=workspace,
            runtime=runtime,
            status="executing",
            last_used_at=now,
            idle_expires_at=self._to_iso(now + timedelta(seconds=settings.sandbox_runtime_idle_ttl_seconds)),
        )
        # 命令执行前持久化待同步标记；即使随后磁盘写满或 API 崩溃也不会被 GC 当成已落盘。
        workspace_sync_service._write_json(workspace.metadata_dir / "workspace_sync_pending.json", {"container": container_name})
        started_at = time.perf_counter()
        process: asyncio.subprocess.Process | None = None
        try:
            process = await self._create_exec_process(container_name, shell, command)
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                self._collect_stream_output(process, output_callback=output_callback),
                timeout=effective_timeout,
            )
        except asyncio.CancelledError:
            workspace_sync_service._write_json(workspace.metadata_dir / "workspace_sync_failed.json", {"container": container_name, "error": "command_cancelled"})
            if process is not None:
                await self._terminate_process(process, container_name=container_name)
            now = self._now()
            other_commands = self._active_commands.get(workspace.workspace_id, 1) - 1 > 0
            await self._persist_runtime(
                workspace_id=workspace.workspace_id,
                workspace=workspace,
                runtime=runtime,
                status="executing" if other_commands else "terminating",
                last_used_at=now,
                idle_expires_at=self._to_iso(now + timedelta(seconds=settings.sandbox_runtime_idle_ttl_seconds)),
            )
            raise
        except asyncio.TimeoutError:
            workspace_sync_service._write_json(workspace.metadata_dir / "workspace_sync_failed.json", {"container": container_name, "error": "command_timeout"})
            if process is not None:
                await self._terminate_process(process, container_name=container_name)
            now = self._now()
            other_commands = self._active_commands.get(workspace.workspace_id, 1) - 1 > 0
            await self._persist_runtime(
                workspace_id=workspace.workspace_id,
                workspace=workspace,
                runtime=runtime,
                status="executing" if other_commands else "failed_runtime",
                last_used_at=now,
                idle_expires_at=self._to_iso(now + timedelta(seconds=settings.sandbox_runtime_idle_ttl_seconds)),
            )
            raise RuntimeBusyError(
                workspace_id=workspace.workspace_id,
                summary=f"命令执行超过 {effective_timeout} 秒仍未完成，当前沙箱可能卡住。可以继续等待，或调用 rebuild_runtime 重建沙箱。",
                runtime={
                    "status": "failed_runtime",
                    "generation": runtime.get("generation"),
                    "container_name": runtime.get("container_name"),
                    "destroy_reason": "command_timeout",
                },
            ) from None
        except BaseException:
            if process is not None:
                await self._terminate_process(process, container_name=container_name)
            raise
        duration_ms = int((time.perf_counter() - started_at) * 1000)
        stdout_text = self._decode_output(stdout_bytes)
        stderr_text = self._decode_output(stderr_bytes)
        exit_code = process.returncode or 0

        if (
            allow_network_recovery
            and self._runtime_network_mode() != "none"
            and exit_code != 0
            and self._is_retryable_dns_failure(stdout_text, stderr_text)
            and self._active_commands.get(workspace.workspace_id, 1) <= 1
        ):
            try:
                await workspace_sync_service.capture_container_delta(
                    docker_binary=self._require_docker_binary(), container_name=container_name, workspace=workspace,
                )
            except Exception as exc:
                workspace_sync_service._write_json(workspace.metadata_dir / "workspace_sync_failed.json", {"container": container_name, "error": str(exc)})
                raise
            (workspace.metadata_dir / "workspace_sync_pending.json").unlink(missing_ok=True)
            await self._collect_locked(workspace.workspace_id, reason="dns_resolution_failure")
            self._host_dns_servers_cache = None
            self._running_commands[workspace.workspace_id] -= 1
            try:
                return await self._run_admitted(
                    workspace,
                    command=command,
                    shell=shell,
                    timeout_seconds=effective_timeout,
                    allow_network_recovery=False,
                    session=session,
                    run_id=run_id,
                    output_callback=output_callback,
                )
            finally:
                self._running_commands[workspace.workspace_id] += 1

        now = self._now()
        async with self._locks[workspace.workspace_id]:
            if self._running_commands.get(workspace.workspace_id, 1) <= 1:
                marker = workspace.metadata_dir / "workspace_sync_failed.json"
                try:
                    await workspace_sync_service.capture_container_delta(
                        docker_binary=self._require_docker_binary(), container_name=container_name, workspace=workspace,
                    )
                    marker.unlink(missing_ok=True)
                    (workspace.metadata_dir / "workspace_sync_pending.json").unlink(missing_ok=True)
                except Exception as exc:
                    workspace_sync_service._write_json(marker, {"container": container_name, "error": str(exc)})
                    raise
            runtime = await self._persist_runtime(
                workspace_id=workspace.workspace_id,
                workspace=workspace,
                runtime=runtime,
                status="running",
                last_used_at=now,
                idle_expires_at=self._to_iso(now + timedelta(seconds=settings.sandbox_runtime_idle_ttl_seconds)),
            )
        return SandboxCommandResult(
            command=command,
            shell=shell,
            executor="docker",
            exit_code=exit_code,
            stdout=self._truncate(stdout_text),
            stderr=self._truncate(stderr_text),
            duration_ms=duration_ms,
            log_path="",
            runtime_metadata=runtime_notice
            or {
                "status": runtime["status"],
                "generation": runtime["generation"],
                "container_name": runtime["container_name"],
                "idle_expires_at": runtime["idle_expires_at"],
                "timeout_seconds": effective_timeout,
},
        )

    def _effective_timeout_seconds(self, requested_timeout: int | None) -> int:
        default_timeout = max(1, int(settings.sandbox_command_timeout_seconds))
        max_timeout = int(settings.sandbox_command_max_timeout_seconds)
        if max_timeout <= 0:
            if requested_timeout is None:
                return default_timeout
            return max(1, int(requested_timeout))
        max_timeout = max(default_timeout, max_timeout)
        if requested_timeout is None:
            return min(default_timeout, max_timeout)
        return max(1, min(int(requested_timeout), max_timeout))

    def _map_container_state_to_runtime_status(self, state: str) -> str:
        normalized = str(state or "").strip().lower()
        mapping = {
            "running": "running",
            "created": "provisioning",
            "restarting": "terminating",
            "paused": "running",
            "dead": "failed_runtime",
            "exited": "failed_runtime",
            "removing": "terminating",
        }
        return mapping.get(normalized, normalized or "failed_runtime")

    async def _collect_stream_output(
        self,
        process: asyncio.subprocess.Process,
        *,
        output_callback: SandboxOutputCallback | None,
    ) -> tuple[bytes, bytes]:
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        async def read_stream(stream: asyncio.StreamReader | None, sink: list[bytes], stream_name: str) -> None:
            if stream is None:
                return
            while True:
                try:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    sink.append(chunk)
                    if output_callback is not None:
                        await output_callback(stream_name, self._decode_output(chunk))
                except OSError:
                    break

        try:
            await asyncio.gather(
                read_stream(process.stdout, stdout_chunks, "stdout"),
                read_stream(process.stderr, stderr_chunks, "stderr"),
            )
            await process.wait()
        finally:
            self._close_exec_pty(process)

        return b"".join(stdout_chunks), b"".join(stderr_chunks)

    async def _create_exec_process(
        self,
        container_name: str,
        shell: str,
        command: str,
    ) -> asyncio.subprocess.Process:
        docker_binary = self._require_docker_binary()
        workspace_id = self._extract_workspace_id_from_container_name(container_name)
        runtime = store_service.get_workspace_runtime(workspace_id) if workspace_id else None
        proxy_config = platform_sandbox_proxy_service.resolve_for_platform(runtime.get("platform_id") if runtime else None)
        exec_command = self._wrap_command_for_terminal(command) if shell == "bash" else command
        exec_args = ["exec", "-i", *self._build_exec_args(container_name, shell, exec_command, proxy_config)[1:]]

        if os.name == "nt" or not hasattr(os, "fork"):
            return await asyncio.create_subprocess_exec(
                docker_binary,
                *exec_args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **self._subprocess_kwargs(),
            )

        try:
            import pty
        except ImportError:
            return await asyncio.create_subprocess_exec(
                docker_binary,
                *exec_args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **self._subprocess_kwargs(),
            )

        master_fd = None
        slave_fd = None
        pipe = None
        transport = None

        try:
            master_fd, slave_fd = pty.openpty()
        except OSError:
            return await asyncio.create_subprocess_exec(
                docker_binary,
                *exec_args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **self._subprocess_kwargs(),
            )

        try:
            process = await asyncio.create_subprocess_exec(
                docker_binary,
                *exec_args,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                **self._subprocess_kwargs(),
            )
        except BaseException:
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            raise
        finally:
            if slave_fd is not None:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass

        try:
            loop = asyncio.get_running_loop()
            pipe = os.fdopen(master_fd, "rb", buffering=0)
            # fdopen 成功后所有权交给文件对象，禁止再按旧数字 fd 关闭。
            master_fd = None
            reader = asyncio.StreamReader()
            protocol = asyncio.StreamReaderProtocol(reader)
            transport, _ = await loop.connect_read_pipe(lambda: protocol, pipe)
        except BaseException:
            if transport is not None:
                transport.close()
            elif pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            # 管道绑定失败或被取消时也必须回收已经启动的 docker exec。
            await self._terminate_process(process, container_name=container_name)
            raise

        process.stdout = reader  # type: ignore[attr-defined]
        process.stderr = None  # type: ignore[attr-defined]
        process._pty_transport = transport  # type: ignore[attr-defined]
        process._exec_pty = True  # type: ignore[attr-defined]
        return process

    @staticmethod
    def _close_exec_pty(process: asyncio.subprocess.Process) -> None:
        # 先取走引用，使正常结束、超时和取消共用的清理可重复调用。
        transport = getattr(process, "_pty_transport", None)
        process._pty_transport = None  # type: ignore[attr-defined]
        if transport is not None:
            transport.close()

    async def _terminate_process(
        self,
        process: asyncio.subprocess.Process,
        *,
        container_name: str | None = None,
    ) -> None:
        try:
            await self._terminate_exec_process(process, container_name)
        finally:
            self._close_exec_pty(process)

    async def _terminate_exec_process(
        self, process: asyncio.subprocess.Process, container_name: str | None,
    ) -> None:
        if process.returncode is not None:
            return

        has_pty = bool(getattr(process, "_exec_pty", False))

        try:
            process.terminate()
        except ProcessLookupError:
            await process.wait()
            return
        try:
            if not has_pty and process.stdout is not None:
                await asyncio.wait_for(process.communicate(), timeout=settings.sandbox_cancel_grace_seconds)
            else:
                await asyncio.wait_for(process.wait(), timeout=settings.sandbox_cancel_grace_seconds)
            return
        except (asyncio.TimeoutError, ProcessLookupError):
            pass

        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

        try:
            if not has_pty and process.stdout is not None:
                await asyncio.wait_for(process.communicate(), timeout=settings.sandbox_force_kill_grace_seconds)
            else:
                await asyncio.wait_for(process.wait(), timeout=settings.sandbox_force_kill_grace_seconds)
        except (asyncio.TimeoutError, ProcessLookupError):
            if container_name:
                docker_binary = self._resolve_docker_binary()
                if docker_binary:
                    forced = await asyncio.create_subprocess_exec(
                        docker_binary,
                        "rm",
                        "-f",
                        container_name,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        **self._subprocess_kwargs(),
                    )
                    await forced.communicate()

    def _runtime_dns_servers(self) -> list[str]:
        configured = [item.strip() for item in settings.sandbox_docker_dns_servers if item.strip()]
        if configured:
            return configured
        if not settings.sandbox_docker_auto_dns_from_host:
            return []
        discovered = self._discover_host_dns_servers()
        return list(discovered)

    async def _prime_windows_dns(self) -> None:
        if (os.name != "nt" or self._host_dns_servers_cache is not None or settings.sandbox_docker_dns_servers
                or not settings.sandbox_docker_auto_dns_from_host):
            return
        async with self._host_dns_lock:
            if self._host_dns_servers_cache is None:
                await asyncio.to_thread(self._discover_host_dns_servers)

    def _discover_host_dns_servers(self) -> tuple[str, ...]:
        if self._host_dns_servers_cache is not None:
            return self._host_dns_servers_cache
        discovered: list[str] = []
        if os.name == "nt":
            self._host_dns_servers_cache = tuple(self._discover_windows_dns_servers())
            return self._host_dns_servers_cache
        else:
            discovered = self._discover_resolv_conf_dns_servers(Path("/etc/resolv.conf"))
        if discovered:
            self._host_dns_servers_cache = tuple(discovered)
            return self._host_dns_servers_cache
        return ()

    def _discover_windows_dns_servers(self) -> list[str]:
        try:
            process = subprocess.run(
                [
                    "powershell",
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    (
                        "Get-DnsClientServerAddress -AddressFamily IPv4 "
                        "| Select-Object -ExpandProperty ServerAddresses "
                        "| Where-Object { $_ } "
                        "| Select-Object -Unique"
                    ),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=5,
                **self._subprocess_kwargs(),
            )
        except Exception:
            return []
        if process.returncode != 0:
            return []
        return self._normalize_dns_servers(process.stdout.splitlines())

    def _discover_resolv_conf_dns_servers(self, resolv_conf_path: Path) -> list[str]:
        try:
            lines = resolv_conf_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        values: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or not stripped.startswith("nameserver "):
                continue
            _, _, candidate = stripped.partition(" ")
            values.append(candidate.strip())
        return self._normalize_dns_servers(values)

    def _normalize_dns_servers(self, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for value in values:
            candidate = value.strip()
            if not candidate or candidate in seen:
                continue
            try:
                parsed = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified:
                continue
            normalized.append(candidate)
            seen.add(candidate)
        return normalized

    def _build_passthrough_env_vars(self) -> dict[str, str]:
        passthrough: dict[str, str] = {}
        for env_name in settings.sandbox_docker_env_passthrough:
            if not env_name:
                continue
            env_value = os.environ.get(env_name)
            if env_value:
                passthrough[env_name] = env_value
        return passthrough

    def _build_proxy_env_vars(self, proxy_config: EffectiveSandboxProxyConfig | None) -> dict[str, str]:
        effective = proxy_config or platform_sandbox_proxy_service.resolve_for_platform(None)
        if effective.enabled:
            explicit = effective.to_env_map()
            if explicit:
                return explicit
            if not effective.inherit_host_proxy:
                return {}
        if not effective.inherit_host_proxy:
            return {}
        return self._build_passthrough_env_vars()

    def _extract_workspace_id_from_container_name(self, container_name: str) -> str | None:
        prefix = "aethercore-ws-"
        if not container_name.startswith(prefix):
            return None
        remainder = container_name[len(prefix):]
        if "-g" not in remainder:
            return None
        return remainder.rsplit("-g", 1)[0]

    def _is_retryable_dns_failure(self, stdout_text: str, stderr_text: str) -> bool:
        combined = f"{stdout_text}\n{stderr_text}".lower()
        markers = (
            "temporary failure in name resolution",
            "name or service not known",
            "nodename nor servname provided",
            "failed to establish a new connection",
            "could not resolve host",
            "dial tcp: lookup ",
            "getaddrinfo failed",
        )
        return any(marker in combined for marker in markers)

    def _parse_dt(self, value: Any) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None

    def _to_iso(self, value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat()

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)


workspace_runtime_service = WorkspaceRuntimeService()
