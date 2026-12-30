from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.config import settings
from app.schemas.schedule import ScheduleCreateRequest
from app.services.scheduling.errors import SchedulePermissionError
from app.services.scheduling.models import ScheduleIdentity
from app.services.scheduling.scheduler import ScheduleScheduler
from app.services.scheduling.service import schedule_service
from app.services.store import store_service
from app.services.token_service import token_service


def initialize_store(tmp_path: Path) -> None:
    settings.storage_root = tmp_path / "storage"
    store_service._db_path = settings.metadata_db_path  # noqa: SLF001
    store_service._db_path.parent.mkdir(parents=True, exist_ok=True)
    store_service.initialize()


def create_request(**overrides):
    payload = {
        "title": "每日进展",
        "prompt": "总结当前进展",
        "target": {"mode": "new_session_per_run"},
        "schedule": {"type": "interval", "every_seconds": 60},
        "timezone": "UTC",
    }
    payload.update(overrides)
    return ScheduleCreateRequest.model_validate(payload)


def test_agent_created_schedule_starts_active_before_unified_approval(tmp_path) -> None:
    initialize_store(tmp_path)

    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="agent",
        created_session_id="sess_agent",
    )

    assert task.status.value == "active"
    assert task.next_run_at is not None


def test_pending_approval_cannot_be_paused_or_run_manually(tmp_path) -> None:
    initialize_store(tmp_path)
    identity = ScheduleIdentity(owner_user_id=1)
    task = schedule_service.create(
        create_request(),
        identity=identity,
        created_via="agent",
    )
    row = store_service.get_schedule_task(task.task_id)
    assert row is not None
    store_service.update_schedule_task(
        task.task_id,
        {"status": "pending_approval", "approved_at": None},
        expected_revision=int(row["revision"]),
    )

    with pytest.raises(Exception, match="只有运行中的任务可以暂停"):
        schedule_service.pause(task.task_id, identity=identity)
    with pytest.raises(Exception, match="不能手动运行"):
        schedule_service.create_manual_run(task.task_id, identity=identity)


def test_ui_created_schedule_starts_active(tmp_path) -> None:
    initialize_store(tmp_path)

    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )

    assert task.status.value == "active"


def test_new_session_always_uses_isolated_workspace(tmp_path) -> None:
    initialize_store(tmp_path)

    task = schedule_service.create(
        create_request(
            target={
                "mode": "new_session_per_run",
                "workspace_policy": "shared_with_parent",
            }
        ),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )

    row = store_service.get_schedule_task(task.task_id)
    assert row is not None
    assert row["workspace_policy"] == "isolated"


def test_other_identity_cannot_access_schedule(tmp_path) -> None:
    initialize_store(tmp_path)
    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )

    with pytest.raises(SchedulePermissionError):
        schedule_service.get(task.task_id, identity=ScheduleIdentity(owner_user_id=2))


def test_scheduler_materializes_each_occurrence_once(tmp_path) -> None:
    initialize_store(tmp_path)
    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )
    due_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    store_service.update_schedule_task(
        task.task_id,
        {"next_run_at": due_at.isoformat()},
        expected_revision=int(store_service.get_schedule_task(task.task_id)["revision"]),
    )
    scheduler = ScheduleScheduler()

    assert asyncio.run(scheduler.tick_once()) == 1
    assert asyncio.run(scheduler.tick_once()) == 0

    updated = store_service.get_schedule_task(task.task_id)
    assert updated is not None
    assert updated["run_count"] == 1
    assert datetime.fromisoformat(updated["next_run_at"]) > due_at
    runs = store_service.list_schedule_task_runs(task.task_id)
    assert len(runs) == 1
    assert runs[0]["status"] == "queued"


