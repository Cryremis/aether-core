"""非终态事件逐行验证租约并批写，终态单独提交回放检查点。"""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime, timedelta

from psycopg2.errors import DeadlockDetected

from app.cluster.database import Lease, LeaseLost, transaction, unit_of_work
from app.core.config import settings
from app.services.runtime_metrics import metrics
from app.services.store import store_service, utcnow_iso


_writers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="event-commit")
_terminals = ThreadPoolExecutor(max_workers=1, thread_name_prefix="terminal-commit")


async def commit_terminal(record):
    # 保留至少一个连接给增量。终态沿用仓库的回放检查点和状态提交事务。
    def write():
        with unit_of_work(events=True):
            return store_service.append_agent_run_event(**record)

    return await asyncio.get_running_loop().run_in_executor(_terminals, copy_context().run, write)


async def complete_snapshot(lease, revision, payload):
    """仅处理已完整持久化的成功轮次。未命中时交给通用收尾逻辑处理。"""
    def write():
        now = utcnow_iso()
        retention = settings.agent_run_event_retention_seconds
        expiry = (datetime.fromisoformat(now) + timedelta(seconds=retention)).isoformat() if retention else None
        # 只要存在未提交尝试，就必须先执行原有恢复与回放检查点流程。
        with transaction(fenced=False, events=True, single_statement=True) as tx:
            row = tx.execute("""WITH owned AS MATERIALIZED (
                    SELECT d.run_id FROM run_dispatch d
                    JOIN agent_runs a ON a.run_id=d.run_id
                    JOIN context_snapshots s ON s.session_id=a.session_id
                    WHERE d.run_id=? AND d.owner=? AND d.epoch=? AND d.state='executing'
                      AND d.expires_at>clock_timestamp() AND d.cancel_at IS NULL AND s.revision=?
                      AND NOT EXISTS (SELECT FROM context_attempts c
                                      WHERE c.session_id=a.session_id AND c.committed=0)
                    FOR UPDATE OF d FOR SHARE OF s
                ), closed AS (
                    UPDATE agent_runs a SET event_cursor=event_cursor+1,status='completed',
                        finished_at=?,replay_expires_at=?
                    FROM owned o WHERE a.run_id=o.run_id AND a.status='running'
                      AND a.replay_expires_at IS NULL AND a.pruned_through_seq=0
                    RETURNING a.run_id,a.event_cursor
                )
                INSERT INTO run_events(run_id,seq,type,payload_json,visibility,created_at)
                SELECT run_id,event_cursor,'completed',?,'visible',? FROM closed RETURNING seq
                """, (lease.run_id, lease.owner, lease.epoch, revision, now, expiry,
                      json.dumps(payload, ensure_ascii=False), now)).fetchone()
            return row[0] if row else None

    return await asyncio.get_running_loop().run_in_executor(_terminals, write)


async def commit_batch(batch):
    # 每个 EventWriter 同时最多提交一批。线程池不继承首个 Run 的 ContextVar。
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(_writers, append_events, batch)
    except DeadlockDetected:
        # 40P01 明确表示服务端已回滚，允许重新核验租约后重试一次。断连或提交未知时禁止重试。
        metrics.count("event_deadlock_retries")
        return await loop.run_in_executor(_writers, append_events, batch)


def append_events(batch: list[tuple[dict, Lease]]) -> list[int | LeaseLost]:
    if len({lease.run_id for _, lease in batch}) != len(batch):
        raise ValueError("At most one event per run in a transaction")
    for record, lease in batch:
        if lease.run_id != record["run_id"]:
            raise LeaseLost("Event does not belong to the current lease")
    # flush 协程继承的是首个生产者的上下文，不能用它替代下面每个生产者各自的所有权验证。
    with transaction(fenced=False, events=True, single_statement=True) as tx:
        rows = tx.execute("""
            WITH inputs AS MATERIALIZED (
                SELECT * FROM unnest(?::text[], ?::text[], ?::bigint[], ?::text[], ?::text[], ?::text[],
                                     ?::text[],?::text[])
                    AS i(id,worker,version,kind,body,visibility,result,error)
            ), locked AS MATERIALIZED (
                SELECT i.* FROM inputs i JOIN run_dispatch d
                  ON d.run_id=i.id AND d.owner=i.worker AND d.epoch=i.version
                WHERE d.state='executing' AND d.expires_at>clock_timestamp()
                ORDER BY d.run_id FOR SHARE OF d
            ), advanced AS (
                UPDATE agent_runs a SET event_cursor=event_cursor+1,
                    result_json=coalesce(l.result,a.result_json),error_json=coalesce(l.error,a.error_json)
                FROM locked l WHERE a.run_id=l.id AND a.status='running'
                RETURNING a.run_id,a.event_cursor,l.kind,l.body,l.visibility
            )
            INSERT INTO run_events(run_id,seq,type,payload_json,visibility,created_at)
            SELECT run_id,event_cursor,kind,body,visibility,? FROM advanced
            RETURNING run_id,seq
        """, ([lease.run_id for _, lease in batch], [lease.owner for _, lease in batch],
              [lease.epoch for _, lease in batch], [r["event_type"] for r, _ in batch],
              [json.dumps(r["payload"], ensure_ascii=False) for r, _ in batch],
              [r.get("visibility", "visible") for r, _ in batch],
              [json.dumps(r["result"], ensure_ascii=False) if r.get("result") is not None else None for r, _ in batch],
              [json.dumps(r["error"], ensure_ascii=False) if r.get("error") is not None else None for r, _ in batch],
              utcnow_iso()))
        published = dict(rows.fetchall())
    return [published.get(lease.run_id) or LeaseLost("Run lease lost before event commit") for _, lease in batch]
