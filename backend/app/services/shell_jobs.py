"""Durable job handles. Never replay a command after losing its executor."""
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from app.core.config import settings
from app.services.store import store_service
from app.services.tool_result_service import ToolExecutionResult as Result

DDL = """CREATE TABLE IF NOT EXISTS shell_jobs (
    job_id TEXT PRIMARY KEY, owner TEXT NOT NULL, workspace TEXT NOT NULL, node TEXT NOT NULL,
    state TEXT NOT NULL, heartbeat BIGINT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
    cursor_pos BIGINT NOT NULL DEFAULT 0, tail TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT ''
)"""
LIVE = ("starting", "running")


def failure(code, message):
    return Result.failure("shell.job", message, code=code, message=message, retryable=False)


def identity(session):
    binding = [session.session_id, session.workspace_id, session.platform_id,
               session.owner_user_id, session.external_user_id]
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


@contextmanager
def database(*, write=False):
    with store_service._connect(independent=True) as tx:
        if not settings.clustered:
            tx.execute(DDL)
            if write:
                tx.execute("BEGIN IMMEDIATE")
            now = int(time.time())
        else:
            now = tx.execute("SELECT CAST(EXTRACT(EPOCH FROM clock_timestamp()) AS BIGINT)").fetchone()[0]
        yield tx, now


def has_workspace_job(tx, workspace, now):
    # 集群执行器失联时仍可能存在外部副作用，人工核对前不复用同一工作区。
    cutoff = 0 if settings.clustered else now - 90
    return bool(tx.execute("""SELECT 1 FROM shell_jobs WHERE workspace=?
        AND state IN ('starting','running') AND heartbeat>=? LIMIT 1""", (workspace, cutoff)).fetchone())


def workspace_busy(workspace):
    with database() as (tx, now):
        return has_workspace_job(tx, workspace, now)


_executor_workspace = ContextVar("executor_workspace", default=None)


@asynccontextmanager
async def workspace_access(workspace, *, maintenance=False):
    from app.services.resource_guard import lease

    # 独立执行器已由 reserve 占位，不能再次与自己的任务争锁。
    if not maintenance and _executor_workspace.get() == workspace:
        yield
        return
    async with lease(("workspace:" + workspace, "*", int(maintenance)), workspace):
        yield


def reserve(key, owner, workspace):
    with database(write=True) as (tx, now):
        if settings.clustered:
            tx.lock("shell-job-admission")
            if not tx.execute("SELECT 1 FROM workspace_nodes WHERE workspace_id=? AND node_id=? FOR SHARE",
                              (workspace, settings.runtime_node_id)).fetchone():
                return False
        from app.services.resource_guard import DDL as leases_ddl, sandbox_full
        scope = "workspace:" + workspace
        if settings.clustered:
            tx.lock("sandbox-slots:" + settings.runtime_node_id)
            tx.lock("tool-resource:" + scope)
        else:
            tx.execute(leases_ddl)
        if tx.execute("SELECT 1 FROM tool_resource_leases WHERE scope=? AND expires>? LIMIT 1",
                      (scope, now)).fetchone():
            return False
        if settings.clustered:
            tx.execute("DELETE FROM shell_jobs WHERE heartbeat<? AND state NOT IN ('starting','running')",
                       (now - 86400,))
        else:
            tx.execute("DELETE FROM shell_jobs WHERE heartbeat<?", (now - 86400,))
        active = tx.execute("""SELECT COUNT(*),SUM(CASE WHEN owner=? THEN 1 ELSE 0 END)
            FROM shell_jobs WHERE state IN ('starting','running') AND heartbeat>=?""", (owner, now-90)).fetchone()
        if settings.sandbox_executor == "docker" and has_workspace_job(tx, workspace, now):
            return False
        if active[0] >= 128 or (active[1] or 0) >= 4:
            return False
        node = settings.runtime_node_id or "standalone"
        if sandbox_full(tx, node, now):
            return False
        tx.execute("""INSERT INTO shell_jobs(job_id,owner,workspace,node,state,heartbeat)
                    VALUES(?,?,?,?,'starting',?)""",
                   (key, owner, workspace, settings.runtime_node_id or "standalone", now))
        return True


def recent(owner):
    with database() as (tx, now):
        rows = tx.execute("""SELECT job_id,state,heartbeat,cursor_pos,cancelled FROM shell_jobs
            WHERE owner=? AND heartbeat>=? ORDER BY heartbeat DESC, job_id LIMIT 128""",
            (owner, now-86400)).fetchall()
        return [{"job_id": key, "status": ("unknown" if stamp < now-90 else
                 "cancelling" if cancelled else state) if state in LIVE else state,
                 "next_cursor": end} for key, state, stamp, end, cancelled in rows]


def poll(key, owner, cancel):
    with database(write=cancel) as (tx, now):
        if cancel:
            tx.execute("UPDATE shell_jobs SET cancelled=1 WHERE job_id=? AND owner=? AND state IN ('starting','running')",
                       (key, owner))
        row = tx.execute("""SELECT state,heartbeat,cursor_pos,tail,result,cancelled FROM shell_jobs
                            WHERE job_id=? AND owner=? AND heartbeat>=?""", (key, owner, now-86400)).fetchone()
        if not row:
            return None
        if row[0] in LIVE and row[1] < now-90:
            return ("unknown", *row[1:])
        return tuple(row)


