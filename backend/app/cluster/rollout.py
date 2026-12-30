"""集群发布控制。扩大流量要求核对版本，紧急关闭永远可用。"""
import re

from app.cluster.database import transaction


def status():
    with transaction(control=True) as tx:
        return dict(tx.execute("""SELECT revision,max_inflight,per_second,allowed,
            (SELECT count(*) FROM run_dispatch) AS inflight,
            (SELECT count(*) FROM shell_jobs WHERE state IN ('starting','running')) AS pending_shell_jobs,
            (SELECT count(*) FROM tool_resource_leases
             WHERE expires>extract(epoch FROM clock_timestamp())) AS active_tool_leases
            FROM runtime_rollout""").fetchone())


def configure(*, limit, rate, tenants, revision, reason):
    allowed = sorted(set(tenants))
    if not reason or not reason.strip() or len(reason) > 256:
        raise ValueError("Provide a reason of 1..256 characters")
    if not (0 <= limit <= 1000 and 0 <= rate <= 1000 and len(allowed) <= 1000):
        raise ValueError("Invalid rollout limits")
    if any(not re.fullmatch(r"(platform|user):[1-9][0-9]{0,18}", key) for key in allowed):
        raise ValueError("Expected platform:<id> or user:<id>")
    if limit and (not allowed or not rate or revision is None):
        raise ValueError("Opening requires --allow, --rate and --revision")
    if not limit and (allowed or rate):
        raise ValueError("Closing requires empty allowlist and zero rate")
    with transaction(control=True) as tx:
        tx.lock("run-admission")
        current = tx.execute("SELECT revision FROM runtime_rollout FOR UPDATE").fetchone()[0]
        if revision is not None and current != revision:
            raise ValueError("Stale revision, check rollout status")
        tx.execute("""UPDATE runtime_rollout SET revision=revision+1,max_inflight=?,per_second=?,
            allowed=?,
            tokens=CASE WHEN max_inflight=0 THEN ? ELSE LEAST(tokens,?) END,updated_at=clock_timestamp()""",
            (limit, rate, allowed, rate, rate))
        tx.execute("""INSERT INTO runtime_rollout_history(revision,max_inflight,per_second,allowed,reason)
            SELECT revision,max_inflight,per_second,allowed,? FROM runtime_rollout""", (reason.strip(),))
        return current + 1
