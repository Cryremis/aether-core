from __future__ import annotations

import asyncio
import io
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from app.core.config import settings
from app.sandbox.manager import sandbox_manager
from app.services.extension_store_service import extension_store_service
from app.services.file_service import file_service
from app.services.market_skill_workspace import market_skill_workspace
from app.services.session_service import session_service
from app.services.skill_service import skill_service
from app.services.store import store_service
from app.services.workspace_runtime_service import WorkspaceRuntimeService
from app.services.workspace_sync_service import workspace_sync_service


def make_package() -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report/SKILL.md", "---\nname: report\ndescription: Report skill\n---\nUse ${AETHER_SKILL_DIR}\n")
        archive.writestr("report/reference/keep.txt", "original")
        archive.writestr("report/reference/remove.txt", "remove")
        archive.writestr("report/large.bin", b"x" * 1024 * 1024)
        script = zipfile.ZipInfo("report/run.sh")
        script.create_system = 3
        script.external_attr = 0o100755 << 16
        archive.writestr(script, "#!/bin/sh\ncat reference/keep.txt\n")
    return data.getvalue()


def initialize(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(store_service, "_db_path", tmp_path / "test.db")
    store_service.initialize()
    return store_service.get_platform_by_key("standalone")["platform_id"]


def create_entry(platform_id):
    return extension_store_service.publish(kind="skill", name="report", description="example", version="1.0.0",
        submitter_user_id=None, raw_bytes=make_package(), filename="skill.zip", platform_id=platform_id,
        author_key="embed:1:author")


def test_managed_entries_and_unlist_filters_public_market(tmp_path, monkeypatch):
    platform_id = initialize(tmp_path, monkeypatch)
    item = create_entry(platform_id)
    assert extension_store_service.managed_entries(platform_id, "embed:1:someone") == []
    extension_store_service.manage(item["entry_id"], platform_id, "embed:1:author", item["revision"], status="unlisted")
    assert extension_store_service.list_entries(platform_id) == []
    with pytest.raises(FileNotFoundError):
        extension_store_service.inspect(item["entry_id"], platform_id)
    assert extension_store_service.managed_entries(platform_id, "embed:1:author")[0]["status"] == "unlisted"


def test_author_cannot_restore_a_platform_admin_takedown(tmp_path, monkeypatch):
    platform_id = initialize(tmp_path, monkeypatch)
    item = create_entry(platform_id)
    owner = store_service.get_platform_by_id(platform_id)["owner_user_id"]
    admin = f"user:{owner}"
    extension_store_service.manage(item["entry_id"], platform_id, admin, item["revision"], status="unlisted")
    with pytest.raises(PermissionError):
        extension_store_service.manage(item["entry_id"], platform_id, "embed:1:author", item["revision"] + 1, status="active")
    assert extension_store_service.manage(item["entry_id"], platform_id, admin, item["revision"] + 1, status="active")["status"] == "active"


@pytest.mark.skipif(os.environ.get("AETHERCORE_SKILL_OVERLAY_TESTS") != "1",
                    reason="requires Linux mount rights and Docker visibility of the test directory")
def test_real_docker_market_install_paths_copy_up_revoke_and_restore(tmp_path, monkeypatch):
    platform_id = initialize(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "sandbox_docker_read_only_rootfs", False)
    monkeypatch.setattr(settings, "sandbox_docker_network_mode", "none")
    store_service.update_platform_sandbox_image(platform_id=platform_id, image=settings.sandbox_docker_image)
    item = create_entry(platform_id)
    sessions = [session_service.get_or_create(f"sess_market_{i}") for i in range(4)]
    workspaces = [session.workspace for session in sessions]
    for index, ws in enumerate(workspaces):
        store_service.create_conversation(session_id=ws.owner_session_id, title="market", host_name="standalone", platform_id=platform_id,
                                          external_user_id=str(index if index < 3 else 0))
    runtime = WorkspaceRuntimeService()
    containers = []
    entry_id = item["entry_id"]

    def docker(*args, check=True):
        return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=45)

    def create(ws):
        state = asyncio.run(runtime.ensure_runtime(ws))
        name = state["runtime"]["container_name"]
        containers.append(name)
        return name

    try:
        for index in (0, 1):
            result = extension_store_service.install(entry_id, scope="user", platform_id=platform_id,
                identity={"platform_id": platform_id, "external_user_id": str(index)})
        path = result["paths"][0]
        alias = Path(path).name
        one, two, stranger, same_user = map(create, workspaces)
        assert alias in docker("exec", one, "ls", "/workspace/skills").stdout.splitlines()
        assert alias not in docker("exec", stranger, "ls", "/workspace/skills").stdout.splitlines()
        command = f"cd {path} && pwd && ./run.sh"
        assert docker("exec", one, "sh", "-c", command).stdout.splitlines() == [path, "original"]
        a = sessions[0]
        assert any(entry.path == path for entry in file_service.list(a, path="/workspace/skills"))
        assert path in skill_service.invoke_skill(a, "report")["injected_messages"][0]["content"]
        docker("exec", one, "sh", "-c", f"cd {path} && printf private > reference/tmp && mv reference/tmp reference/keep.txt && rm reference/remove.txt && mkdir added && touch added/new")
        assert sandbox_manager.resolve_logical_path(workspaces[0], f"skills/{alias}/reference/keep.txt").read_text() == "private"
        assert docker("exec", two, "sh", "-c", command).stdout.splitlines() == [path, "original"]
        assert docker("exec", same_user, "sh", "-c", command).stdout.splitlines() == [path, "original"]
        assert docker("exec", stranger, "sh", "-c", f"test ! -e {path}").returncode == 0
        asyncio.run(workspace_sync_service.capture_container_delta(docker_binary="docker", container_name=one, workspace=workspaces[0]))
        assert not (workspaces[0].skills_dir / alias).exists()
        assert not list((market_skill_workspace.root() / "views").rglob("upper/large.bin"))
        assert len(list((market_skill_workspace.root() / "packages").glob("*/backing/0/large.bin"))) == 1
        assert not file_service.list(a, path=f"{path}/added")[0].path.endswith("/merged")
        assert file_service.read(a, file_path=f"{path}/reference/keep.txt").content.endswith("\tprivate")
        preview = skill_service.inspect_skill(a, "report", "user", "reference/keep.txt")
        assert preview["file"]["text"] == "private"
        docker("exec", one, "sh", "-c", f"cd {path} && mv reference moved && mv moved reference && rg private reference/keep.txt")
        asyncio.run(runtime.collect_runtime(workspaces[0].workspace_id, reason="test_restore"))
        rebuilt = create(workspaces[0])
        assert docker("exec", rebuilt, "sh", "-c", command).stdout.splitlines() == [path, "private"]
        docker("exec", rebuilt, "sh", "-c", f"test ! -e {path}/reference/remove.txt && test -f {path}/added/new")
        principal = f"embed:{platform_id}:0"
        market_skill_workspace.save_personal(workspaces[0], principal, entry_id)
        personal = create(workspaces[3])
        assert docker("exec", personal, "sh", "-c", command).stdout.splitlines() == [path, "private"]
        assert docker("exec", two, "sh", "-c", command).stdout.splitlines() == [path, "original"]
        original, personal_row = (market_skill_workspace.installations("user", f"embed:{platform_id}:{user}")[0] for user in (1, 0))
        original_file = market_skill_workspace.root() / "packages" / original["package_id"] / "backing/0/large.bin"
        personal_file = market_skill_workspace.root() / "packages" / personal_row["package_id"] / "backing/0/large.bin"
        assert os.path.samefile(original_file, personal_file)
        docker("exec", two, "sh", "-c", f"rm {path}/reference/remove.txt")
        market_skill_workspace.reset(workspaces[1], entry_id)
        reset = create(workspaces[1])
        assert reset != two
        docker("exec", reset, "sh", "-c", f"test -f {path}/reference/remove.txt")
        preset = extension_store_service.install(entry_id, scope="platform", platform_id=platform_id, platform_key="standalone")
        assert preset["paths"] == result["paths"]
        with_preset = create(workspaces[2])
        assert docker("exec", with_preset, "sh", "-c", command).stdout.splitlines() == [path, "original"]
        assert docker("exec", with_preset, "sh", "-c", f"echo fail > {path}/reference/keep.txt", check=False).returncode != 0
        assert market_skill_workspace.acquire_run(workspaces[2])
        try:
            extension_store_service.manage(entry_id, platform_id, "embed:1:author", item["revision"], status="unlisted")
            assert create(workspaces[2]) == with_preset
        finally:
            market_skill_workspace.release_run(workspaces[2])
        assert market_skill_workspace.views(workspaces[2]) == []
        assert market_skill_workspace.views(workspaces[0])[0].scope == "user"
        restored = extension_store_service.manage(entry_id, platform_id, "embed:1:author", item["revision"] + 1, status="active")
        assert restored["status"] == "active" and market_skill_workspace.views(workspaces[2]) == []
        without_preset = create(workspaces[2])
        docker("exec", without_preset, "sh", "-c", f"test ! -e {path}")
    finally:
        for name in containers:
            docker("rm", "-f", name, check=False)
        for ws in workspaces:
            market_skill_workspace.unmount_workspace(ws.workspace_id)


@pytest.mark.skipif(os.name != "posix", reason="OverlayFS requires POSIX permissions")
def test_overlay_work_only_removes_empty_kernel_placeholder(tmp_path):
    work = tmp_path / "work" / "work"
    work.mkdir(parents=True)
    market_skill_workspace._release_overlay_work(tmp_path)
    assert work.is_dir()
    (work / "keep").touch()
    work.chmod(0)
    try:
        market_skill_workspace._release_overlay_work(tmp_path)
    finally:
        work.chmod(0o700)
    (work / "keep").unlink()
    work.chmod(0)
    market_skill_workspace._release_overlay_work(tmp_path)
    assert not work.exists()
