"""Opt-in integration tests. Every run uses an empty, disposable PostgreSQL container."""
from __future__ import annotations

import asyncio
import os

import pytest

from app.core.config import settings
from app.services.store import store_service

pytestmark = pytest.mark.skipif(os.getenv("AETHERCORE_CLUSTER_TESTS") != "1",
                                reason="requires local Docker + cluster dependencies")


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    from app.cluster.database import close_pools, schema, transaction

    from eval.cluster_burst import temporary_postgres

    with temporary_postgres() as dsn, pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "storage_root", tmp_path_factory.mktemp("cluster"))
        patch.setattr(settings, "runtime_role", "api")
        patch.setattr(settings, "runtime_postgres_dsn", dsn)
        patch.setattr(settings, "runtime_s3_bucket", "")
        try:
            schema(migrate=True)
            schema(migrate=True)
            with transaction() as tx:
                assert tx.execute("SELECT max_inflight FROM runtime_rollout").fetchone()[0] == 0
                keys = ["user:None", "user:1", *(f"platform:{n}" for n in range(1, 100))]
                tx.execute("""UPDATE runtime_rollout SET allowed=?,max_inflight=1000,
                    per_second=1000,tokens=1000""", (keys,))
            store_service.initialize()
            yield
        finally:
            close_pools()


def test_rollout_enforces_global_limits_and_atomic_close(database):
    from concurrent.futures import ThreadPoolExecutor

    from app.cluster import dispatch, rollout
    from app.cluster.database import transaction
    from app.services.agent_run_service import AgentRunCapacity
    from app.services.session_service import SessionService

    sessions = [SessionService().get_or_create(f"gate-{i}") for i in range(12)]
    for session in sessions:
        session.platform_id = 99
    previous = rollout.status()

    def submit(index):
        try:
            return dispatch.reserve(f"gate-{index}", sessions[index], {})
        except AgentRunCapacity:
            return None

    try:
        rev = rollout.configure(limit=3, rate=100, tenants=["platform:99"],
                                revision=previous["revision"], reason="test")
        with pytest.raises(ValueError, match="Stale"):
            rollout.configure(limit=8, rate=100, tenants=["platform:99"], revision=rev-1, reason="test")
        sessions[0].platform_id = 98
        assert submit(0) is None
        with ThreadPoolExecutor(6) as pool:
            accepted = list(filter(None, pool.map(submit, range(1, 12))))
        assert len(accepted) == rollout.status()["inflight"] == 3
        rollout.configure(limit=0, rate=0, tenants=[], revision=None, reason="stop")
        assert rollout.status()["inflight"] == 3
        for rid in accepted:
            dispatch.cancel(rid)
        assert submit(0) is None
        rollout.configure(limit=10, rate=1, tenants=["platform:98", "platform:99"],
                          revision=rev+1, reason="test")
        assert submit(0) == "gate-0"
        with pytest.raises(AgentRunCapacity):
            dispatch.reserve("rate-limited", sessions[1], {})
        assert not store_service.get_agent_run("rate-limited")
        dispatch.cancel("gate-0")
    finally:
        with transaction() as tx:
            tx.execute("""UPDATE runtime_rollout SET allowed=?,max_inflight=1000,
                per_second=1000,tokens=1000""", (previous["allowed"],))


def test_pg_snapshots_and_receipts(database):
    from app.services.context.history_store import history_store
    from app.services.session_service import SessionService

    store_service._seed_default_users()
    store_service._seed_standalone_platform()
    service = SessionService()
    session = service.get_or_create("cluster-snapshot")
    session.messages.append({"role": "user", "content": "你好", "message_id": "msg"})
    service.persist(session)
    assert history_store.snapshot(session.session_id)["messages"][-1]["content"] == "你好"
    assert history_store.claim_tool(session.session_id, "r", "c", "d") == ("claimed", None)
    history_store.finish_tool(session.session_id, "r", "c", {"ok": True})
    assert history_store.tool_receipt(session.session_id, "r", "c") == {"ok": True}


def test_claim_fencing_and_restart(database):
    from concurrent.futures import ThreadPoolExecutor

    from app.cluster import dispatch
    from app.cluster.database import current_lease, LeaseLost, transaction
    from app.services.session_service import SessionService

    session = SessionService().get_or_create("claim-session")
    rid = dispatch.reserve("claim-run", session, {"message": "test"})
    dispatch.ready(rid, session.ledger_revision)
    with ThreadPoolExecutor(8) as pool:
        taken = [item for item in pool.map(lambda i: dispatch.claim(str(i), "node"), range(8)) if item]
    assert len(taken) == 1
    old, _ = taken[0]
    store_service.initialize()
    assert store_service.get_agent_run(rid)["status"] == "queued"
    with transaction() as tx:
        tx.execute("UPDATE run_dispatch SET expires_at=clock_timestamp() WHERE run_id=?", (rid,))
    assert dispatch.recover() == 1
    lease, _ = dispatch.claim("new", "node")
    assert lease.epoch > old.epoch
    dispatch.begin(lease, session.ledger_revision)
    assert not dispatch.renew(lease)
    token = current_lease.set(old)
    try:
        with pytest.raises(LeaseLost):
            store_service.append_agent_run_event(run_id=rid, event_type="completed", payload={}, status="completed")
    finally:
        current_lease.reset(token)
    assert dispatch.cancel(rid)
    assert dispatch.renew(lease)
    with transaction() as tx:
        tx.execute("UPDATE run_dispatch SET expires_at=clock_timestamp() WHERE run_id=?", (rid,))
    assert dispatch.recover() == 1
    assert store_service.get_agent_run(rid)["status"] == "cancelled"
    assert dispatch.stats()["executing"] == 0


