"""进程持有独立连接上的角色锁，以同一连接向就绪探针报告进度。"""
from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from time import monotonic

import psycopg2

from app.cluster.database import transaction
from app.core.config import settings
from app.services.runtime_metrics import metrics

logger = logging.getLogger(__name__)


@contextmanager
def role_lock():
    role = settings.runtime_role
    base = settings.runtime_node_id
    original = os.getenv("RUNTIME_NODE_ID")
    conn = psycopg2.connect(settings.runtime_postgres_dsn, connect_timeout=5,
                            options="-c statement_timeout=5000 -c lock_timeout=3000")
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            # 同宿主副本使用稳定槽号，不把容器名写入工作区绑定。首个槽沿用旧节点名。
            for index in range(settings.runtime_local_workers if role == "worker" else 1):
                node = base if index == 0 else f"{base}-{index + 1}"
                key = "scheduler" if role == "scheduler" else "worker:" + node
                cur.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key,))
                if cur.fetchone()[0]:
                    break
            else:
                raise RuntimeError("Role already active on this node")
            if role == "worker" and node != base:
                settings.runtime_node_id = node
                os.environ["RUNTIME_NODE_ID"] = node
            last = None

            def heartbeat():
                nonlocal last
                now = monotonic()
                if last is not None and now - last < 3:
                    cur.execute("SELECT 1")
                    return
                snapshot = metrics.snapshot()
                if role == "worker":
                    snapshot["main_slots"] = settings.main_run_slots
                    snapshot["failure_domain"] = settings.runtime_failure_domain.strip()
                    snapshot["sandbox_slots"] = settings.runtime_sandbox_slots
                    snapshot["model_slots"] = settings.local_model_slots
                cur.execute("""INSERT INTO runtime_members(member,role,last_seen,metrics)
                    VALUES(%s,%s,clock_timestamp(),%s)
                    ON CONFLICT(member) DO UPDATE SET last_seen=excluded.last_seen,metrics=excluded.metrics""",
                            (key, role, json.dumps(snapshot)))
                last = now

            try:
                yield heartbeat
            finally:
                try:
                    cur.execute("DELETE FROM runtime_members WHERE member=%s", (key,))
                except psycopg2.Error:
                    logger.warning("Lost membership connection, heartbeat will expire")
    finally:
        conn.close()
        if role == "worker" and settings.runtime_node_id != base:
            settings.runtime_node_id = base
            if original is None:
                os.environ.pop("RUNTIME_NODE_ID", None)
            else:
                os.environ["RUNTIME_NODE_ID"] = original


def ready():
    with transaction(control=True, fenced=False) as tx:
        return tx.execute("""SELECT count(DISTINCT role)=2 AND NOT pg_is_in_recovery()
            FROM runtime_members WHERE last_seen>clock_timestamp()-interval '15 seconds'""").fetchone()[0]
