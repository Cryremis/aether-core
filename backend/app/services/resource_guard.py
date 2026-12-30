"""Shared resource leases for declared host tool contracts."""
import asyncio
import hashlib
import json
import secrets
import logging
import time
from contextlib import asynccontextmanager

from app.core.config import settings
from app.services.store import store_service

DDL = """CREATE TABLE IF NOT EXISTS tool_resource_leases (
    scope TEXT NOT NULL, resource TEXT NOT NULL, holder TEXT NOT NULL,
    exclusive INTEGER NOT NULL, expires BIGINT NOT NULL,
    PRIMARY KEY(scope,holder))"""


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def contract(session, descriptor, args):
    tags = descriptor.get("tags") or ()
    entries = [tag.split(":") for tag in tags if tag.startswith("resource:")]
    if not entries:
        return None
    if len(entries) != 1 or len(entries[0]) != 3:
        raise ValueError("Invalid resource tag")
    _, family, field = entries[0]
    value = args.get(field) if field != "*" else None
    # 没有具体 ID 的列表查询、批量操作与整个资源族互斥。
    resource = _digest(str(value).strip()) if type(value) in (int, str) and str(value).strip() else "*"
    return (_digest([session.platform_id, family]), resource, int("execution:parallel-read" not in tags))


def sandbox_full(tx, node, now):
    """Called inside the node admission lock, or an SQLite immediate transaction."""
    used = tx.execute("""SELECT
        (SELECT COUNT(*) FROM shell_jobs WHERE node=? AND state IN ('starting','running') AND heartbeat>=?)
        + (SELECT COUNT(*) FROM tool_resource_leases WHERE resource=? AND expires>?)""",
        (node, now - 90, "sandbox:" + node, now)).fetchone()[0]
    return used >= settings.runtime_sandbox_slots


def _change(action, spec, holder, workspace=None):
    scope, resource, exclusive = spec
    foreground = workspace is not None and not exclusive and settings.clustered
    with store_service._connect(independent=True) as tx:
        if settings.clustered:
            if foreground and action == "claim":
                tx.lock("sandbox-slots:" + settings.runtime_node_id)
            tx.lock("tool-resource:" + scope)
            now = tx.execute("SELECT CAST(EXTRACT(EPOCH FROM clock_timestamp()) AS BIGINT)").fetchone()[0]
        else:
            tx.execute(DDL)
            tx.execute("BEGIN IMMEDIATE")
            now = int(time.time())
        if action == "release":
            tx.execute("DELETE FROM tool_resource_leases WHERE scope=? AND holder=?", (scope, holder))
            return True
        if action == "renew":
            row = tx.execute("UPDATE tool_resource_leases SET expires=? WHERE scope=? AND holder=? AND expires>?",
                             (now + 60, scope, holder, now))
            return row.rowcount == 1
        if workspace is not None:
            from app.services.shell_jobs import DDL as jobs_ddl, has_workspace_job
            if foreground:
                if sandbox_full(tx, settings.runtime_node_id, now):
                    return False
                # 前台租约同时计入本节点预算。维护操作仍用通配符独占工作区。
                resource = "sandbox:" + settings.runtime_node_id
            if not settings.clustered:
                tx.execute(jobs_ddl)
            if has_workspace_job(tx, workspace, now):
                return False
        tx.execute("DELETE FROM tool_resource_leases WHERE scope=? AND expires<=?", (scope, now))
        if tx.execute("""SELECT 1 FROM tool_resource_leases WHERE scope=?
                AND (resource=? OR resource='*' OR ?='*') AND (exclusive=1 OR ?=1) LIMIT 1""",
                (scope, resource, resource, exclusive)).fetchone():
            return False
        tx.execute("INSERT INTO tool_resource_leases VALUES(?,?,?,?,?)",
                   (scope, resource, holder, exclusive, now + 60))
        return True


@asynccontextmanager
async def resource_guard(session, descriptor, args):
    spec = contract(session, descriptor, args)
    if not spec:
        yield
        return
    async with lease(spec):
        yield


@asynccontextmanager
async def lease(spec, workspace=None):
    holder = secrets.token_hex(16)
    deadline = time.monotonic() + 30
    delay = .025
    while True:
        attempt = asyncio.create_task(asyncio.to_thread(_change, "claim", spec, holder, workspace))
        try:
            if await asyncio.shield(attempt):
                break
        except asyncio.CancelledError:
            if await attempt:
                await asyncio.to_thread(_change, "release", spec, holder)
            raise
        if workspace is not None:
            from app.services.workspace_runtime_service import RuntimeBusyError
            raise RuntimeBusyError(workspace, "工作区有冲突的命令或维护操作", {})
        if time.monotonic() >= deadline:
            raise RuntimeError("资源正在使用，未执行调用")
        await asyncio.sleep(delay)
        delay = min(.5, delay * 1.6)
    parent = asyncio.current_task()

    async def watch():
        try:
            while True:
                await asyncio.sleep(12)
                if not await asyncio.to_thread(_change, "renew", spec, holder):
                    break
        except Exception:
            logging.getLogger(__name__).exception('Resource renewal failed')
        parent.cancel("resource lease lost")

    monitor = asyncio.create_task(watch())
    try:
        yield
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
        await asyncio.shield(asyncio.to_thread(_change, "release", spec, holder))