def test_cluster_engine_stream(database, monkeypatch):
    from app.cluster.dispatch import claim
    from app.cluster.streams import streams
    from app.cluster.worker import Worker
    from app.services.agent_run_service import AgentRunService
    from app.services.llm_client import llm_client
    from app.services.session_service import session_service
    from eval.runner import mock_transport

    monkeypatch.setattr(settings, "llm_base_url", "http://model.eval.invalid/v1")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_model", "fixture-model")
    monkeypatch.setattr(settings, "llm_model_discovery_enabled", False)
    monkeypatch.setattr(settings, "agent_model_retry_attempts", 0)

    async def exercise():
        api = AgentRunService()
        observer = AgentRunService()
        worker = Worker(AgentRunService())
        session = session_service.get_or_create("engine-session")
        rid = await api.start_chat_run(session, "hi", emit_started=True)
        session_service.evict_cached_session(session.session_id)
        queue, live = await observer.subscribe_from(rid, 0)
        assert live
        async with llm_client.lifespan(transport=mock_transport(.005)):
            await worker.execute(claim(worker.owner, "node"))
        events = []
        async with asyncio.timeout(10):
            while (event := await queue.get()) is not None:
                events.append(event)
        await streams.close()
        assert [e.seq for e in events] == list(range(1, len(events)+1))
        assert events[0].type == "run_started"
        assert events[-1].type == "completed"
        assert (await api.wait_for_run(rid))["status"] == "completed"
        assert any(e.type == "content_delta" for e in events)
        assert claim(worker.owner, "node") is None

    asyncio.run(exercise())


def test_node_routing_quota_and_queue_limits(database, monkeypatch):
    from app.cluster import dispatch, quota
    from app.services.agent_run_service import AgentRunCapacity
    from app.services.session_service import SessionService
    from app.services.workspace_runtime_service import workspace_runtime_service

    monkeypatch.setattr(settings, "runtime_tenant_queue_capacity", 1)
    monkeypatch.setattr(settings, "runtime_provider_slots", 1)
    monkeypatch.setattr(settings, "runtime_provider_tpm", 100)
    assert quota.reserve("r1", "provider", 80)
    assert not quota.reserve("r2", "provider", 1)
    quota.release("r1", {"total_tokens": 30})
    assert not quota.reserve("r3", "provider", 71)
    assert quota.reserve("r4", "provider", 70)
    service = SessionService()
    first = service.get_or_create("queue-first")
    second = service.get_or_create("queue-second")
    rid = dispatch.reserve("queue-test", first, {"message": "one"})
    with pytest.raises(AgentRunCapacity):
        dispatch.reserve("queue-test-2", second, {"message": "two"})
    dispatch.ready(rid, first.ledger_revision)
    assert dispatch.claim("worker", "node-1")
    monkeypatch.setattr(settings, "runtime_role", "worker")
    monkeypatch.setattr(settings, "runtime_node_id", "node-2")
    assert not workspace_runtime_service._owns_workspace(first.workspace_id)
    monkeypatch.setattr(settings, "runtime_node_id", "node-1")
    assert workspace_runtime_service._owns_workspace(first.workspace_id)
    assert dispatch.cancel(rid)
    assert store_service.get_agent_run(rid)["status"] == "cancelled"


def test_admission_bypasses_saturated_replay_slots(database):
    from app.cluster import dispatch
    from app.services import durable_io
    from app.services.agent_run_service import AgentRunService
    from app.services.session_service import SessionService

    session = SessionService().get_or_create()

    async def submit():
        loop = asyncio.get_running_loop()
        blocked = asyncio.Semaphore(0)
        durable_io._slots[loop] = blocked
        try:
            async with asyncio.timeout(5):
                return await AgentRunService().start_chat_run(session, "hello")
        finally:
            durable_io._slots.pop(loop, None)

    rid = asyncio.run(submit())
    assert dispatch.cancel(rid)


def test_snapshot_batch_isolates_business_rejections(database, monkeypatch):
    from app.cluster import dispatch, quota
    from app.services.agent_run_service import AgentRunBusy, AgentRunCapacity
    from app.services.session_service import SessionService

    service = SessionService()
    sessions = [service.get_or_create() for _ in range(4)]
    for i, session in enumerate(sessions):
        session.platform_id = 80 if i < 2 else 81
        service.persist(session)
    quota.set_policy("platform:80", weight=1, max_queued=1, max_active=0, daily_tokens=0)
    monkeypatch.setattr(settings, "runtime_admission_batch", 16)

    async def submit():
        return await asyncio.gather(*(dispatch.admit(f"mix-{i}", session, {"message": "确认"},
            revision=session.ledger_revision + int(i == 2)) for i, session in enumerate(sessions)),
            return_exceptions=True)

    first, full, stale, other = asyncio.run(submit())
    assert first == "mix-0" and other == "mix-3"
    assert type(full) is AgentRunCapacity and type(stale) is AgentRunBusy
    assert not store_service.get_agent_run("mix-1") and not store_service.get_agent_run("mix-2")
    assert dispatch.cancel(first) and dispatch.cancel(other)
    monkeypatch.setattr(settings, "runtime_queue_capacity", 1)

    async def near_capacity():
        return await asyncio.gather(*(dispatch.admit(f"limited-{i}", session, {"message": "limit"},
            revision=session.ledger_revision) for i, session in enumerate(sessions[2:])), return_exceptions=True)

    accepted, rejected = asyncio.run(near_capacity())
    assert accepted == "limited-0" and type(rejected) is AgentRunCapacity
    assert dispatch.cancel(accepted)


