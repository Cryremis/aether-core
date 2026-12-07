from pathlib import Path

import pytest

from app.core.config import settings
from app.services.capability_service import CapabilityValidationError, capability_service
from app.services.extension_store_service import extension_store_service
from app.services.market_skill_workspace import market_skill_workspace
from app.services.session_service import session_service
from app.services.session_types import AgentSession
from app.services.store import store_service
from app.services.secret_store_service import secret_store_service


def initialize(tmp_path: Path) -> None:
    settings.storage_root = tmp_path / "storage"
    store_service._db_path = settings.resolved_storage_root / "test.db"
    store_service._db_path.parent.mkdir(parents=True, exist_ok=True)
    session_service._sessions.clear()
    store_service.initialize()


SKILL = b"---\nname: persistent-skill\ndescription: persisted\n---\n\nDo the work.\n"


def test_user_skill_is_cross_session_and_hard_deleted(tmp_path):
    initialize(tmp_path)
    capability_service.install_skill(raw_bytes=SKILL, filename="persistent.md", user_id=42)
    assert [item["name"] for item in capability_service.list_user_skills(user_id=42)] == ["persistent-skill"]
    assert capability_service.delete_skill("persistent-skill", user_id=42)
    assert capability_service.list_user_skills(user_id=42) == []


def test_mcp_scope_merge_and_browser_disable_override(tmp_path):
    initialize(tmp_path)
    platform = store_service.get_platform_by_key("standalone")
    assert platform
    user = capability_service.upsert_mcp({"name": "docs", "transport": "streamable_http", "url": "https://example.com/mcp"}, user_id=1)
    session = AgentSession(session_id="sess_test", owner_user_id=1, platform_id=platform["platform_id"])
    session.session_mcp = [dict(capability_service._validate_mcp({"name": "local", "transport": "stdio", "command": ["node", "server.js"]}), scope="session")]
    assert {item["name"] for item in capability_service.list_effective_mcp(session)} == {"docs", "local"}
    session.disabled_capability_ids = [user["id"], "mcp:local"]
    assert capability_service.list_effective_mcp(session) == []


def test_mcp_supports_http_and_custom_headers_and_validates_protocol(tmp_path):
    initialize(tmp_path)
    config = capability_service.upsert_mcp({
        "name": "内部文档", "transport": "http", "url": "http://example.com:8000/mcp",
        "headers": {"X-Tenant-ID": "工程", "Authorization": "Bearer local-token"},
    }, user_id=1)
    assert config["transport"] == "streamable_http"
    assert config["header_names"] == ["X-Tenant-ID", "Authorization"]
    assert "headers" not in config
    session = AgentSession(session_id="internal", owner_user_id=1)
    assert capability_service.list_effective_mcp(session, include_secrets=True)[0]["headers"]["X-Tenant-ID"] == "工程"
    with pytest.raises(CapabilityValidationError, match="HTTP"):
        capability_service.upsert_mcp({"name": "bad", "url": "file:///tmp/invalid"}, user_id=1)
    with pytest.raises(CapabilityValidationError, match="控制字符"):
        capability_service.upsert_mcp({"name": "bad", "url": "http://example.com", "headers": {"X-Value": "bad\r\n"}}, user_id=1)
    with pytest.raises(CapabilityValidationError, match="环境变量名称"):
        capability_service.upsert_mcp({"name": "bad", "transport": "stdio", "command": ["node"], "env": {"--privileged": "1"}}, user_id=1)


def test_store_publish_and_install_increments_usage(tmp_path, monkeypatch):
    initialize(tmp_path)
    monkeypatch.setattr(market_skill_workspace, "_require_host", lambda: None)
    monkeypatch.setattr(market_skill_workspace, "probe", lambda _: None)
    entry = extension_store_service.publish(kind="skill", name="store-skill", description="demo", version="1.0.0", submitter_user_id=1, raw_bytes=SKILL, filename="SKILL.md")
    extension_store_service.install(entry["entry_id"], scope="user", identity={"user_id": 7})
    refreshed = next(item for item in extension_store_service.list_entries() if item["entry_id"] == entry["entry_id"])
    assert refreshed["usage_count"] == 1
    assert capability_service.list_user_skills(user_id=7)[0]["name"] == "persistent-skill"
    assert market_skill_workspace.installations("user", "user:7")[0]["version"] == "1.0.0"
    assert not (settings.resolved_storage_root / "users" / "user_7" / "skills").exists()


