"""持久化准入、认领和回收。事务边界之外才运行模型和工具。"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from time import perf_counter

import psycopg2

from app.cluster.database import Lease, LeaseLost, current_lease, transaction
from app.core.config import settings
from app.services.durable_io import durable_io, finish_on_cancel
from app.services.runtime_metrics import metrics
from app.services.store import store_service, utcnow_iso


_admissions = ThreadPoolExecutor(max_workers=settings.runtime_admission_slots, thread_name_prefix="admit")
_pending = {}


def _reserve_snapshots(items):
    started = perf_counter()
    try:
        with transaction(single_statement=True, admission=True) as tx:
            rows = tx.execute("SELECT * FROM admit_snapshots(?,?,?,?)",
                              (json.dumps(items, ensure_ascii=False), settings.runtime_queue_capacity,
                               settings.runtime_tenant_queue_capacity, settings.runtime_queue_deadline_seconds))
            return {rid: (result, admitted) for rid, result, admitted in rows}
    finally:
        metrics.elapsed("dispatch_reserve", started)


async def _flush_snapshots(loop):
    queue = _pending[loop]
    try:
        while queue:
            batch = [queue.popleft() for _ in range(min(len(queue), settings.runtime_admission_batch))]
            try:
                items = [item for item, _, _ in batch]
                for _, _, started in batch:
                    metrics.elapsed("admission_queue", started)
                results = await loop.run_in_executor(_admissions, _reserve_snapshots, items)
                metrics.count("admission_batches")
                metrics.count("admission_batched_runs", len(batch))
            except Exception as exc:
                for _, future, _ in batch:
                    if not future.done():
                        future.set_exception(exc)
                continue
            for item, future, _ in batch:
                if future.done():
                    continue
                try:
                    future.set_result(_outcome(*results[item["rid"]]))
                except Exception as exc:
                    future.set_exception(exc)
    finally:
        _pending.pop(loop, None)


async def _admit_snapshot(run_id, session, inputs, revision, requested_network):
    loop = asyncio.get_running_loop()
    body = json.dumps({**inputs, "allow_network": requested_network}, ensure_ascii=False)
    item = dict(rid=run_id, sid=session.session_id, cid=session.conversation_id, wid=session.workspace_id,
                account=tenant_key(session), body=body, args=inputs, created=utcnow_iso(), rev=revision)
    future = loop.create_future()
    queue = _pending.get(loop)
    if queue is None:
        _pending[loop] = deque([(item, future, perf_counter())])
        loop.create_task(_flush_snapshots(loop), name="snapshot-admission")
    else:
        queue.append((item, future, perf_counter()))
    return await future


async def admit(run_id, session, inputs, **kwargs):
    # API 已按进程限制在途提交数。只隔离短准入事务，回放、会话写入和子任务沿用业务池。
    if settings.runtime_role != "api":
        return await durable_io(reserve, run_id, session, inputs, **kwargs)
    if (settings.runtime_admission_batch > 1 and kwargs.get("revision") is not None
            and kwargs.get("kind", "main") == "main" and not current_lease.get()
            and all(kwargs.get(k) is None for k in ("key", "resume_timeout", "parent_run_id"))
            and len(inputs.get("message", "")) <= 32768):
        return await finish_on_cancel(_admit_snapshot(
            run_id, session, inputs, kwargs["revision"], kwargs.get("requested_network")))
    queued = perf_counter()

    def submit():
        metrics.elapsed("admission_queue", queued)
        return reserve(run_id, session, inputs, **kwargs)

    async def execute():
        return await asyncio.get_running_loop().run_in_executor(_admissions, copy_context().run, submit)

    return await finish_on_cancel(execute())


def tenant_key(session) -> str:
    if session.platform_id is not None:
        return f"platform:{session.platform_id}"
    return f"user:{session.owner_user_id}"


def reserve(run_id, session, inputs, *, parent_run_id=None, kind="main", key=None, resume_timeout=None,
            requested_network=None, revision=None):
    started = perf_counter()
    request = {**inputs, "allow_network": requested_network}
    try:
        with transaction(single_statement=True, admission=settings.runtime_role == "api") as tx:
            result, admitted = tx.execute("""
                SELECT * FROM admit_run(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (run_id, session.session_id, session.conversation_id, session.workspace_id, tenant_key(session),
                  parent_run_id, kind, json.dumps(request, ensure_ascii=False), key, utcnow_iso(),
                  json.dumps(inputs), settings.runtime_queue_capacity, settings.runtime_tenant_queue_capacity,
                  settings.runtime_queue_deadline_seconds, resume_timeout, revision)).fetchone()
    except psycopg2.Error as exc:
        if exc.pgcode not in {"AC409", "AC429"}:
            raise
        result, admitted = ("held" if exc.pgcode == "AC409" else "full"), run_id
    finally:
        metrics.elapsed("dispatch_reserve", started)
    return _outcome(result, admitted)