def test_concurrent_admission_and_claim_limits(database, monkeypatch):
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor

    from app.cluster import dispatch, quota
    from app.services.agent_run_service import AgentRunCapacity
    from app.services.session_service import SessionService

    monkeypatch.setattr(settings, "runtime_queue_capacity", 10)
    service = SessionService()
    sessions = [service.get_or_create() for _ in range(24)]
    for i, session in enumerate(sessions):
        session.platform_id = 40 + i % 2
    for tenant in (40, 41):
        quota.set_policy(f"platform:{tenant}", weight=1, max_queued=6, max_active=2, daily_tokens=0)

    def submit(index):
        session = sessions[index]
        try:
            return dispatch.reserve(f"race-{index}", session, {}, revision=session.ledger_revision)
        except AgentRunCapacity:
            return None

    with ThreadPoolExecutor(8) as pool:
        accepted = [rid for rid in pool.map(submit, range(len(sessions))) if rid]
        assert len(accepted) == 10
        assert all(quota.tenant_report(f"platform:{t}")["backlog"] <= 6 for t in (40, 41))
        batches = pool.map(lambda i: dispatch.claim_many(f"racer-{i}", "node", limit=3), range(8))
        tenants = Counter(lease.tenant for batch in batches for lease, _ in batch)
        assert tenants == {"platform:40": 2, "platform:41": 2}
    for rid in accepted:
        assert dispatch.cancel(rid)


def test_weighted_claim_across_batches(database):
    from collections import Counter

    from app.cluster import dispatch, quota
    from app.services.session_service import SessionService

    service = SessionService()
    ids = []
    for platform_id, weight in ((50, 1), (51, 3)):
        quota.set_policy(f"platform:{platform_id}", weight=weight, max_active=0, max_queued=20, daily_tokens=0)
        for index in range(10):
            session = service.get_or_create()
            session.platform_id = platform_id
            ids.append(dispatch.reserve(f"weighted-{platform_id}-{index}", session, {},
                                        revision=session.ledger_revision))
    taken = [dispatch.claim("test", "node")[0].tenant for _ in range(12)]
    assert Counter(taken) == {"platform:50": 3, "platform:51": 9}
    for rid in ids:
        dispatch.cancel(rid)


def test_weighted_batch_limits_and_shared_tenant_budget(database):
    from app.cluster import dispatch, quota
    from app.cluster.database import current_lease, transaction
    from app.core.model_errors import TenantBudgetExceeded, public_run_error_code, retryable_stream_error
    from app.services.agent_run_service import AgentRunCapacity
    from app.services.session_service import SessionService

    service = SessionService()
    with pytest.raises(ValueError):
        quota.set_policy("platform:0", weight=1, max_queued=0, max_active=0, daily_tokens=0)
    sessions = {}
    for tenant, weight in ((21, 1), (22, 2)):
        quota.set_policy(f"platform:{tenant}", weight=weight, max_queued=4, max_active=weight, daily_tokens=100)
        for index in range(4):
            session = service.get_or_create()
            session.platform_id = tenant
            rid = f"weighted-{tenant}-{index}"
            dispatch.reserve(rid, session, {"message": "hi"})
            dispatch.ready(rid, session.ledger_revision)
            sessions[rid] = session
        with pytest.raises(AgentRunCapacity):
            extra = service.get_or_create()
            extra.platform_id = tenant
            dispatch.reserve(f"overflow-{tenant}", extra, {})
    claims = dispatch.claim_many("batch", "tenant-node", limit=8)
    assert [lease.run_id for lease, _ in claims] == ["weighted-21-0", "weighted-22-0", "weighted-22-1"]
    assert not dispatch.claim("batch", "tenant-node")
    assert quota.tenant_report("platform:22")["active"] == 2
    lease, _ = claims[0]
    dispatch.begin(lease, sessions[lease.run_id].ledger_revision)
    token = current_lease.set(lease)
    try:
        assert quota.reserve("tenant-one", "model-one", 80)
        with pytest.raises(TenantBudgetExceeded) as rejected:
            quota.reserve("tenant-over", "model-two", 21)
        assert not retryable_stream_error(rejected.value)
        assert public_run_error_code(rejected.value) == "MODEL_RATE_LIMITED"
        quota.release("tenant-one", {"total_tokens": 20})
        quota.release("tenant-one", {"total_tokens": 1})
        assert quota.reserve("tenant-two", "model-two", 80)
        quota.release("tenant-two", None)
        assert quota.tenant_report("platform:21")["tokens_today"] == 100
        assert quota.tenant_report("platform:22")["tokens_today"] == 0
        with transaction() as tx:
            assert tx.execute("SELECT sum(tokens) FROM tenant_usage WHERE tenant='platform:21'").fetchone()[0] == 100
        store_service.append_agent_run_event(run_id=lease.run_id, event_type="completed", payload={}, status="completed")
    finally:
        current_lease.reset(token)
    for rid in sessions:
        dispatch.cancel(rid)