def test_market_skill_install_leaves_no_copy_or_reference_when_mount_probe_fails(tmp_path, monkeypatch):
    initialize(tmp_path)
    monkeypatch.setattr(market_skill_workspace, "_require_host", lambda: None)

    def fail_probe(_):
        raise RuntimeError("OverlayFS probe failed")

    monkeypatch.setattr(market_skill_workspace, "probe", fail_probe)
    entry = extension_store_service.publish(kind="skill", name="store-skill", description="demo", version="1.0.0", submitter_user_id=1, raw_bytes=SKILL, filename="SKILL.md")
    with pytest.raises(RuntimeError, match="OverlayFS probe failed"):
        extension_store_service.install(entry["entry_id"], scope="user", identity={"user_id": 7})

    assert market_skill_workspace.installations("user", "user:7") == []
    assert not (settings.resolved_storage_root / "users" / "user_7" / "skills").exists()
    assert extension_store_service.list_entries()[0]["usage_count"] == 0


def test_mcp_secrets_are_encrypted_and_never_returned(tmp_path):
    initialize(tmp_path)
    item = capability_service.upsert_mcp(
        {
            "name": "private-docs",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "headers": {"Authorization": "Bearer super-secret-token"},
        },
        user_id=1,
    )

    assert item["has_secrets"] is True
    assert "headers" not in item
    config_text = (settings.resolved_storage_root / "users" / "user_1" / "mcp.json").read_text(encoding="utf-8")
    assert "super-secret-token" not in config_text
    with store_service._connect() as conn:
        ciphertext = conn.execute("SELECT ciphertext FROM capability_secrets").fetchone()[0]
    assert "super-secret-token" not in ciphertext

    session = AgentSession(session_id="secret-session", owner_user_id=1)
    hydrated = capability_service.list_effective_mcp(session, include_secrets=True)[0]
    assert hydrated["headers"]["Authorization"] == "Bearer super-secret-token"
    secret_ref = hydrated["secret_ref"]
    capability_service.upsert_mcp({"name": "private-docs", "url": "https://example.com/updated"}, user_id=1)
    assert capability_service.list_effective_mcp(session, include_secrets=True)[0]["headers"] == hydrated["headers"]
    capability_service.upsert_mcp({"name": "private-docs", "url": "http://another.example/mcp"}, user_id=1)
    assert capability_service.list_effective_mcp(session, include_secrets=True)[0]["headers"] == {}
    assert capability_service.delete_mcp("private-docs", user_id=1)
    assert secret_store_service.get(secret_ref) == {}


def test_store_rejects_mcp_credentials_and_invalid_semver(tmp_path):
    initialize(tmp_path)
    secret_artifact = b'{"name":"unsafe","transport":"streamable_http","url":"https://example.com/mcp","headers":{"Authorization":"token"}}'
    with pytest.raises(ValueError, match="将值留空"):
        extension_store_service.publish(
            kind="mcp", name="unsafe", description="", version="1.0.0",
            submitter_user_id=1, raw_bytes=secret_artifact, filename="mcp.json",
        )
    with pytest.raises(ValueError, match="SemVer"):
        extension_store_service.publish(
            kind="skill", name="bad-version", description="", version="latest",
            submitter_user_id=1, raw_bytes=SKILL, filename="SKILL.md",
        )