def _outcome(result, admitted):
    from app.services.agent_run_service import AgentRunBusy, AgentRunCapacity

    if result == "held":
        raise AgentRunBusy("此会话存在结果未知的工具调用，请先核对执行结果")
    if result == "full":
        metrics.count("cluster_admission_rejected")
        raise AgentRunCapacity("当前灰度策略或运行容量限制接入，请稍后重试")
    if result == "closed":
        return None
    if result == "busy":
        raise AgentRunBusy("会话已有任务或幂等键对应另一份请求")
    if result == "stale":
        raise AgentRunBusy("会话版本或归属已变化，请刷新后重试")
    if result not in {"accepted", "replay"}:
        raise RuntimeError("Unexpected admission result")
    return admitted


def ready(run_id, revision):
    with transaction() as tx:
        if not tx.execute("""UPDATE run_dispatch SET state='queued', ready_at=clock_timestamp(), checkpoint=jsonb_build_object(
                'version',1,'ledger_revision',?::bigint,'boundary','before_engine')
                WHERE run_id=? AND state='admitting' AND deadline>clock_timestamp() AND cancel_at IS NULL
                RETURNING run_id""", (revision, run_id)).fetchone():
            raise LeaseLost("Admission expired or was cancelled")


def claim(owner: str, node: str, *, child_only=False):
    claims = claim_many(owner, node, limit=1, child_only=child_only)
    return claims[0] if claims else None


def claim_many(owner: str, node: str, *, limit: int, child_only=False):
    if limit <= 0:
        return []
    started = perf_counter()
    with transaction(single_statement=True) as tx:
        rows = tx.execute("SELECT * FROM claim_runs(?,?,?,?,?)",
                          (owner, node, child_only, min(limit, settings.runtime_claim_batch),
                           settings.runtime_lease_seconds)).fetchall()
    metrics.elapsed("dispatch_claim", started)
    metrics.count("claimed", len(rows))
    return [(Lease(rid, owner, epoch, tenant),
             dict(run_id=rid, input=inputs, workspace_id=wid, session_id=sid, checkpoint=checkpoint))
            for rid, inputs, wid, sid, checkpoint, epoch, tenant in rows]


def begin(lease: Lease, revision: int):
    with transaction(single_statement=True) as tx:
        updated = tx.execute("""WITH acquired AS (
            UPDATE run_dispatch SET state='executing'
            WHERE run_id=? AND owner=? AND epoch=? AND state='leased' AND expires_at>clock_timestamp()
            AND deadline>clock_timestamp() AND cancel_at IS NULL AND (checkpoint->>'ledger_revision')::bigint=?
            AND EXISTS (SELECT FROM agent_runs a JOIN context_snapshots s USING(session_id)
                        WHERE a.run_id=run_dispatch.run_id AND s.revision=(checkpoint->>'ledger_revision')::bigint
                        AND (checkpoint->>'boundary'!='before_model'
                             OR a.event_cursor=(checkpoint->>'event_cursor')::bigint))
            RETURNING run_id,queued_at
        ) UPDATE agent_runs a SET status='running',started_at=coalesce(started_at,?)
          FROM acquired d WHERE a.run_id=d.run_id
          RETURNING extract(epoch FROM clock_timestamp()-d.queued_at)*1000""",
                             (lease.run_id, lease.owner, lease.epoch, revision, utcnow_iso()))
        if updated.rowcount != 1:
            raise LeaseLost("Claim expired, cancelled or session revision changed")
        metrics.observe_ms("queue_to_start", float(updated.fetchone()[0]))


def finished(run_id: str) -> bool:
    with transaction(control=True, fenced=False, single_statement=True) as tx:
        return bool(tx.execute("""SELECT 1 FROM agent_runs WHERE run_id=?
            AND status NOT IN ('queued','running')""", (run_id,)).fetchone())


def renew(lease: Lease) -> bool:
    active = renew_many([lease])
    if lease.run_id not in active:
        raise LeaseLost("Run lease lost")
    return active[lease.run_id]


def renew_many(leases: list[Lease]) -> dict[str, bool]:
    # 心跳批量检查取消，剩余时长不足租期的 2/3 时才实际更新，降低写放大。
    with transaction(control=True, fenced=False) as tx:
        return dict(tx.execute("""
            WITH live AS MATERIALIZED (
                SELECT d.run_id,d.epoch,d.expires_at,d.cancel_at
                FROM unnest(?::text[],?::text[],?::bigint[]) p(id,worker,version)
                JOIN run_dispatch d ON d.run_id=p.id AND d.owner=p.worker AND d.epoch=p.version
                WHERE d.expires_at>clock_timestamp()
            ), due AS MATERIALIZED (
                -- 与批量事件写入按相同的顺序加锁。不能依赖 UPDATE 的连接计划决定行锁顺序。
                SELECT d.run_id FROM run_dispatch d
                JOIN live ON d.run_id=live.run_id AND d.epoch=live.epoch
                  AND d.expires_at>clock_timestamp()
                  AND d.expires_at<clock_timestamp()+?*interval '1 second'
                ORDER BY d.run_id FOR UPDATE OF d SKIP LOCKED
            ), renewed AS (
                UPDATE run_dispatch d SET expires_at=clock_timestamp()+?*interval '1 second'
                FROM due WHERE d.run_id=due.run_id
            )
            SELECT run_id,cancel_at IS NOT NULL FROM live
        """, ([x.run_id for x in leases], [x.owner for x in leases], [x.epoch for x in leases],
              settings.runtime_lease_seconds * 2 / 3, settings.runtime_lease_seconds)).fetchall())