def test_run_claim_and_terminal_state_are_persisted(tmp_path) -> None:
    initialize_store(tmp_path)
    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )
    due_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    store_service.update_schedule_task(
        task.task_id,
        {"next_run_at": due_at.isoformat()},
        expected_revision=int(store_service.get_schedule_task(task.task_id)["revision"]),
    )
    scheduler = ScheduleScheduler()
    asyncio.run(scheduler.tick_once())
    assert asyncio.run(scheduler.health())["queued"] == 1
    queued = store_service.list_schedule_task_runs(task.task_id)[0]

    claimed = store_service.claim_next_schedule_run(
        lease_owner="test-worker",
        lease_expires_at=(datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(),
    )
    assert claimed is not None
    assert claimed["run_id"] == queued["run_id"]
    assert claimed["status"] == "running"
    assert asyncio.run(scheduler.health())["queued"] == 0
    assert store_service.claim_next_schedule_run(
        lease_owner="test-worker-2",
        lease_expires_at=(datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(),
    ) is None
    run_id = str(queued["run_id"])
    renewed_until = (datetime.now(timezone.utc) + timedelta(seconds=240)).isoformat()
    assert not store_service.renew_schedule_run_lease(run_id, "test-worker-2", renewed_until)
    assert store_service.finish_schedule_run(run_id, status="failed", lease_owner="test-worker-2") is None
    assert store_service.renew_schedule_run_lease(run_id, "test-worker", renewed_until)
    assert store_service.get_schedule_run(run_id)["lease_expires_at"] == renewed_until

    with store_service._connect() as conn:
        conn.execute("UPDATE scheduled_tasks SET last_failure_reason='timed_out' WHERE task_id=?", (task.task_id,))
    finished = store_service.finish_schedule_run(
        str(queued["run_id"]),
        lease_owner="test-worker",
        status="succeeded",
        session_id="sess_run",
        conversation_id="conv_run",
        agent_run_id="agent_run",
        result_summary="完成",
    )
    assert finished is not None
    assert finished["status"] == "succeeded"
    assert finished["duration_ms"] is not None
    updated = store_service.get_schedule_task(task.task_id)
    assert updated["last_successful_run_at"] is not None
    assert updated["last_failure_reason"] is None
    assert updated["consecutive_failure_count"] == 0


def test_expired_running_schedule_cancels_linked_agent(tmp_path) -> None:
    initialize_store(tmp_path)
    identity = ScheduleIdentity(owner_user_id=1)
    task = schedule_service.create(create_request(), identity=identity, created_via="ui")
    due = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    store_service.update_schedule_task(task.task_id, {"next_run_at": due}, expected_revision=task.revision)
    scheduler = ScheduleScheduler()
    asyncio.run(scheduler.tick_once())
    run = store_service.claim_next_schedule_run(lease_owner="worker", lease_expires_at=due)
    run_id = run["run_id"]
    agent = store_service.create_agent_run(run_id="agent-expired", session_id="sess-expired")
    with store_service._connect() as conn:
        conn.execute("UPDATE scheduled_task_runs SET agent_run_id=?, session_id=? WHERE run_id=?",
                     (agent["run_id"], agent["session_id"], run_id))
    asyncio.run(scheduler._recover_expired_runs())
    assert store_service.get_schedule_run(run_id)["status"] == "failed"
    assert store_service.get_agent_run(agent["run_id"])["status"] == "cancelled"
    assert store_service.finish_schedule_run(run_id, lease_owner="worker", status="succeeded") is None


def test_pause_resume_and_archive_lifecycle(tmp_path) -> None:
    initialize_store(tmp_path)
    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )

    paused = schedule_service.pause(
        task.task_id, identity=ScheduleIdentity(owner_user_id=1)
    )
    assert paused.status.value == "paused"
    resumed = schedule_service.resume(
        task.task_id, identity=ScheduleIdentity(owner_user_id=1)
    )
    assert resumed.status.value == "active"
    archived = schedule_service.archive(
        task.task_id, identity=ScheduleIdentity(owner_user_id=1)
    )
    assert archived.status.value == "archived"


def test_archived_schedule_can_be_restored(tmp_path) -> None:
    initialize_store(tmp_path)
    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )
    archived = schedule_service.archive(
        task.task_id, identity=ScheduleIdentity(owner_user_id=1)
    )

    assert archived.status.value == "archived"

    restored = schedule_service.restore(
        task.task_id, identity=ScheduleIdentity(owner_user_id=1)
    )

    assert restored.status.value == "active"
    assert restored.next_run_at is not None


def test_rejected_agent_schedule_restores_to_pending_approval(tmp_path) -> None:
    initialize_store(tmp_path)
    identity = ScheduleIdentity(owner_user_id=1)
    task = schedule_service.create(
        create_request(),
        identity=identity,
        created_via="agent",
    )
    row = store_service.get_schedule_task(task.task_id)
    assert row is not None
    store_service.update_schedule_task(
        task.task_id,
        {"status": "pending_approval", "approved_at": None},
        expected_revision=int(row["revision"]),
    )
    schedule_service.reject(task.task_id, identity=identity)

    restored = schedule_service.restore(task.task_id, identity=identity)

    assert restored.status.value == "pending_approval"


def test_embed_schedule_route_accepts_external_org_identity(tmp_path) -> None:
    initialize_store(tmp_path)
    token, _ = token_service.create_embed_token(
        platform_id=1,
        conversation_id="conv_embed",
        external_user_id="user_embed",
        external_org_id="org_embed",
    )

    response = TestClient(app).get(
        "/api/v1/agent/schedules",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json()["items"] == []


def test_completed_schedule_at_run_limit_cannot_be_restored(tmp_path) -> None:
    initialize_store(tmp_path)
    task = schedule_service.create(
        create_request(),
        identity=ScheduleIdentity(owner_user_id=1),
        created_via="ui",
    )
    row = store_service.get_schedule_task(task.task_id)
    assert row is not None
    store_service.update_schedule_task(
        task.task_id,
        {"run_count": 3, "max_runs": 3, "status": "completed"},
        expected_revision=int(row["revision"]),
    )

    with pytest.raises(Exception, match="最大运行次数"):
        schedule_service.restore(
            task.task_id, identity=ScheduleIdentity(owner_user_id=1)
        )


def test_schedule_execution_rechecks_fixed_session_ownership(monkeypatch):
    from app.services.scheduling.executor import ScheduleExecutor, ScheduleError

    task = dict(target_mode="existing_session", target_session_id="original",
                platform_id=1, external_user_id="caller")
    for conversation in (None, dict(platform_id=1, external_user_id="caller", deleted_at="deleted"),
                         dict(platform_id=2, external_user_id="caller"),
                         dict(platform_id=1, external_user_id="other")):
        monkeypatch.setattr(store_service, "get_conversation_by_session", lambda sid: conversation)
        with pytest.raises(ScheduleError, match="授权"):
            ScheduleExecutor()._prepare_session(task)


def test_schedule_summary_uses_projected_result_and_explains_blocking_input():
    from app.services.scheduling.executor import ScheduleExecutor

    summary = ScheduleExecutor._result_summary
    assert summary({"status": "completed", "result": {"content": "done"}}) == "done"
    assert "人工输入" in summary({"status": "waiting_input"})
