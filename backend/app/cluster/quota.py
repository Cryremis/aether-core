"""跨进程模型预算。按上游地址串行预留，模型流本身不持有连接。"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import monotonic

import httpx

from app.cluster.database import LeaseLost, current_lease, transaction
from app.core.config import settings
from app.core.model_errors import TenantBudgetExceeded
from app.services.context.inference_telemetry import normalized_usage
from app.services.durable_io import finish_on_cancel
from app.services.runtime_metrics import metrics

logger = logging.getLogger(__name__)
on_model_admitted = ContextVar("on_model_admitted", default=None)


def set_policy(tenant, *, weight, max_queued, max_active, daily_tokens):
    if not re.fullmatch(r"(platform|user):[1-9][0-9]{0,18}", tenant or ""):
        raise ValueError("Expected platform:<id> or user:<id>")
    if not (1 <= weight <= 100 and 0 <= max_queued < 2**31 and 0 <= max_active < 2**31
            and 0 <= daily_tokens < 2**63):
        raise ValueError("Invalid tenant weight or limits")
    with transaction(control=True) as tx:
        tx.execute("""INSERT INTO runtime_tenants(tenant,weight,max_queued,max_active,daily_tokens)
            VALUES(?,?,?,?,?) ON CONFLICT(tenant) DO UPDATE SET weight=excluded.weight,
            max_queued=excluded.max_queued,max_active=excluded.max_active,daily_tokens=excluded.daily_tokens""",
            (tenant, weight, max_queued, max_active, daily_tokens))


def tenant_report(tenant):
    """运维按账号查询，不把租户标识写入时序指标标签。"""
    with transaction(control=True, single_statement=True) as tx:
        row = tx.execute("""SELECT t.tenant,t.weight,t.max_active,
                coalesce(nullif(t.max_queued,0),?) AS queue_limit,t.daily_tokens,
                coalesce(u.tokens,0) AS tokens_today,
                count(*) FILTER (WHERE d.state IN ('admitting','queued','leased')) AS backlog,
                count(*) FILTER (WHERE d.state IN ('leased','executing')) AS active,
                extract(epoch FROM clock_timestamp()-min(d.ready_at)
                        FILTER (WHERE d.state='queued'))::float AS oldest_ready_s
            FROM runtime_tenants t LEFT JOIN run_dispatch d USING(tenant)
            LEFT JOIN tenant_usage u ON u.tenant=t.tenant AND u.day=(now() AT TIME ZONE 'UTC')::date
            WHERE t.tenant=? GROUP BY t.tenant,u.tokens""",
            (settings.runtime_tenant_queue_capacity, tenant)).fetchone()
        if not row:
            raise ValueError("Unknown tenant")
        return dict(row)


def reserve(key, provider, tokens):
    if tokens < 0:
        raise ValueError("Negative token reservation")
    if settings.runtime_provider_tpm and tokens > settings.runtime_provider_tpm:
        metrics.count("provider_rejected")
        raise httpx.PoolTimeout("单次模型请求的预估 token 已超过配置的每分钟上限")
    lease = current_lease.get()
    ttl = int(max(settings.agent_max_runtime_seconds, settings.llm_timeout_seconds)) + 60
    identity = (lease.run_id, lease.owner, lease.epoch) if lease else (None, None, None)
    # 函数在服务端锁定并验证执行租约，不再跨多次数据库往返持有上游配额锁。
    # 0 关闭独立集群上限，沿用 SQL integer 签名，保留租约、租户预算和结算。
    with transaction(single_statement=True, fenced=False) as tx:
        outcome = tx.execute("SELECT reserve_model(?,?,?,?,?,?,?,?,?,?)",
            (key, provider, tokens, ttl, settings.runtime_provider_slots or 2147483647,
             settings.runtime_provider_rpm, settings.runtime_provider_tpm, *identity)).fetchone()[0]
    if outcome == "lost":
        raise LeaseLost("Model reservation lost its run lease")
    if outcome == "budget":
        metrics.count("tenant_budget_rejected")
        raise TenantBudgetExceeded("租户当日模型 token 预算已用尽")
    if outcome not in {"accepted", "full"}:
        raise RuntimeError("Unknown model reservation outcome")
    return outcome == "accepted"


def release(key, usage):
    actual = None
    if isinstance(usage, dict):
        actual = usage.get("total_tokens")
        if actual is None and ({"input_tokens", "output_tokens"} <= usage.keys()
                               or {"prompt_tokens", "completion_tokens"} <= usage.keys()):
            counts = normalized_usage(usage)
            actual = counts["prompt_tokens"] + counts["completion_tokens"]
    if type(actual) is not int or actual <= 0:
        actual = None
    with transaction(control=True, fenced=False, single_statement=True) as tx:
        tx.execute("""WITH original AS (
                SELECT id,tenant,started_at,tokens FROM model_reservations WHERE id=? AND NOT settled FOR UPDATE
            ), closed AS (
                UPDATE model_reservations r SET expires_at=now(),settled=true,tokens=coalesce(?,r.tokens)
                FROM original o WHERE o.id=r.id RETURNING r.tenant,r.started_at,r.tokens-o.tokens AS delta
            )
            UPDATE tenant_usage u SET tokens=u.tokens+c.delta FROM closed c WHERE c.tenant=u.tenant
                AND c.delta<>0 AND u.day=(c.started_at AT TIME ZONE 'UTC')::date""", (key, actual))


def prune():
    with transaction(control=True) as tx:
        tx.execute("""DELETE FROM model_reservations WHERE id IN (
            SELECT id FROM model_reservations WHERE expires_at<=now()
            AND started_at<now()-interval '1 minute' LIMIT 4096)""")


@asynccontextmanager
async def budget(provider, tokens, timing, deadline):
    key = uuid.uuid4().hex
    acquired = False

    async def acquire():
        nonlocal acquired
        acquired = await asyncio.to_thread(reserve, key, provider, tokens)

    try:
        while monotonic() < deadline:
            await finish_on_cancel(acquire())
            if acquired:
                if (notify := on_model_admitted.get()) is not None:
                    notify()
                yield
                return
            await asyncio.sleep(random.uniform(.10, .30))
        metrics.count("provider_rejected")
        raise httpx.PoolTimeout("集群模型并发或分钟额度已满")
    finally:
        if acquired:
            try:
                await finish_on_cancel(asyncio.to_thread(release, key, getattr(timing, "usage", None)))
            except Exception:
                # 结算失败仍保留原预留，不能让已完成的模型请求因清理失败而重放。
                metrics.count("quota_settle_errors")
                logger.exception("Quota settlement deferred to expiry")