@pytest.mark.parametrize("mode", ["unknown", "output", "exhausted", "stale", "malformed"])
def test_recovery_fails_closed(database, monkeypatch, mode):
    from app.cluster import dispatch, recovery
    from app.cluster.database import current_lease, transaction
    from app.services.agent_run_service import AgentRunBusy
    from app.services.context.history_store import history_store
    from app.services.session_service import SessionService

    session = SessionService().get_or_create()
    rid = dispatch.reserve("lost-" + mode, session, {})
    dispatch.ready(rid, session.ledger_revision)
    lease, _ = dispatch.claim("original", "node")
    dispatch.begin(lease, session.ledger_revision)
    token = current_lease.set(lease)
    try:
        history_store.start_attempt(session.session_id, "attempt", {"run_id": rid},
                                    checkpoint={"turn_index": 1, "ledger_revision": session.ledger_revision})
        if mode == "unknown":
            history_store.claim_tool(session.session_id, rid, "call", "digest")
        elif mode == "output":
            store_service.append_agent_run_event(run_id=rid, event_type="content_delta", payload={"delta": "x"})
        elif mode == "exhausted":
            monkeypatch.setattr(settings, "runtime_recovery_attempts", 0)
        elif mode == "malformed":
            with transaction() as tx:
                tx.execute("UPDATE run_dispatch SET checkpoint=checkpoint-'event_cursor' WHERE run_id=?", (rid,))
        else:
            with transaction() as tx:
                tx.execute("UPDATE context_snapshots SET revision=revision+1 WHERE session_id=?", (session.session_id,))
    finally:
        current_lease.reset(token)
    with transaction() as tx:
        tx.execute("UPDATE run_dispatch SET expires_at=clock_timestamp() WHERE run_id=?", (rid,))
    assert dispatch.recover() == 1
    assert dispatch.recover() == 0
    assert store_service.get_agent_run(rid)["status"] == "failed"
    if mode == "unknown":
        assert any(r["run_id"] == rid for r in recovery.pending())
        monkeypatch.setattr(settings, "agent_run_event_retention_seconds", 60)
        with transaction() as tx:
            tx.execute("UPDATE agent_runs SET replay_expires_at='2000-01-01' WHERE run_id=?", (rid,))
        assert store_service.oldest_expired_replay() is None
        assert store_service.prune_expired_agent_run_events() == 0
        with pytest.raises(AgentRunBusy):
            dispatch.reserve("held", session, {})
        assert not store_service.get_agent_run("held")
        recovery.resolve(rid, "checked ticket 100")
        assert store_service.oldest_expired_replay() == "2000-01-01"
        assert store_service.prune_expired_agent_run_events() == 2
        with pytest.raises(ValueError):
            recovery.resolve(rid, "overwritten")
        assert dispatch.cancel(dispatch.reserve("unblocked", session, {}))


def test_s3_restore_integrity(database, monkeypatch, tmp_path):
    from app.cluster import objects
    from app.cluster.database import transaction
    moto = pytest.importorskip("moto")

    monkeypatch.setattr(settings, "runtime_s3_bucket", "test-aether-bucket")
    monkeypatch.setattr(settings, "runtime_s3_endpoint", "")
    objects._client.cache_clear()
    with moto.mock_aws():
        client = objects._client("")
        client.create_bucket(Bucket=settings.runtime_s3_bucket)
        source = tmp_path / "sample"
        source.write_bytes(b"test result")
        objects.archive("a", tmp_path, source)
        with pytest.raises(FileNotFoundError):
            objects.restore("b", "sample", tmp_path / "copy")
        objects.restore("a", "sample", tmp_path / "copy")
        assert (tmp_path / "copy").read_bytes() == b"test result"
        with pytest.raises(FileExistsError):
            objects.restore("a", "sample", tmp_path / "copy")
        with transaction() as tx:
            key = tx.execute("SELECT object_key FROM artifact_objects WHERE workspace_id='a'").fetchone()[0]
        client.put_object(Bucket=settings.runtime_s3_bucket, Key=key, Body=b"bad")
        with pytest.raises(RuntimeError, match="checksum"):
            objects.restore("a", "sample", tmp_path / "bad")
        assert not (tmp_path / "bad").exists()
    objects._client.cache_clear()


def test_waiting_resume_and_duplicate_key(database):
    from app.cluster import dispatch
    from app.cluster.database import current_lease
    from app.services.agent_run_service import AgentRunBusy
    from app.services.session_service import SessionService

    session = SessionService().get_or_create("resume-test")
    session.conversation_id = "conversation-resume"
    rid = dispatch.reserve("resume-one", session, {"message": "hi"}, key="key")
    assert dispatch.reserve("resume-two", session, {"message": "hi"}, key="key") == rid
    wrong_session = SessionService().get_or_create("different-session")
    wrong_session.conversation_id = session.conversation_id
    with pytest.raises(AgentRunBusy):
        dispatch.reserve("cross-session", wrong_session, {"message": "hi"}, key="key")
    assert not dispatch.claim_many("empty", "node", limit=0)
    with pytest.raises(AgentRunBusy):
        dispatch.reserve("resume-two", session, {"message": "other"}, key="key")
    dispatch.ready(rid, session.ledger_revision)
    lease, _ = dispatch.claim("w", "node")
    dispatch.begin(lease, session.ledger_revision)
    token = current_lease.set(lease)
    try:
        store_service.append_agent_run_event(run_id=rid, event_type="completed",
            payload={"subtype": "awaiting_user_input"}, status="waiting_input")
    finally:
        current_lease.reset(token)
    assert dispatch.reserve(rid, session, {"message": "answer"}, resume_timeout=60) == rid
    assert dispatch.reserve(rid, session, {"message": "answer"}, resume_timeout=60) is None
    dispatch.ready(rid, session.ledger_revision)
    dispatch.cancel(rid)
    assert [r["seq"] for r in store_service.list_agent_run_events(rid)] == [1, 2, 3]


def test_offline_migration_refuses_active_or_populated_targets(tmp_path, monkeypatch):
    from app.cluster.database import close_pools, transaction
    from app.cluster.import_sqlite import transfer
    from app.services.session_service import SessionService
    from eval.cluster_burst import temporary_postgres

    source = tmp_path / "offline.db"
    monkeypatch.setattr(settings, "runtime_role", "standalone")
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(store_service, "_db_path", source)
    store_service.initialize()
    session = SessionService().get_or_create("imported")
    store_service.create_agent_run(run_id="offline", session_id=session.session_id)
    store_service.close_thread_connection()
    with temporary_postgres() as dsn:
        monkeypatch.setattr(settings, "runtime_postgres_dsn", dsn)
        monkeypatch.setattr(settings, "runtime_role", "api")
        try:
            with pytest.raises(ValueError, match="Drain"):
                transfer(source, settings.sessions_root)
            monkeypatch.setattr(settings, "runtime_role", "standalone")
            store_service.append_agent_run_event(run_id="offline", event_type="completed",
                payload={"subtype": "success"}, status="completed")
            store_service.close_thread_connection()
            monkeypatch.setattr(settings, "runtime_role", "api")
            counts = transfer(source, settings.sessions_root)
            assert counts["agent_runs"] == 1
            with transaction() as tx:
                assert tx.execute("SELECT event_cursor FROM agent_runs WHERE run_id='offline'").fetchone()[0] == 1
            with pytest.raises(ValueError, match="empty"):
                transfer(source, settings.sessions_root)
        finally:
            close_pools()