def _stop(tx, run_id, *, cancelled, reason):
    error = {"message": reason, "interrupt_point": "cluster_dispatch"}
    store_service._append_in_transaction(tx, {}, run_id=run_id, event_type="aborted" if cancelled else "error",
                                         payload=error)
    store_service._append_in_transaction(tx, {}, run_id=run_id, event_type="completed",
        payload={"subtype": "aborted" if cancelled else "error", "elapsed_ms": 0},
        error=None if cancelled else error, status="cancelled" if cancelled else "failed", finalize_replay=True)


def cancel(run_id):
    with transaction(control=True) as tx:
        row = tx.execute("""UPDATE run_dispatch SET cancel_at=coalesce(cancel_at,clock_timestamp())
            WHERE run_id=? RETURNING state""", (run_id,)).fetchone()
        if row and row[0] in {"admitting", "queued", "leased"}:
            _stop(tx, run_id, cancelled=True, reason="cancelled_before_execution")
        return row is not None


def _release_idle_nodes(tx, limit):
    # 先锁绑定再用新快照检查。领取者持有同一行的共享锁，不能按等待前的快照误删新绑定。
    ids = [row[0] for row in tx.execute("""SELECT n.workspace_id FROM workspace_nodes n
        WHERE NOT EXISTS (SELECT 1 FROM workspace_runtimes r WHERE r.workspace_id=n.workspace_id)
          AND NOT EXISTS (SELECT 1 FROM shell_jobs j WHERE j.workspace=n.workspace_id
                         AND j.state IN ('starting','running'))
          AND NOT EXISTS (SELECT 1 FROM run_dispatch d WHERE d.workspace_id=n.workspace_id
                         AND d.state IN ('leased','executing'))
        LIMIT ? FOR UPDATE OF n SKIP LOCKED""", (limit,))]
    if ids:
        tx.execute("""DELETE FROM workspace_nodes n WHERE n.workspace_id=ANY(?)
            AND NOT EXISTS (SELECT 1 FROM workspace_runtimes r WHERE r.workspace_id=n.workspace_id)
            AND NOT EXISTS (SELECT 1 FROM shell_jobs j WHERE j.workspace=n.workspace_id
                           AND j.state IN ('starting','running'))
            AND NOT EXISTS (SELECT 1 FROM run_dispatch d WHERE d.workspace_id=n.workspace_id
                           AND d.state IN ('leased','executing'))""", (ids,))


def recover(limit=64):
    from app.cluster.recovery import retry_expired

    with transaction(control=True) as tx:
        rows = tx.execute("""SELECT run_id,state,cancel_at,checkpoint,retries,deadline>clock_timestamp() AS valid
            FROM run_dispatch WHERE (state IN ('admitting','queued') AND deadline<=clock_timestamp())
              OR (cancel_at IS NOT NULL AND state!='executing')
              OR expires_at<=clock_timestamp() ORDER BY queued_at LIMIT ? FOR UPDATE SKIP LOCKED""", (limit,)).fetchall()
        for row in rows:
            if not retry_expired(tx, row):
                _stop(tx, row["run_id"], cancelled=bool(row["cancel_at"]),
                      reason="execution_interrupted" if row["state"] == "executing" else "admission_expired")
        _release_idle_nodes(tx, max(limit, 256))
        return len(rows)


def stats():
    with transaction(control=True) as tx:
        result = dict(tx.execute("""SELECT count(*) FILTER (WHERE state='queued') AS queued,
            count(*) FILTER (WHERE state='admitting') AS admitting,
            count(*) FILTER (WHERE state='leased') AS leased,
            count(*) FILTER (WHERE state='executing') AS executing,
            count(*) FILTER (WHERE expires_at<=clock_timestamp()) AS expired,
            EXTRACT(epoch FROM clock_timestamp()-min(queued_at) FILTER (WHERE state='queued'))::float AS oldest_s
            FROM run_dispatch""").fetchone())
        result.update(dict(tx.execute("SELECT max_inflight,per_second,revision FROM runtime_rollout").fetchone()))
        result.update(dict(tx.execute("""SELECT count(*) FILTER (WHERE status='completed') AS completed_5m,
            count(*) FILTER (WHERE status IN ('failed','timed_out')) AS failed_5m
            FROM agent_runs WHERE finished_at >= to_char((now()-interval '5 minutes') AT TIME ZONE 'UTC',
                'YYYY-MM-DD"T"HH24:MI:SS.US')""").fetchone()))
        result["members"] = [dict(row) for row in tx.execute("""
            SELECT member,role,last_seen,metrics FROM runtime_members
            WHERE last_seen>clock_timestamp()-interval '15 seconds' ORDER BY member""")]
        result["unresolved_effects"] = tx.execute(
            "SELECT count(*) FROM run_recovery WHERE resolved_at IS NULL").fetchone()[0]
        return result
