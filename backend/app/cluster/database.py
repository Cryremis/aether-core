"""PostgreSQL 事务与连接池。外部 I/O 不占用事务，迁移独立于服务启动。"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from time import perf_counter

import psycopg2
from psycopg2.extras import DictCursor
from sqlalchemy import create_engine

from app.core.config import settings
from app.services.runtime_metrics import metrics


@dataclass(frozen=True)
class Lease:
    run_id: str
    owner: str
    epoch: int
    tenant: str = ""


class LeaseLost(RuntimeError):
    pass


current_lease: ContextVar[Lease | None] = ContextVar("current_lease", default=None)
_unit = threading.local()
_lock = threading.Lock()
_pools = {}


def _pool(control=False, *, events=False, admission=False):
    if not settings.runtime_postgres_dsn or not settings.clustered:
        raise RuntimeError("Cluster role and RUNTIME_POSTGRES_DSN are required")
    dsn = settings.runtime_postgres_dsn
    key = (os.getpid(), dsn, control, events, admission)
    with _lock:
        if key not in _pools:
            def connect():
                return psycopg2.connect(dsn, connect_timeout=5, application_name="aether-" + settings.runtime_role,
                    options="-c statement_timeout=15000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=20000")
            capacity = settings.runtime_db_pool_size
            if control:
                capacity = 3
            elif events:
                capacity = 2
            elif admission:
                capacity = settings.runtime_admission_slots
            _pools[key] = create_engine(
                "postgresql+psycopg2://", creator=connect,
                pool_size=capacity,
                max_overflow=0, pool_timeout=5, pool_recycle=120, pool_pre_ping=True, pool_use_lifo=True,
            )
        return _pools[key]


def close_pools():
    with _lock:
        for pool in _pools.values():
            pool.dispose()
        _pools.clear()


@lru_cache(maxsize=512)
def _statement(sql: str) -> str:
    """应用仓库使用 qmark 参数。只转换 SQL 模板，绝不拼接用户值。"""
    sql = sql.strip()
    if sql.startswith("INSERT OR IGNORE INTO"):
        sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1) + " ON CONFLICT DO NOTHING"
    sql = sql.replace(" IS ?", " IS NOT DISTINCT FROM ?")
    sql = sql.replace("strftime('%Y-%m-%dT%H:%M:%SZ','now')",
                      """to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"')""")
    sql = sql.replace("last_insert_rowid()", "currval('platform_registration_requests_request_id_seq')")
    return sql.replace("%", "%%").replace("?", "%s")


class Transaction:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, parameters=()):
        cursor = self.raw.cursor(cursor_factory=DictCursor)
        if sql in ("BEGIN", "BEGIN IMMEDIATE"):
            # psycopg 已隐式开启事务。依赖互斥的读改写在调用处显式锁行。
            return cursor
        cursor.execute(_statement(sql), parameters)
        return cursor

    def executemany(self, sql, parameters):
        with self.raw.cursor() as cursor:
            cursor.executemany(_statement(sql), parameters)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def lock(self, key: str):
        self.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (key,))

    def fence(self, lease):
        row = self.execute("""
            SELECT 1 FROM run_dispatch WHERE run_id=? AND owner=? AND epoch=?
            AND state='executing' AND expires_at>clock_timestamp() FOR SHARE
        """, (lease.run_id, lease.owner, lease.epoch)).fetchone()
        if not row:
            raise LeaseLost("Run execution lease expired or was superseded")


@contextmanager
def transaction(*, control=False, fenced=True, single_statement=False, events=False, admission=False):
    if not control and not events and (existing := getattr(_unit, "transaction", None)) is not None:
        yield existing
        return
    start = perf_counter()
    try:
        pooled = _pool(control, events=events, admission=admission).raw_connection()
    finally:
        metric = "db_events_checkout" if events else "db_control_checkout" if control else "db_checkout"
        metrics.elapsed("db_admission_checkout" if admission else metric, start)
    raw = pooled.driver_connection
    # 单条存储函数使用自动提交，避免持有事务锁跨越客户端往返。带父租约时仍使用显式事务。
    automatic = single_statement and (not fenced or not current_lease.get())
    try:
        if automatic:
            raw.autocommit = True
        tx = Transaction(raw)
        if fenced and (lease := current_lease.get()):
            tx.fence(lease)
        yield tx
        if not automatic:
            raw.commit()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        # 不能对已开始的事务自动重试。丢弃失效连接，保留原异常供调用者核对。
        pooled.invalidate()
        raise
    except psycopg2.IntegrityError as exc:
        # 兼容已有路由的冲突分类，禁止对不确定提交作自动重放。
        raise sqlite3.IntegrityError(exc.pgcode) from exc
    finally:
        try:
            if automatic and not raw.closed:
                raw.autocommit = False
        finally:
            pooled.close()


@contextmanager
def unit_of_work(*, events=False):
    """单线程、无 await 的聚合写入，内部仓库复用这一事务及租约检查。"""
    if getattr(_unit, "transaction", None) is not None:
        raise RuntimeError("Nested unit of work")
    with transaction(events=events) as tx:
        _unit.transaction = tx
        try:
            yield tx
        finally:
            del _unit.transaction


def schema(*, migrate=False):
    migrations = []
    for version in (1, 2, 3, 4, 5):
        source = files("app.cluster").joinpath(f"{version:03d}.sql").read_text(encoding="utf-8")
        migrations.append((version, hashlib.sha256(source.encode()).hexdigest(), source))
    with transaction() as tx:
        if migrate:
            tx.lock("aethercore-schema")
            tx.execute("CREATE TABLE IF NOT EXISTS runtime_schema(version integer PRIMARY KEY, digest text NOT NULL)")
        versions = [tuple(row) for row in tx.execute("SELECT version,digest FROM runtime_schema ORDER BY version")]
        expected = [(version, digest) for version, digest, _ in migrations]
        if versions != expected[:len(versions)] or (not migrate and versions != expected):
            raise RuntimeError("Incompatible PostgreSQL schema. Run the matching migration before starting.")
        for version, digest, source in migrations[len(versions):]:
            with tx.raw.cursor() as cur:
                cur.execute(source)
            tx.execute("INSERT INTO runtime_schema VALUES(?,?)", (version, digest))
