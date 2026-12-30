"""模型调用前的可重试边界。任何已提交的输出或不确定副作用都阻止回放。"""
from __future__ import annotations

import json

from app.cluster.database import LeaseLost, current_lease, transaction
from app.core.config import settings
from app.services.runtime_metrics import metrics


def save_checkpoint(tx, session_id, run_id, attempt_id, checkpoint):
    lease = current_lease.get()
    if not lease or lease.run_id != run_id:
        raise LeaseLost("Model checkpoint needs a matching lease")
    updated = tx.execute("""UPDATE run_dispatch d SET checkpoint=?::jsonb ||
            jsonb_build_object('version',2,'boundary','before_model','attempt_id',?::text,
                               'event_cursor',a.event_cursor,'started_at',a.started_at)
        FROM agent_runs a WHERE a.run_id=d.run_id AND a.session_id=? AND d.run_id=?
        AND d.owner=? AND d.epoch=? AND d.state='executing' AND d.expires_at>clock_timestamp()""",
        (json.dumps(checkpoint), attempt_id, session_id, run_id, lease.owner, lease.epoch))
    if updated.rowcount != 1:
        raise LeaseLost("Run lost before model checkpoint")


def retry_expired(tx, row):
    if row["cancel_at"] or row["retries"] >= settings.runtime_recovery_attempts:
        return False
    rid = row["run_id"]
    if row["state"] == "leased":
        if not row["valid"]:
            return False
    elif row["state"] == "executing":
        point = row["checkpoint"] or {}
        # 损坏或来自其他版本的检查点只能中断本条任务，不能使整批回收失败。
        if (not isinstance(point, dict) or point.get("version") != 2 or point.get("boundary") != "before_model"
                or not isinstance(point.get("attempt_id"), str) or not point["attempt_id"]
                or not isinstance(point.get("started_at"), str)
                or any(type(point.get(key)) is not int or not 0 <= point[key] < 2**63
                       for key in ("ledger_revision", "event_cursor", "turn_index"))):
            return False
        # 调度行已独占，旧生产者无法再提交。只允许首轮首个尚无输出的模型请求。
        valid = tx.execute("""UPDATE context_attempts c SET status='invalid'
            FROM agent_runs a JOIN context_snapshots s ON s.session_id=a.session_id
            WHERE a.run_id=? AND a.status='running' AND a.event_cursor=? AND s.revision=?
              AND c.session_id=a.session_id AND c.attempt_id=? AND c.status='streaming'
              AND c.committed=0 AND c.response='{}' AND c.manifest::jsonb->>'run_id'=a.run_id
              AND (?<=0 OR a.started_at::timestamptz + ?*interval '1 second'>clock_timestamp())
              AND NOT EXISTS (SELECT FROM context_tool_executions e
                              WHERE e.session_id=a.session_id AND e.run_id=a.run_id)
              AND NOT EXISTS (SELECT FROM agent_runs child WHERE child.parent_run_id=a.run_id)
            RETURNING c.attempt_id""", (rid, point["event_cursor"], point["ledger_revision"],
                point["attempt_id"], settings.agent_max_runtime_seconds, settings.agent_max_runtime_seconds))
        if not valid.fetchone():
            return False
        tx.execute("UPDATE agent_runs SET status='queued' WHERE run_id=?", (rid,))
    else:
        return False
    tx.execute("""UPDATE run_dispatch SET state='queued',owner=NULL,expires_at=NULL,claimed_at=NULL,
        ready_at=clock_timestamp(),retries=retries+1,
        deadline=CASE WHEN state='executing' THEN clock_timestamp()+?*interval '1 second' ELSE deadline END
        WHERE run_id=?""", (settings.runtime_queue_deadline_seconds, rid))
    metrics.count("lease_requeued")
    return True


def pending():
    with transaction(control=True) as tx:
        return [dict(row) for row in tx.execute("""SELECT run_id,epoch,reason,recorded_at FROM run_recovery
            WHERE resolved_at IS NULL ORDER BY recorded_at LIMIT 100""")]


def stale_jobs():
    with transaction(control=True) as tx:
        return [dict(row) for row in tx.execute("""SELECT job_id, workspace, node, heartbeat FROM shell_jobs
            WHERE state IN ('starting','running') AND heartbeat < CAST(extract(epoch FROM clock_timestamp()) AS BIGINT) - 90
            ORDER BY heartbeat LIMIT 100""")]


def reconcile_job(job_id, resolution):
    """Acknowledge an externally reconciled executor loss without replaying its command."""
    if not job_id or not resolution or not 1 <= len(resolution.strip()) <= 1024:
        raise ValueError("Provide job id and reconciliation reference (1..1024 characters)")
    with transaction(control=True) as tx:
        result = tx.execute("""UPDATE shell_jobs SET state='unknown', result=?
            WHERE job_id=? AND state IN ('starting','running')
              AND heartbeat < CAST(extract(epoch FROM clock_timestamp()) AS BIGINT) - 90
            RETURNING job_id""", (json.dumps({"reconciliation": resolution.strip()}), job_id))
        if not result.fetchone():
            raise ValueError("No stale shell job to reconcile")


def resolve(run_id, resolution):
    if not run_id or not resolution or not 1 <= len(resolution.strip()) <= 1024:
        raise ValueError("Provide run id and reconciliation reference (1..1024 characters)")
    with transaction(control=True) as tx:
        result = tx.execute("""UPDATE run_recovery SET resolved_at=clock_timestamp(),resolution=?
            WHERE run_id=? AND resolved_at IS NULL RETURNING run_id""", (resolution.strip(), run_id))
        if not result.fetchone():
            raise ValueError("No pending recovery for this run")