def publish(key, state, cursor, tail, result=None):
    with database(write=True) as (tx, now):
        updated = tx.execute("""UPDATE shell_jobs SET state=?, heartbeat=?, cursor_pos=?, tail=?, result=?
            WHERE job_id=? AND state IN ('starting','running') AND heartbeat>=?""",
            (state, now, cursor, tail, json.dumps(result) if result else "", key, now-90))
        if updated.rowcount != 1:
            return False
        return not tx.execute("SELECT cancelled FROM shell_jobs WHERE job_id=?", (key,)).fetchone()[0]


def spawn(key, workspace, args):
    # 命令只进匿名管道，不落入进程参数、环境变量、队列表或服务日志。
    packet = json.dumps({"key": key, "workspace": workspace.workspace_id,
        "owner_session": workspace.owner_session_id, "command": args["command"],
        "shell": args.get("shell"), "timeout_seconds": args.get("timeout_seconds")}).encode()
    options = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    env = dict(os.environ, STORAGE_ROOT=str(settings.resolved_storage_root),
               METADATA_DB_NAME=store_service._db_path.name, SANDBOX_EXECUTOR=settings.sandbox_executor)
    child = subprocess.Popen([sys.executable, "-m", "app.services.shell_jobs"],
        cwd=settings.backend_root, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **options)
    threading.Thread(target=child.wait, daemon=True).start()
    with child.stdin:
        child.stdin.write(packet)


class ShellJobs:
    async def handle(self, session, args):
        owner = identity(session)
        if args.get("list_jobs"):
            return Result.success("shell.jobs", "当前会话最近的后台任务",
                                  {"jobs": await asyncio.to_thread(recent, owner)})
        key = args.get("job_id")
        if not key:
            if not session.workspace or session.workspace_id != session.workspace.workspace_id:
                return failure("JOB_WORKSPACE", "缺少当前工作区绑定")
            key = secrets.token_hex(16)
            from app.services.workspace_runtime_service import workspace_runtime_service
            if workspace_runtime_service.active_command_count(session.workspace_id):
                return failure("JOB_BUSY", "工作区存在执行中的前台命令")
            if not await asyncio.to_thread(reserve, key, owner, session.workspace_id):
                return failure("JOB_LIMIT", "执行节点不可用或后台任务已满")
            try:
                await asyncio.to_thread(spawn, key, session.workspace, args)
            except OSError:
                await asyncio.to_thread(publish, key, "unknown", 0, "")
                return failure("JOB_UNKNOWN", "未确认命令是否启动，请核对执行结果，禁止自动重试")
        deadline = time.monotonic() + args.get("yield_time_ms", 1000) / 1000
        cursor = args.get("cursor", 0)
        cancel = bool(args.get("cancel"))
        while True:
            row = await asyncio.to_thread(poll, key, owner, cancel)
            cancel = False
            if not row:
                return failure("JOB_UNAVAILABLE", "任务不可用或已过期")
            state, _, end, tail, result, cancelling = row
            if state == "cancelled":
                return Result.aborted()
            if state == "completed":
                data = json.loads(result)
                return Result(kind="shell.executed", summary="后台命令已退出",
                              status="success" if data["exit_code"] == 0 else "partial", data=data)
            if state in ("unknown", "failed"):
                return Result.failure("shell.job", "无法确认最终状态", code="JOB_UNKNOWN",
                    message="执行器失联或命令异常，请核对实际状态，不要自动重放命令", retryable=False,
                    data={"job_id": key, "last_cursor": end, "last_output": tail[-4096:]})
            left = deadline - time.monotonic()
            if left <= 0 or (end > cursor and not cancelling):
                start = end - len(tail)
                return Result.success("shell.job", "用 job_id 和 cursor 续读，完成时返回最终结果", {
                    "job_id": key, "status": "cancelling" if cancelling else state,
                    "next_cursor": end, "truncated": cursor < start, "output": tail[max(0, cursor-start):],
                })
            await asyncio.sleep(min(.15, left))


async def execute(packet):
    from app.sandbox.runner import sandbox_runner
    from app.services.workspace_service import workspace_service

    key = packet["key"]
    cursor, tail = 0, ""

    async def append(stream, text):
        nonlocal cursor, tail
        cursor += len(text)
        tail = (tail + text)[-65536:]

    task = None
    try:
        if not await asyncio.to_thread(publish, key, "running", cursor, tail):
            await asyncio.to_thread(publish, key, "cancelled", cursor, tail)
            return
        workspace = await asyncio.to_thread(workspace_service.resolve_workspace,
                                             packet["workspace"], packet["owner_session"])
        token = _executor_workspace.set(packet["workspace"])
        try:
            task = asyncio.create_task(sandbox_runner.run_shell(
                workspace=workspace, command=packet["command"], shell=packet["shell"],
                timeout_seconds=packet["timeout_seconds"], output_callback=append))
        finally:
            _executor_workspace.reset(token)
        while not task.done():
            await asyncio.wait({task}, timeout=.35)
            if not task.done() and not await asyncio.to_thread(publish, key, "running", cursor, tail):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if task.cancelled():
                    await asyncio.to_thread(publish, key, "cancelled", cursor, tail)
                    return
        result = task.result()
        data = {k: getattr(result, k) for k in ("executor", "shell", "exit_code", "duration_ms", "stdout", "stderr", "log_path")}
        data["job_id"] = key
        await asyncio.to_thread(publish, key, "completed", cursor, tail, data)
    except Exception:
        await asyncio.to_thread(publish, key, "failed", cursor, tail)
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


shell_jobs = ShellJobs()

if __name__ == "__main__":
    # -m 将当前模块加载为 __main__，执行器与准入逻辑必须共享同一份 ContextVar。
    from app.services.shell_jobs import execute as execute_job

    asyncio.run(execute_job(json.load(sys.stdin.buffer)))
