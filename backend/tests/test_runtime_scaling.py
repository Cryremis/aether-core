from __future__ import annotations

import asyncio
import gc

import pytest

from app.core.config import settings
from app.schemas.agent import AgentEvent
from app.services.agent_run_service import AgentRunService
from app.services.session_cache import SessionCache
from app.services.session_types import AgentSession
from app.services.store import store_service


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(store_service, "_db_path", tmp_path / "scaling.db")
    store_service.initialize()
    yield store_service
    store_service.close_thread_connection()


def test_live_session_keeps_identity_across_lru_and_size_eviction(monkeypatch):
    cache = SessionCache()
    monkeypatch.setattr(settings, "session_cache_entries", 1)
    monkeypatch.setattr(settings, "session_cache_bytes", 100)
    first = AgentSession("one")
    cache["one"] = first
    second = AgentSession("two")
    cache["two"] = second
    assert cache["one"] is first
    assert cache.snapshot()["retained"] == 1
    cache.resize("two", second, 200)
    assert cache.snapshot()["retained"] == 0
    del second
    gc.collect()
    assert "two" not in cache


def test_group_commit_and_bounded_replay(isolated_store, monkeypatch):
    service = AgentRunService()
    ids = [f"r{i}" for i in range(8)]
    for key in ids:
        isolated_store.create_agent_run(run_id=key, session_id=key)
    sizes = []
    original = isolated_store.append_agent_run_events

    def batch(records):
        sizes.append(len(records))
        return original(records)

    monkeypatch.setattr(isolated_store, "append_agent_run_events", batch)

    async def run():
        async def send(key):
            return await service._publish(key, AgentEvent(type="content_delta", session_id=key, payload={"delta": "x"}))

        assert await asyncio.gather(*(send(k) for k in ids)) == [1] * len(ids)
        assert max(sizes) > 1
        original([dict(run_id="r0", event_type="content_delta", payload={"delta": str(i)}) for i in range(512)])
        pages = [events async for events, _ in service.replay_pages("r0", 0)]
        assert list(map(len, pages)) == [256, 256, 1]
        assert [e.seq for p in pages for e in p] == list(range(1, 514))

    asyncio.run(run())


def test_batch_failure_does_not_leave_partial_cursor(isolated_store):
    isolated_store.create_agent_run(run_id="a", session_id="a")
    with pytest.raises(ValueError, match="does not exist"):
        isolated_store.append_agent_run_events([
            dict(run_id=rid, event_type="content_delta", payload={}) for rid in ["a", "missing"]])
    assert isolated_store.get_agent_run("a")["event_cursor"] == 0
    assert isolated_store.list_agent_run_events("a") == []


def test_prune_chases_backlog_independently_of_waiting_sweep(isolated_store, monkeypatch):
    monkeypatch.setattr(settings, "agent_event_prune_interval_seconds", 60)
    monkeypatch.setattr(settings, "agent_waiting_input_sweep_interval_seconds", 600)
    for i in range(70):
        rid = str(i)
        isolated_store.create_agent_run(run_id=rid, session_id=rid)
        isolated_store.append_agent_run_event(run_id=rid, event_type="completed", payload={}, status="completed")
    with isolated_store._connect() as conn:
        conn.execute("UPDATE agent_runs SET replay_expires_at='2000-01-01'")

    async def exercise():
        service = AgentRunService()
        await service.start_background_tasks()
        try:
            async with asyncio.timeout(10):
                while await asyncio.to_thread(isolated_store.oldest_expired_replay):
                    await asyncio.sleep(.02)
        finally:
            await service.stop_background_tasks()

    asyncio.run(exercise())
    assert isolated_store.get_agent_run("69")["pruned_through_seq"] == 1


def test_standalone_rejects_a_second_owner_and_releases_on_close(tmp_path):
    from app.services.runtime_guard import standalone_lock

    path = tmp_path / "state.db"
    with standalone_lock(path):
        with pytest.raises(RuntimeError, match="ownership"):
            standalone_lock(path)
    with standalone_lock(path) as owner:
        assert not owner.closed


def test_cluster_validation_rejects_development_defaults(monkeypatch):
    from app.services.runtime_guard import validate_cluster

    monkeypatch.setattr(settings, "runtime_postgres_dsn", "test")
    monkeypatch.setattr(settings, "auth_secret_key", "aethercore-dev-secret-key")
    with pytest.raises(RuntimeError, match="AUTH_SECRET_KEY"):
        validate_cluster()


def test_slow_stream_disconnect_cannot_skip_a_gap(monkeypatch):
    from app.services.event_queue import EventQueue, disconnect

    monkeypatch.setattr(settings, "agent_subscriber_queue_bytes", 65536)
    queue = EventQueue(maxsize=256)
    for seq in (1, 2):
        queue.put_nowait(AgentEvent(type="content_delta", seq=seq, session_id="s", payload={"delta": "x" * 24000}))
    with pytest.raises(asyncio.QueueFull):
        queue.put_nowait(AgentEvent(type="content_delta", seq=3, session_id="s", payload={"delta": "x" * 24000}))
    disconnect(queue)
    assert queue.get_nowait() is None
    assert queue.empty()


def test_migration_grace_delays_pruner_and_is_cancellable(isolated_store, monkeypatch):
    monkeypatch.setattr(settings, "agent_event_prune_startup_delay_seconds", 3600)
    calls = []
    monkeypatch.setattr(isolated_store, "prune_expired_agent_run_events", lambda: calls.append(1))

    async def exercise():
        service = AgentRunService()
        await service.start_background_tasks()
        await asyncio.sleep(.05)
        assert not service._pruner.done()
        await asyncio.wait_for(service.stop_background_tasks(), 2)

    asyncio.run(exercise())
    assert not calls
