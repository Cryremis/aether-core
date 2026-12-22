"""进程持有独立连接上的角色锁，以同一连接向就绪探针报告进度。"""
from __future__ import annotations

import json
import logging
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
    key = "scheduler" if role == "scheduler" else "worker:" + settings.runtime_node_id
    conn = psycopg2.connect(settings.runtime_postgres_dsn, connect_timeout=5,
                            options="-c statement_timeout=5000 -c lock_timeout=3000")
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key,))
            if not cur.fetchone()[0]:
                raise RuntimeError("Role already active on this node")
            last = None

            def heartbeat():
                nonlocal last
                now = monotonic()
                if last is not None and now - last < 3:
                    cur.execute("SELECT 1")
                    return
                snapshot = metrics.snapshot()
                if role == "worker":
                    capacity = settings.max_concurrent_agent_runs
                    snapshot["main_slots"] = capacity - max(1, capacity // 8) if capacity > 1 else 1
                    snapshot["model_slots"] = settings.max_concurrent_llm_requests_per_provider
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


def ready():
    with transaction(control=True, fenced=False) as tx:
        return tx.execute("""SELECT count(DISTINCT role)=2 AND NOT pg_is_in_recovery()
            FROM runtime_members WHERE last_seen>clock_timestamp()-interval '15 seconds'""").fetchone()[0]