def test_store_normalizes_standard_mcp_artifact(tmp_path):
    initialize(tmp_path)
    artifact = b'{"mcpServers":{"docs":{"url":"https://example.com/mcp"}}}'
    entry = extension_store_service.publish(
        kind="mcp", name="docs", description="", version="1.2.3",
        submitter_user_id=1, raw_bytes=artifact, filename="mcp.json",
    )
    extension_store_service.install(entry["entry_id"], scope="user", identity={"user_id": 9})
    installed = capability_service.list_mcp(user_id=9)[0]
    assert installed["name"] == "docs"
    assert installed["transport"] == "streamable_http"


def test_distinct_chinese_skills_keep_their_identity_and_deletion_target(tmp_path):
    initialize(tmp_path)
    for name in ("日报整理", "周报整理"):
        raw = f"---\nname: {name}\ndescription: 汇总\n---\n\n内容".encode()
        capability_service.install_skill(raw_bytes=raw, filename="SKILL.md", user_id=42)

    session = AgentSession(session_id="chinese", owner_user_id=42)
    from app.services.skill_service import skill_service
    items = {item.name: item.capability_id for item in skill_service.list_for_session(session)}
    assert items["日报整理"] != items["周报整理"]
    session.disabled_capability_ids = [items["日报整理"]]
    assert skill_service.resolve_skill(session, "日报整理") is None
    assert skill_service.resolve_skill(session, "周报整理") is not None
    assert capability_service.delete_skill("周报整理", user_id=42)
    assert [item["name"] for item in capability_service.list_user_skills(user_id=42)] == ["日报整理"]


def test_global_mcp_can_be_installed_across_platforms_with_private_install_headers(tmp_path):
    import json

    initialize(tmp_path)
    artifact = json.dumps({"mcpServers": {"共享服务": {
        "url": "http://example.com/mcp", "headers": {"Authorization": "", "X-Workspace": ""},
    }}}, ensure_ascii=False).encode()
    entry = extension_store_service.publish(
        kind="mcp", name="共享工具", description="", version="1.0.0",
        submitter_user_id=1, raw_bytes=artifact, filename="mcp.json", global_market=True,
    )
    legacy = extension_store_service.publish(kind="skill", name="历史技能", description="", version="1.0.0",
                                             submitter_user_id=1, raw_bytes=SKILL, filename="SKILL.md")
    assert extension_store_service.list_entries(9) == []
    with pytest.raises(FileNotFoundError):
        extension_store_service.inspect(legacy["entry_id"], 10)
    with pytest.raises(PermissionError):
        extension_store_service.publish(kind="mcp", name="普通账号发布", description="", version="1.0.0",
                                        submitter_user_id=99, raw_bytes=artifact, filename="mcp.json", global_market=True)
    assert extension_store_service.list_entries(10, include_global=True)[0]["entry_id"] == entry["entry_id"]
    with pytest.raises(ValueError, match="填写 MCP 请求头"):
        extension_store_service.install(entry["entry_id"], scope="user", identity={"user_id": 5}, platform_id=10)
    extension_store_service.install(entry["entry_id"], scope="user", identity={"user_id": 5}, platform_id=10,
                                    headers={"Authorization": "Bearer local-secret", "X-Workspace": "one"})
    session = AgentSession(session_id="global", owner_user_id=5)
    assert capability_service.list_effective_mcp(session, include_secrets=True)[0]["headers"]["X-Workspace"] == "one"
    details = extension_store_service.inspect(entry["entry_id"], 10)
    assert "local-secret" not in Path(details["artifact_path"]).read_text(encoding="utf-8")
    platform = store_service.get_platform_by_key("standalone")
    extension_store_service.install(entry["entry_id"], scope="platform", platform_key=platform["platform_key"],
                                    platform_id=platform["platform_id"],
                                    headers={"Authorization": "Bearer platform-secret", "X-Workspace": "test"})
    installed = capability_service.list_platform_mcp(platform["platform_key"])[0]
    source = {"entry_id": entry["entry_id"], "version": "1.0.0"}
    assert installed["market_source"] == source
    edited = capability_service.upsert_platform_mcp(platform["platform_key"], {
        "name": "共享服务", "url": "http://example.com/updated", "description": "改为平台配置",
    })
    assert edited["market_source"] == {**source, "modified": True}