def test_worker_cancels_across_api_instances(database, monkeypatch):
    from app.cluster import dispatch
    from app.cluster.worker import Worker
    from app.runtime.engine import agent_engine
    from app.runtime.event_protocol import make_event
    from app.services.agent_run_service import AgentRunService
    from app.services.session_service import session_service

    async def exercise():
        started = asyncio.Event()

        async def engine(session, *args, **kwargs):
            yield make_event(session, "content_delta", part_id="text", delta="before cancellation")
            started.set()
            await asyncio.sleep(30)

        monkeypatch.setattr(agent_engine, "stream_chat", engine)
        api = AgentRunService()
        observer = AgentRunService()
        session = session_service.get_or_create("cluster-stop")
        rid = await api.start_chat_run(session, "hi")
        session_service.evict_cached_session(session.session_id)
        worker = Worker(AgentRunService())
        task = asyncio.create_task(worker.execute(dispatch.claim(worker.owner, "node")))
        await asyncio.wait_for(started.wait(), 5)
        restored = observer.get_active_run_view(session)
        assert restored["run_id"] == rid and restored["last_seq"] == 1
        status = await observer.abort_session(session, expected_run_id=rid)
        await asyncio.gather(task, return_exceptions=True)
        assert status["status"] == "stopped"
        assert store_service.get_agent_run(rid)["status"] == "cancelled"
        assert sum(e["type"] == "completed" for e in store_service.list_agent_run_events(rid)) == 1

    asyncio.run(exercise())


