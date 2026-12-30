"""离线迁移已排空的单机快照。只读源库，拒绝覆盖任何目标数据。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from psycopg2 import sql
from psycopg2.extras import execute_values

from app.cluster.database import schema, transaction
from app.services.runtime_state.models import ElicitationState, WorkboardState


def transfer(source: Path, sessions: Path) -> dict[str, int]:
    if not source.is_file() or not sessions.is_dir():
        raise FileNotFoundError("Provide a frozen SQLite backup and its sessions directory")
    schema(migrate=True)
    counts = {}
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db, transaction() as tx:
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Invalid SQLite snapshot")
        if db.execute("SELECT 1 FROM agent_runs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise ValueError("Drain all queued and running jobs first")
        if db.execute("SELECT 1 FROM workspace_runtimes WHERE status NOT IN ('collected','missing','expired') LIMIT 1").fetchone():
            raise ValueError("Sync and collect all sandboxes before migration")
        tx.lock("aethercore-schema")
        tx.execute("SET LOCAL statement_timeout='10min'")
        tx.execute("SET LOCAL idle_in_transaction_session_timeout='10min'")
        tables = {r[0] for r in tx.execute("""SELECT tablename FROM pg_tables
            WHERE schemaname=current_schema() AND tablename NOT IN
                ('runtime_schema','runtime_fair_clock','runtime_rollout')""")}
        source_tables = [r[0] for r in db.execute("""SELECT name FROM sqlite_master
            WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid""")]
        expected = tables - {"run_dispatch", "runtime_state", "workspace_nodes", "model_reservations",
                             "artifact_objects", "runtime_members", "runtime_tenants", "tenant_usage", "run_recovery",
                             "runtime_rollout_history", "session_tool_catalogs"}
        # 单机按需建表。保留已结束的任务供查询，绝不迁移执行中的任务或租约。
        if "shell_jobs" in source_tables and db.execute(
                "SELECT 1 FROM shell_jobs WHERE state IN ('starting','running') LIMIT 1").fetchone():
            raise ValueError("Drain or reconcile outstanding shell jobs before migration")
        if "tool_resource_leases" in source_tables and db.execute(
                "SELECT 1 FROM tool_resource_leases WHERE expires > unixepoch() LIMIT 1").fetchone():
            raise ValueError("Drain active tool leases before migration")
        optional = {"shell_jobs", "tool_resource_leases"}
        expected -= optional - set(source_tables)
        if set(source_tables) != expected:
            raise ValueError("Source and target tables differ. Upgrade the isolated source copy first.")
        with tx.raw.cursor() as cur:
            for table in sorted(tables):
                cur.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table)))
                if cur.fetchone():
                    raise ValueError("Destination must be empty")
            for table in source_tables:
                if table == "tool_resource_leases":
                    continue
                # 表名来自已校验的空目标库。保留旧模型请求的 rowid，避免破坏分页游标。
                fields = "rowid,*" if table == "context_attempts" else "*"
                rows = db.execute(f'SELECT {fields} FROM "{table}"')
                columns = [sql.Identifier(c[0]) for c in rows.description]
                insert = sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES %s").format(
                    sql.Identifier(table), sql.SQL(",").join(columns))
                total = 0
                while batch := rows.fetchmany(128):
                    execute_values(cur, insert, batch)
                    total += len(batch)
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                if cur.fetchone()[0] != total:
                    raise RuntimeError(f"Row count mismatch in {table}")
                counts[table] = total
            for table, column in tx.execute("""SELECT table_name,column_name FROM information_schema.columns
                    WHERE table_schema=current_schema() AND is_identity='YES'"""):
                cur.execute(sql.SQL("SELECT max({}) FROM {}").format(sql.Identifier(column), sql.Identifier(table)))
                value = cur.fetchone()[0]
                if value is not None:
                    cur.execute("SELECT setval(pg_get_serial_sequence(%s,%s),%s)", (table, column, value))
        for sid, wid in db.execute("SELECT session_id,workspace_id FROM workspace_members"):
            root = (sessions / "workspaces" / wid / "sandbox" / "metadata").resolve()
            if not root.is_relative_to(sessions.resolve()):
                raise ValueError("Invalid workspace path")
            for name, model in (("workboard", WorkboardState), ("elicitation", ElicitationState)):
                path = root / f"{name}.json"
                if not path.is_file():
                    continue
                state = model.model_validate_json(path.read_bytes())
                if state.session_id == sid:
                    tx.execute("INSERT INTO runtime_state VALUES(?,?,?)", (sid, name, state.model_dump_json()))
        if tx.execute("""SELECT 1 FROM agent_runs a WHERE status='waiting_input' AND NOT EXISTS (
                SELECT 1 FROM runtime_state s WHERE s.session_id=a.session_id AND name='elicitation'
                  AND payload::jsonb->>'pending' IS NOT NULL) LIMIT 1""").fetchone():
            raise RuntimeError("Unresolved waiting-input state in backup")
        if tx.execute("""SELECT 1 FROM agent_runs a LEFT JOIN
                (SELECT run_id,count(*) AS n,max(seq) AS tail FROM run_events GROUP BY run_id) e USING(run_id)
                WHERE event_cursor<>coalesce(tail,pruned_through_seq)
                   OR event_cursor-pruned_through_seq<>coalesce(n,0) LIMIT 1""").fetchone():
            raise RuntimeError("Event cursor mismatch")
    return counts