def test_cluster_host_http_lifecycle_and_idempotency(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes.host import router

    app = FastAPI()
    app.include_router(router)
    if not store_service.get_user_by_username(settings.auth_system_admin_username):
        store_service._seed_default_users()
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    platform = store_service.create_platform(platform_key="cluster-host", display_name="Cluster host",
        host_type="embedded", description="test", owner_user_id=admin.user_id)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    with TestClient(app, headers=headers) as client:
        base = "/api/v1/host"
        response = client.post(base + "/conversations", json={"external_user_id": "u", "title": "test"})
        assert response.status_code == 200, response.text
        cid = response.json()["data"]["conversation_id"]
        path = base + f"/conversations/{cid}/messages"
        payload = {"message": "hello", "idempotency_key": "msg-key"}
        created = client.post(path, json=payload)
        assert created.status_code == 200, created.text
        run_id = created.json()["data"]["run_id"]
        assert client.post(path, json=payload).json()["data"]["run_id"] == run_id
        assert client.post(path, json={**payload, "message": "changed"}).status_code == 409
        assert client.post(path, json={**payload, "allow_network": True}).status_code == 409
        assert client.post(path, json={"message": "busy"}).status_code == 409
        assert client.post(base + f"/runs/{run_id}/cancel").status_code == 200
        replay = client.get(base + f"/runs/{run_id}/events/stream")
        assert replay.status_code == 200 and "event: completed" in replay.text


def test_pg_disconnect_is_discarded_before_reuse(database):
    from app.cluster.database import transaction

    with transaction() as tx:
        pid = tx.execute("SELECT pg_backend_pid()").fetchone()[0]
    with transaction(control=True) as tx:
        assert tx.execute("SELECT pg_terminate_backend(?)", (pid,)).fetchone()[0]
    with transaction() as tx:
        assert tx.execute("SELECT pg_backend_pid()").fetchone()[0] != pid


def test_readiness_needs_scheduler_and_live_worker(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routes.health import router
    from app.cluster.database import transaction
    from app.cluster.membership import role_lock
    from app.services.lifecycle_service import lifecycle_service

    app = FastAPI()
    app.include_router(router)
    path = "/api/v1/health/ready"
    monkeypatch.setattr(lifecycle_service, "ready", True)
    with TestClient(app) as client:
        assert client.get(path).status_code == 503
        monkeypatch.setattr(settings, "runtime_role", "scheduler")
        with role_lock() as heartbeat:
            heartbeat()
            assert client.get(path).status_code == 503
            monkeypatch.setattr(settings, "runtime_role", "worker")
            monkeypatch.setattr(settings, "runtime_node_id", "probe")
            with role_lock() as update:
                update()
                with pytest.raises(RuntimeError, match="already active"), role_lock():
                    pytest.fail("duplicate worker acquired the same role")
                assert client.get(path).status_code == 200
                with transaction() as tx:
                    tx.execute("UPDATE runtime_members SET last_seen=now()-interval '1 minute' WHERE role='worker'")
                assert client.get(path).status_code == 503
        assert client.get(path).status_code == 503


def test_idle_workspace_can_move_only_without_a_runtime(database):
    from app.cluster import dispatch
    from app.services.session_service import SessionService

    session = SessionService().get_or_create("portable-workspace")
    rid = dispatch.reserve("portable-run", session, {"message": "test"})
    dispatch.ready(rid, session.ledger_revision)
    lease, _ = dispatch.claim("w1", "node1")
    dispatch.begin(lease, session.ledger_revision)
    dispatch.recover()
    from app.cluster.database import transaction
    with transaction() as tx:
        assert tx.execute("SELECT node_id FROM workspace_nodes WHERE workspace_id=?",
                          (session.workspace_id,)).fetchone()[0] == "node1"
    store_service.append_agent_run_event(run_id=rid, event_type="completed", payload={}, status="completed")
    dispatch.recover()
    rid = dispatch.reserve("portable-next", session, {"message": "next"})
    dispatch.ready(rid, session.ledger_revision)
    assert dispatch.claim("w2", "node2")[0].run_id == rid
    dispatch.cancel(rid)


def test_snapshot_terminal_fences_and_falls_back(database, monkeypatch):
    from dataclasses import replace

    from app.cluster import dispatch, events
    from app.cluster.database import current_lease
    from app.services.context.history_store import history_store
    from app.services.session_service import SessionService

    monkeypatch.setattr(settings, "agent_run_event_retention_seconds", 90)
    service = SessionService()
    session = service.get_or_create()
    rid = dispatch.reserve("terminal-fast", session, {}, revision=session.ledger_revision)
    lease, _ = dispatch.claim("fast", "node")
    dispatch.begin(lease, session.ledger_revision)
    payload = {"subtype": "success"}

    async def exercise():
        revision = session.ledger_revision
        assert await events.complete_snapshot(lease, revision + 1, payload) is None
        assert await events.complete_snapshot(replace(lease, epoch=lease.epoch - 1), revision, payload) is None
        assert await events.complete_snapshot(lease, revision, payload) == 1
        assert await events.complete_snapshot(lease, revision, payload) is None

    asyncio.run(exercise())
    run = store_service.get_agent_run(rid)
    assert run["status"] == "completed" and run["event_cursor"] == 1 and run["replay_expires_at"]
    assert not dispatch.cancel(rid)
    assert store_service.list_agent_run_events(rid)[0]["payload"] == payload
    next_id = dispatch.reserve("terminal-fallback", session, {}, revision=session.ledger_revision)
    lease, _ = dispatch.claim("fallback", "node")
    dispatch.begin(lease, session.ledger_revision)
    token = current_lease.set(lease)
    try:
        history_store.start_attempt(session.session_id, "pending", {"run_id": next_id})
        assert asyncio.run(events.complete_snapshot(lease, session.ledger_revision, payload)) is None
        assert store_service.get_agent_run(next_id)["status"] == "running"
        store_service.append_agent_run_event(run_id=next_id, event_type="completed", payload=payload,
                                             status="completed", finalize_replay=True)
    finally:
        current_lease.reset(token)


def test_event_retry_only_after_confirmed_rollback(monkeypatch):
    import psycopg2

    from app.cluster import events

    calls = []

    def write(batch):
        calls.append(batch)
        if len(calls) == 1:
            raise psycopg2.errors.DeadlockDetected()
        if len(calls) == 2:
            return [1]
        raise psycopg2.OperationalError("connection lost")

    monkeypatch.setattr(events, "append_events", write)
    assert asyncio.run(events.commit_batch(["confirmed"])) == [1]
    with pytest.raises(psycopg2.OperationalError):
        asyncio.run(events.commit_batch(["ambiguous"]))
    assert calls == [["confirmed"], ["confirmed"], ["ambiguous"]]


def test_renewal_and_event_batches_can_overlap(database):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.cluster import dispatch, events
    from app.cluster.database import transaction
    from app.services.session_service import SessionService

    leases = []
    service = SessionService()
    for i in range(8):
        session = service.get_or_create()
        rid = dispatch.reserve(f"overlap-{i}", session, {}, revision=session.ledger_revision)
        lease, _ = dispatch.claim("overlap", "overlap")
        assert lease.run_id == rid
        dispatch.begin(lease, session.ledger_revision)
        leases.append(lease)
    batch = [(dict(run_id=lease.run_id, event_type="content_delta", payload={"delta": "x"}), lease)
             for lease in leases]
    barrier = Barrier(2, timeout=10)

    def renew():
        barrier.wait()
        return dispatch.renew_many(leases[::-1])

    def write():
        barrier.wait()
        return events.append_events(batch)

    with ThreadPoolExecutor(2) as pool:
        for seq in range(1, 16):
            with transaction() as tx:
                tx.execute("""UPDATE run_dispatch SET expires_at=clock_timestamp()+interval '10 seconds'
                    WHERE owner='overlap'""")
            heartbeat, commit = pool.submit(renew), pool.submit(write)
            assert commit.result() == [seq] * len(batch)
            assert heartbeat.result() == {lease.run_id: False for lease in leases}
    dispatch.renew_many(leases)
    for lease in leases:
        store_service.append_agent_run_event(run_id=lease.run_id, event_type="completed", payload={}, status="completed")
        assert store_service.get_agent_run(lease.run_id)["event_cursor"] == 16


def test_batch_deltas_fence_each_producer(database):
    from dataclasses import replace

    from app.cluster import dispatch
    from app.cluster.database import current_lease, LeaseLost
    from app.services.event_writer import EventWriter
    from app.services.session_service import SessionService

    leases = []
    for i in range(3):
        session = SessionService().get_or_create(f"batch-{i}")
        rid = dispatch.reserve(f"batch-run-{i}", session, {"message": "test"})
        dispatch.ready(rid, session.ledger_revision)
        lease, _ = dispatch.claim(f"owner-{i}", "node")
        dispatch.begin(lease, session.ledger_revision)
        leases.append(lease)
    writer = EventWriter()

    async def produce(lease):
        token = current_lease.set(lease)
        try:
            return await writer.append(run_id=lease.run_id, event_type="content_delta", payload={"delta": "x"})
        finally:
            current_lease.reset(token)

    async def exercise():
        invalid = replace(leases[0], epoch=leases[0].epoch - 1)
        seq = await asyncio.gather(produce(invalid), produce(leases[1]), produce(leases[2]), return_exceptions=True)
        assert isinstance(seq[0], LeaseLost)
        assert seq[1:] == [1, 1]
        assert await produce(leases[0]) == 1

    asyncio.run(exercise())
    for lease in leases:
        assert len(store_service.list_agent_run_events(lease.run_id)) == 1
        store_service.append_agent_run_event(run_id=lease.run_id, event_type="completed", payload={}, status="completed")


def test_process_restart_cancel_and_crash_recovery(database, tmp_path, monkeypatch):
    """API A 提交，实际 Worker 执行，另起 API B 冷启动并取消，再强制终止第二次执行。"""
    import secrets
    import subprocess
    import sys
    import time
    from pathlib import Path

    from app.cluster import dispatch
    from app.cluster.database import transaction
    from app.cluster.membership import ready
    from app.services.agent_run_service import AgentRunService
    from app.services.session_service import SessionService

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, RUNTIME_POSTGRES_DSN=settings.runtime_postgres_dsn,
               STORAGE_ROOT=str(settings.resolved_storage_root), RUNTIME_NODE_ID="restart-node",
               BUILT_IN_SKILLS_DIR=str(tmp_path / "skills"), RUNTIME_S3_BUCKET="",
               APP_DEBUG="false", AUTH_SECRET_KEY=secrets.token_hex(32),
               CAPABILITY_SECRET_ENCRYPTION_KEY=secrets.token_urlsafe(32),
               AETHERCORE_CONTROL_FILE="", AETHERCORE_DISABLE_MODELS_FETCH="true",
               LLM_MODEL_DISCOVERY_ENABLED="false", LLM_MODEL="fixture-model", LLM_API_KEY="",
               LLM_BASE_URL="http://model.eval.invalid/v1", AGENT_MODEL_RETRY_ATTEMPTS="0",
               SANDBOX_EXECUTOR="docker", SANDBOX_FAIL_CLOSED="true", SANDBOX_LOCAL_ENABLED="false")
    monkeypatch.setattr(settings, "capability_secret_encryption_key", env["CAPABILITY_SECRET_ENCRYPTION_KEY"])
    options = dict(cwd=root, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    worker_script = """
from app.services.llm_client import llm_client
from eval.runner import mock_transport
from app.cluster.__main__ import main
lifespan = llm_client.lifespan
llm_client.lifespan = lambda: lifespan(transport=mock_transport(60))
main()
"""
    api_script = """
import asyncio, os
from fastapi.testclient import TestClient
from app.main import app
from app.services.agent_run_service import agent_run_service
from app.services.lifecycle_service import lifecycle_service
from app.services.session_service import session_service
from app.services.store import store_service
rid = os.environ["TEST_RUN"]
with TestClient(app) as client:
    assert client.get("/api/v1/health/ready").status_code == 200
    metrics_path = "/api/v1/internal/lifecycle/metrics"
    assert client.get(metrics_path).status_code == 403
    counters = client.get(metrics_path, headers={"X-Aethercore-Control": lifecycle_service.token}).json()
    assert {m["role"] for m in counters["runs"]["cluster"]["members"]} == {"scheduler", "worker"}
    run = store_service.get_agent_run(rid)
    assert run["status"] == "running"
    session = session_service.get_or_create(run["session_id"])
    result = asyncio.run(agent_run_service.abort_session(session, expected_run_id=rid))
    assert result["status"] == "stopped"
"""
    nodes = []

    def wait_until(predicate):
        deadline = time.monotonic() + 30
        while not predicate():
            assert all(p.poll() is None for p in nodes)
            assert time.monotonic() < deadline, "Cluster process did not advance"
            time.sleep(.1)

    def start(name):
        session = SessionService().get_or_create(name)
        rid = asyncio.run(AgentRunService().start_chat_run(session, "test", emit_started=True))
        wait_until(lambda: store_service.get_agent_run(rid)["event_cursor"] > 0)
        return rid

    try:
        for role, command in (("scheduler", ["-m", "app.cluster"]), ("worker", ["-c", worker_script])):
            nodes.append(subprocess.Popen([sys.executable, *command, role], **options,
                                          env=dict(env, RUNTIME_ROLE=role)))
        wait_until(ready)
        rid = start("restart-one")
        subprocess.run([sys.executable, "-c", api_script], **options,
                       env=dict(env, RUNTIME_ROLE="api", TEST_RUN=rid), check=True, timeout=30)
        assert store_service.get_agent_run(rid)["status"] == "cancelled"
        assert sum(e["type"] == "completed" for e in store_service.list_agent_run_events(rid)) == 1

        interrupted = start("restart-two")

        def checkpoint_ready():
            with transaction() as tx:
                return tx.execute("""SELECT 1 FROM run_dispatch WHERE run_id=?
                    AND checkpoint->>'boundary'='before_model'""", (interrupted,)).fetchone()

        wait_until(checkpoint_ready)
        worker = nodes.pop()
        worker.terminate()
        worker.wait(timeout=10)
        with transaction() as tx:
            tx.execute("UPDATE run_dispatch SET expires_at=clock_timestamp() WHERE run_id=?", (interrupted,))
        wait_until(lambda: store_service.get_agent_run(interrupted)["status"] == "queued")
        from app.cluster.worker import Worker
        from app.services.context.history_store import history_store
        from app.services.llm_client import llm_client
        from eval.runner import mock_transport

        monkeypatch.setattr(settings, "llm_model", "fixture-model")
        monkeypatch.setattr(settings, "llm_base_url", env["LLM_BASE_URL"])
        monkeypatch.setattr(settings, "llm_api_key", "")

        async def resume():
            replacement = Worker(AgentRunService())
            async with llm_client.lifespan(transport=mock_transport(.005)):
                await replacement.execute(dispatch.claim(replacement.owner, "restart-node"))

        asyncio.run(resume())
        assert store_service.get_agent_run(interrupted)["status"] == "completed"
        messages = history_store.snapshot("restart-two")["messages"]
        assert [m["content"] for m in messages if m["role"] == "user"] == ["test"]
        assert sum(e["type"] == "run_started" for e in store_service.list_agent_run_events(interrupted)) == 1
        assert dispatch.stats()["executing"] == 0
        assert sum(e["type"] == "completed" for e in store_service.list_agent_run_events(interrupted)) == 1
    finally:
        for node in nodes:
            if node.poll() is None:
                node.terminate()
            node.wait(timeout=10)


def test_child_registration_and_terminal_without_watcher(database):
    from app.cluster import dispatch
    from app.cluster.database import current_lease
    from app.services.agent_run_service import AgentRunService
    from app.services.session_service import SessionService

    api = AgentRunService()
    service = SessionService()
    parent = service.get_or_create("family-parent")
    child = service.get_or_create("family-child", workspace_id=parent.workspace_id,
                                  role="subagent", parent_session_id=parent.session_id)
    parent_id = dispatch.reserve("family-root", parent, {"message": "test"})
    dispatch.ready(parent_id, parent.ledger_revision)
    owner, _ = dispatch.claim("owner", "family-node")
    dispatch.begin(owner, parent.ledger_revision)

    def register(run_id):
        store_service.create_subagent(subagent_id="family", latest_run_id=run_id,
            workspace_id=parent.workspace_id, parent_run_id=parent_id, parent_session_id=parent.session_id,
            child_session_id=child.session_id, name="test", task="test")

    token = current_lease.set(owner)
    try:
        rid = asyncio.run(api.start_chat_run(child, "hello", parent_run_id=parent_id,
                                             agent_kind="subagent", register_child=register))
        assert store_service.get_subagent("family")["latest_run_id"] == rid
    finally:
        current_lease.reset(token)

    assert dispatch.claim("wrong", "not-family") is None
    lease, _ = dispatch.claim("child", "family-node", child_only=True)
    dispatch.begin(lease, child.ledger_revision)
    token = current_lease.set(lease)
    try:
        store_service.append_agent_run_event(run_id=rid, event_type="result", payload={}, result="ok")
        store_service.append_agent_run_event(run_id=rid, event_type="completed", payload={}, status="completed")
    finally:
        current_lease.reset(token)
    row = store_service.get_subagent("family")
    assert row["status"] == "completed" and row["result_text"] == "ok"
    store_service.append_agent_run_event(run_id=parent_id, event_type="completed", payload={}, status="completed")


@pytest.mark.skipif(os.getenv("AETHERCORE_DOCKER_TESTS") != "1", reason="requires sandbox image")
def test_postgres_worker_real_sandbox_ownership_and_sync(database, monkeypatch):
    from app.cluster import dispatch
    from app.cluster.database import current_lease
    from app.services.session_service import SessionService
    from app.services.workspace_runtime_service import RuntimeBusyError, WorkspaceRuntimeService

    monkeypatch.setattr(settings, "sandbox_docker_image", "aethercore-sandbox:latest")
    monkeypatch.setattr(settings, "sandbox_allow_network", False)
    monkeypatch.setattr(settings, "sandbox_proxy_inherit_host_proxy", False)
    monkeypatch.setattr(settings, "runtime_role", "worker")
    monkeypatch.setattr(settings, "runtime_node_id", "sandbox-test")
    service = WorkspaceRuntimeService()
    session = SessionService().get_or_create()
    rid = dispatch.reserve("sandbox-claim", session, {"message": "test"})
    dispatch.ready(rid, session.ledger_revision)
    lease, _ = dispatch.claim("worker", settings.runtime_node_id)
    dispatch.begin(lease, session.ledger_revision)

    async def exercise():
        token = current_lease.set(lease)
        try:
            result = await service.run_shell(session.workspace, command="printf verified > /workspace/work/report",
                                             shell="bash", allow_network_recovery=False, session=session, run_id=rid)
            assert result.exit_code == 0
            assert (session.workspace.work_dir / "report").read_text() == "verified"
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(settings, "runtime_node_id", "other")
                with pytest.raises(RuntimeBusyError):
                    await service.collect_runtime(session.workspace_id, reason="wrong_node")
        finally:
            current_lease.reset(token)
            await service.collect_runtime(session.workspace_id, reason="end_test")

    asyncio.run(exercise())
    store_service.append_agent_run_event(run_id=rid, event_type="completed", payload={}, status="completed")


def test_job_cursors_and_resource_locks_survive_reconnect(database):
    from app.cluster.database import close_pools, transaction
    from app.services.resource_guard import _change
    from app.services.shell_jobs import reserve, publish, poll

    with transaction() as tx:
        tx.execute("INSERT INTO workspace_nodes(workspace_id,node_id) VALUES(?,?)",
                   ("cursor-recovery", settings.runtime_node_id))
    assert reserve("cursor-handle", "first", "cursor-recovery")
    assert publish("cursor-handle", "running", 3, "abc")
    assert _change("claim", ("cursor", "item", 1), "exclusive")
    close_pools()
    assert not _change("claim", ("cursor", "item", 0), "reader")
    assert _change("release", ("cursor", "item", 1), "exclusive")
    assert poll("cursor-handle", "other", True) is None
    assert poll("cursor-handle", "first", False)[3] == "abc"
    assert poll("cursor-handle", "first", True)[5] == 1
    publish("cursor-handle", "cancelled", 3, "abc")
    assert not publish("cursor-handle", "running", 3, "abc")
