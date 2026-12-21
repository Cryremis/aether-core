# backend/tests/test_auth_and_sessions.py
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.auth_service import auth_service
from app.services.conversation_service import conversation_service
from app.services.file_service import file_service
from app.services.platform_baseline_service import platform_baseline_service
from app.services.session_service import session_service
from app.services.session_types import AgentSession
from app.services.skill_service import skill_service
from app.services.store import store_service
from app.services.system_network_service import system_network_service
from app.services.tool_service import tool_service


def initialize_isolated_runtime(tmp_path: Path) -> None:
    storage_root = tmp_path / "storage"
    store_service._db_path = storage_root / "aethercore-test.db"
    store_service._db_path.parent.mkdir(parents=True, exist_ok=True)
    session_service._sessions.clear()
    settings.storage_root = storage_root
    store_service.initialize()


def test_password_login_uses_seeded_admin_account(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    result = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )

    assert result.user.username == settings.auth_system_admin_username
    assert result.user.role == "system_admin"
    assert result.token
    assert result.expires_in > 0


def test_current_user_endpoint_allows_regular_internal_users(tmp_path):
    initialize_isolated_runtime(tmp_path)

    store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="user-001",
        full_name="Regular User",
        email="regular@example.com",
    )
    user = store_service.get_user_by_provider("corp-sso", "user-001")
    assert user is not None

    from app.services.token_service import token_service

    user_token, _ = token_service.create_user_token(user.user_id, user.role)
    client = TestClient(app)
    response = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {user_token}"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["full_name"] == "Regular User"
    assert payload["role"] == "user"
    assert payload["can_manage_platforms"] is False


def test_regular_user_can_submit_and_query_platform_registration_requests(tmp_path):
    initialize_isolated_runtime(tmp_path)

    store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="user-platform-request-001",
        full_name="Platform Request User",
        email="platform-request@example.com",
    )
    user = store_service.get_user_by_provider("corp-sso", "user-platform-request-001")
    assert user is not None

    from app.services.token_service import token_service

    user_token, _ = token_service.create_user_token(user.user_id, user.role)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {user_token}"}

    create_response = client.post(
        "/api/v1/platforms/registration-requests",
        headers=headers,
        json={
            "platform_key": "customer-success-hub",
            "display_name": "Customer Success Hub",
            "description": "for external tenant support",
            "justification": "need to onboard a new host platform",
        },
    )

    assert create_response.status_code == 200
    assert create_response.json()["data"]["platform_key"] == "customer-success-hub"

    list_response = client.get("/api/v1/platforms/registration-requests/mine", headers=headers)
    assert list_response.status_code == 200
    payload = list_response.json()["data"]
    assert len(payload) == 1
    assert payload[0]["display_name"] == "Customer Success Hub"


def test_system_network_endpoint_requires_system_admin(tmp_path):
    initialize_isolated_runtime(tmp_path)

    store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="user-ips-001",
        full_name="Regular User",
        email="regular@example.com",
    )
    user = store_service.get_user_by_provider("corp-sso", "user-ips-001")
    assert user is not None

    from app.services.token_service import token_service

    user_token, _ = token_service.create_user_token(user.user_id, user.role)
    client = TestClient(app)
    response = client.get("/api/v1/admin/ips", headers={"Authorization": f"Bearer {user_token}"})

    assert response.status_code == 403


def test_system_network_endpoint_returns_snapshot_for_system_admin(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )

    def fake_snapshot():
        from app.schemas.system_network import NetworkAddress, NetworkInterface, NetworkSummary, SystemNetworkSnapshot

        return SystemNetworkSnapshot(
            hostname="host-01",
            fqdn="host-01.example.com",
            platform="linux",
            source="ip",
            namespace_scope="host",
            scope_note="当前结果来自 AetherCore 后端所在宿主机的网络命名空间。",
            summary=NetworkSummary(
                interface_count=1,
                up_interface_count=1,
                ipv4_count=1,
                ipv6_count=0,
                public_address_count=0,
            ),
            interfaces=[
                NetworkInterface(
                    name="eth0",
                    state="UP",
                    is_up=True,
                    mtu=1500,
                    mac_address="00:11:22:33:44:55",
                    flags=["UP", "BROADCAST"],
                    interface_type="ethernet",
                    addresses=[
                        NetworkAddress(
                            family="ipv4",
                            address="192.168.10.5",
                            prefix_length=24,
                            is_private=True,
                            category="private",
                        )
                    ],
                )
            ],
            raw_text="2: eth0: <UP,BROADCAST> mtu 1500",
        )

    monkeypatch.setattr(system_network_service, "get_snapshot", fake_snapshot)

    client = TestClient(app)
    response = client.get("/api/v1/admin/ips", headers={"Authorization": f"Bearer {login.token}"})

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["hostname"] == "host-01"
    assert payload["namespace_scope"] == "host"
    assert payload["summary"]["interface_count"] == 1
    assert payload["interfaces"][0]["name"] == "eth0"
    assert payload["interfaces"][0]["addresses"][0]["address"] == "192.168.10.5"


def test_add_80_route_endpoint_requires_system_admin(tmp_path):
    initialize_isolated_runtime(tmp_path)

    store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="user-ips-route-001",
        full_name="Regular User",
        email="regular@example.com",
    )
    user = store_service.get_user_by_provider("corp-sso", "user-ips-route-001")
    assert user is not None

    from app.services.token_service import token_service

    user_token, _ = token_service.create_user_token(user.user_id, user.role)
    client = TestClient(app)
    response = client.post("/api/v1/admin/ips/routes/80", headers={"Authorization": f"Bearer {user_token}"})

    assert response.status_code == 403


def test_add_80_route_endpoint_executes_for_system_admin(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )

    def fake_apply_route():
        return {
            "gateway_ip": "80.253.32.1",
            "detected_80_prefix_ips": ["80.12.34.56"],
            "command": "route add -net 80.0.0.0 netmask 255.0.0.0 gw 80.253.32.1",
            "stdout": "ok",
            "stderr": "",
            "return_code": 0,
            "namespace_scope": "host",
        }

    monkeypatch.setattr(system_network_service, "apply_route_for_80_network", fake_apply_route)

    client = TestClient(app)
    response = client.post(
        "/api/v1/admin/ips/routes/80",
        headers={"Authorization": f"Bearer {login.token}"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["gateway_ip"] == "80.253.32.1"
    assert payload["command"].endswith("gw 80.253.32.1")


def test_conversations_are_isolated_for_internal_users_and_host_users(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    regular_user = store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="regular-user-001",
        full_name="Regular User",
        email="regular@example.com",
    )
    assert admin is not None

    admin_session = conversation_service.bootstrap_admin_workbench(admin)
    regular_session = conversation_service.bootstrap_admin_workbench(regular_user)

    admin_items = conversation_service.list_for_admin(admin)
    regular_items = conversation_service.list_for_admin(regular_user)

    assert [item.session_id for item in admin_items] == [admin_session.session_id]
    assert [item.session_id for item in regular_items] == [regular_session.session_id]

    platform = store_service.create_platform(
        platform_key="dash-test",
        display_name="Dash Test",
        host_type="embedded",
        description="test platform",
        owner_user_id=admin.user_id,
    )

    first_session, _ = conversation_service.bootstrap_host_workbench(
        platform_key=platform["platform_key"],
        external_user_id="user-a",
        external_user_name="User A",
        external_org_id="org-a",
        conversation_id=None,
        conversation_key="conversation-a",
        host_name="Dash",
    )
    second_session, _ = conversation_service.bootstrap_host_workbench(
        platform_key=platform["platform_key"],
        external_user_id="user-b",
        external_user_name="User B",
        external_org_id="org-a",
        conversation_id=None,
        conversation_key="conversation-b",
        host_name="Dash",
    )

    first_user_items = conversation_service.list_for_host_user(
        platform_id=platform["platform_id"],
        external_user_id="user-a",
    )
    second_user_items = conversation_service.list_for_host_user(
        platform_id=platform["platform_id"],
        external_user_id="user-b",
    )

    assert [item.session_id for item in first_user_items] == [first_session.session_id]
    assert [item.session_id for item in second_user_items] == [second_session.session_id]


def test_embed_bootstrap_rejects_platform_key_mismatch(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="dash-embed",
        display_name="Dash Embed",
        host_type="embedded",
        description="embed test platform",
        owner_user_id=admin.user_id,
    )

    client = TestClient(app)
    response = client.post(
        "/api/v1/platforms/embed/bootstrap",
        headers={"X-Aether-Platform-Secret": platform["host_secret"]},
        json={
            "platform_key": "standalone",
            "external_user_id": "embed-user",
            "external_user_name": "Embed User",
            "external_org_id": "org-embed",
            "conversation_id": None,
            "conversation_key": "embed-conversation",
            "host_name": "Dash",
        },
    )

    assert response.status_code == 403


def test_platform_integration_guide_returns_expected_snippets(tmp_path):
    initialize_isolated_runtime(tmp_path)
    settings.app_public_base_url = "https://ac-backend.example.com"
    settings.manage_frontend_public_base_url = "https://ac.example.com"

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="guide-demo",
        display_name="Guide Demo",
        host_type="embedded",
        description="integration guide test platform",
        owner_user_id=admin.user_id,
    )

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )

    client = TestClient(app)
    response = client.get(
        f"/api/v1/platforms/{platform['platform_id']}/integration-guide",
        headers={"Authorization": f"Bearer {login.token}"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]

    assert payload["platform_key"] == "guide-demo"
    assert payload["display_name"] == "Guide Demo"
    assert payload["bind_api_path"] == "/api/v1/aethercore/embed/bind"
    assert payload["frontend_script_path"] == "/api/v1/host/public/embed/aethercore-embed.js"
    assert payload["frontend_script_url"] == "https://ac-backend.example.com/api/v1/host/public/embed/aethercore-embed.js"
    assert payload["recommended_mode_id"] == "production_authenticated"
    assert len(payload["modes"]) == 2
    assert any(item["mode_id"] == "production_browser_guest" for item in payload["modes"])
    assert any(item["mode_id"] == "production_authenticated" for item in payload["modes"])
    assert any(item["access_stage"] == "production" and item["identity_scenario"] == "browser_guest" for item in payload["modes"])
    assert any(item["access_stage"] == "production" and item["identity_scenario"] == "authenticated_user" for item in payload["modes"])
    assert all(item["access_stage"] == "production" for item in payload["modes"])
    assert any(item["key"] == "YOUR_API_BASE_URL" for item in payload["placeholders"])
    assert 'platformKey: "guide-demo"' in payload["snippets"]["frontend"]
    assert 'workbenchUrl: "https://ac.example.com"' in payload["snippets"]["frontend"]
    assert 'src="https://ac-backend.example.com/api/v1/host/public/embed/aethercore-embed.js"' in payload["snippets"]["frontend"]
    assert 'bindUrl: "/api/v1/aethercore/embed/bind"' in payload["snippets"]["frontend"]
    assert "assistantPreview:" in payload["snippets"]["frontend"]
    assert "proactive: { enabled: true }" in payload["snippets"]["frontend"]
    assert "{{YOUR_USER_ID_RESOLVER}}" in payload["snippets"]["frontend"]
    assert payload["snippets"]["backend_env"] == ""
    assert 'AETHERCORE_PLATFORM_KEY = "guide-demo"' in payload["snippets"]["backend_fastapi"]
    assert f'AETHERCORE_PLATFORM_SECRET = "{platform["host_secret"]}"' in payload["snippets"]["backend_fastapi"]
    assert "{{YOUR_USER_RESOLVER}}" in payload["snippets"]["backend_fastapi"]
    assert '@router.post("/api/v1/aethercore/embed/bind")' in payload["snippets"]["backend_fastapi"]
    assert "X-Aether-Platform-Secret" in payload["snippets"]["backend_fastapi"]
    assert "AETHERCORE_HOST_CALLBACK_BASE_URL" in payload["snippets"]["backend_fastapi"]
    assert '"workbench_url": data.get("workbench_url")' in payload["snippets"]["backend_fastapi"]
    auth_mode = next(item for item in payload["modes"] if item["mode_id"] == "production_authenticated")
    assert any(s["snippet_id"] == "frontend_authenticated_same_origin" for s in auth_mode["snippets"])
    assert any(s["snippet_id"] == "frontend_authenticated_cross_origin" for s in auth_mode["snippets"])
    guest_mode = next(item for item in payload["modes"] if item["mode_id"] == "production_browser_guest")
    assert any(s["snippet_id"] == "frontend_browser_guest_same_origin" for s in guest_mode["snippets"])
    assert any(s["snippet_id"] == "frontend_browser_guest_cross_origin" for s in guest_mode["snippets"])


def test_platform_admin_can_update_runtime_image_and_recycle_runtimes(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="image-config-demo",
        display_name="Image Config Demo",
        host_type="embedded",
        description="platform image config test",
        owner_user_id=admin.user_id,
    )

    observed: dict[str, object] = {}

    async def fake_collect_platform_runtimes(platform_id: int, *, reason: str) -> int:
        observed["platform_id"] = platform_id
        observed["reason"] = reason
        return 3

    monkeypatch.setattr(
        "app.api.routes.platform_runtime_images.workspace_runtime_service.collect_platform_runtimes",
        fake_collect_platform_runtimes,
    )

    client = TestClient(app)
    response = client.put(
        f"/api/v1/platform-runtime-images/platform/{platform['platform_id']}",
        headers={"Authorization": f"Bearer {login.token}"},
        json={"image": "registry.example.com/aether/platform:2026.05.12"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["custom_image"] == "registry.example.com/aether/platform:2026.05.12"
    assert payload["resolved_image"] == "registry.example.com/aether/platform:2026.05.12"
    assert payload["recycled_runtime_count"] == 3
    assert observed["platform_id"] == platform["platform_id"]
    assert observed["reason"] == "platform_image_updated"

    refreshed = store_service.get_platform_by_id(platform["platform_id"])
    assert refreshed is not None
    assert refreshed["sandbox_image"] == "registry.example.com/aether/platform:2026.05.12"


def test_platform_admin_can_update_sandbox_proxy_and_recycle_runtimes(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="sandbox-proxy-demo",
        display_name="Sandbox Proxy Demo",
        host_type="embedded",
        description="platform sandbox proxy test",
        owner_user_id=admin.user_id,
    )

    observed: dict[str, object] = {}

    async def fake_collect_platform_runtimes(platform_id: int, *, reason: str) -> int:
        observed["platform_id"] = platform_id
        observed["reason"] = reason
        return 4

    monkeypatch.setattr(
        "app.api.routes.platform_sandbox_proxy.workspace_runtime_service.collect_platform_runtimes",
        fake_collect_platform_runtimes,
    )

    client = TestClient(app)
    response = client.put(
        f"/api/v1/platform-sandbox-proxy/platform/{platform['platform_id']}",
        headers={"Authorization": f"Bearer {login.token}"},
        json={
            "enabled": True,
            "http_proxy": "http://proxy.example.com:7890",
            "https_proxy": "http://proxy.example.com:7890",
            "all_proxy": "",
            "no_proxy": "dashscope.aliyuncs.com,localhost",
            "inherit_host_proxy": False,
        },
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["enabled"] is True
    assert payload["http_proxy"] == "http://proxy.example.com:7890"
    assert payload["recycled_runtime_count"] == 4
    assert observed["platform_id"] == platform["platform_id"]
    assert observed["reason"] == "platform_sandbox_proxy_updated"

    refreshed = store_service.get_platform_by_id(platform["platform_id"])
    assert refreshed is not None
    assert refreshed["sandbox_proxy_http"] == "http://proxy.example.com:7890"


def test_platform_runtime_image_guide_returns_build_contract(tmp_path):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="image-guide-demo",
        display_name="Image Guide Demo",
        host_type="embedded",
        description="platform image guide test",
        owner_user_id=admin.user_id,
    )

    client = TestClient(app)
    response = client.get(
        f"/api/v1/platform-runtime-images/platform/{platform['platform_id']}/guide",
        headers={"Authorization": f"Bearer {login.token}"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["display_name"] == "Image Guide Demo"
    assert payload["build_spec"]["target_os"] == "linux"
    assert payload["build_spec"]["target_arch"] == "amd64"
    assert "/workspace/work" in payload["build_spec"]["required_directories"]
    assert "AETHER_WORK_DIR" in payload["build_spec"]["required_env_vars"]
    assert "docker save your-image:tag -o platform-image.tar" in "\n".join(payload["build_spec"]["build_steps"])
    assert "FROM ubuntu:24.04" in payload["build_spec"]["sample_dockerfile"]


def test_platform_admin_can_upload_runtime_image_and_enable_it(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="image-upload-demo",
        display_name="Image Upload Demo",
        host_type="embedded",
        description="platform image upload test",
        owner_user_id=admin.user_id,
    )

    observed: dict[str, object] = {}

    async def fake_publish(platform_id: int, upload_file):
        observed["platform_id"] = platform_id
        observed["filename"] = upload_file.filename
        return platform_runtime_image_service.update_image(platform_id, "registry.example.com/aether/platform:upload")

    async def fake_collect_platform_runtimes(platform_id: int, *, reason: str) -> int:
        observed["collect_reason"] = reason
        return 2

    async def fake_cleanup_replaced_image(image: str, *, keep_image: str) -> None:
        observed["cleanup_image"] = image
        observed["cleanup_keep_image"] = keep_image

    from app.services.platform_runtime_image_service import platform_runtime_image_service

    monkeypatch.setattr(
        "app.api.routes.platform_runtime_images.platform_runtime_image_service.publish_uploaded_image",
        fake_publish,
    )
    monkeypatch.setattr(
        "app.api.routes.platform_runtime_images.workspace_runtime_service.collect_platform_runtimes",
        fake_collect_platform_runtimes,
    )
    monkeypatch.setattr(
        "app.api.routes.platform_runtime_images.platform_runtime_image_service.cleanup_replaced_image",
        fake_cleanup_replaced_image,
    )

    client = TestClient(app)
    response = client.post(
        f"/api/v1/platform-runtime-images/platform/{platform['platform_id']}/upload",
        headers={"Authorization": f"Bearer {login.token}"},
        files={"image_file": ("platform-image.tar", b"fake image tar", "application/x-tar")},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["resolved_image"] == "registry.example.com/aether/platform:upload"
    assert payload["recycled_runtime_count"] == 2
    assert observed["platform_id"] == platform["platform_id"]
    assert observed["filename"] == "platform-image.tar"
    assert observed["collect_reason"] == "platform_image_uploaded"


def test_public_embed_loader_is_served_from_backend(tmp_path):
    initialize_isolated_runtime(tmp_path)

    client = TestClient(app)
    response = client.get("/api/v1/host/public/embed/aethercore-embed.js")

    assert response.status_code == 200
    assert "window.mountAetherCore" in response.text
    assert "application/javascript" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-cache"


def test_platform_registration_approval_creates_platform_and_assigns_applicant(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin_login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    applicant = store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="applicant-001",
        full_name="Applicant User",
        email="applicant@example.com",
    )
    from app.services.token_service import token_service

    applicant_token, _ = token_service.create_user_token(applicant.user_id, applicant.role)

    client = TestClient(app)
    create_response = client.post(
        "/api/v1/platforms/registration-requests",
        headers={"Authorization": f"Bearer {applicant_token}"},
        json={
            "platform_key": "growth-hub",
            "display_name": "Growth Hub",
            "description": "Growth team workspace",
            "justification": "Need dedicated LLM and baseline assets",
        },
    )

    assert create_response.status_code == 200
    request_id = create_response.json()["data"]["request_id"]

    approve_response = client.post(
        f"/api/v1/platforms/registration-requests/{request_id}/approve",
        headers={"Authorization": f"Bearer {admin_login.token}"},
        json={"review_comment": "Approved"},
    )

    assert approve_response.status_code == 200
    payload = approve_response.json()["data"]
    assert payload["status"] == "approved"
    assert payload["approved_platform_id"] is not None

    platform = store_service.get_platform_by_key("growth-hub")
    assert platform is not None
    assert platform["owner_user_id"] == applicant.user_id
    assert store_service.is_platform_admin(platform_id=platform["platform_id"], user_id=applicant.user_id)


def test_oauth_login_creates_regular_user_without_manual_preauthorization(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    monkeypatch.setattr(settings, "auth_oauth_providers", "corp-sso")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_DISPLAY_NAME", "Company SSO")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_CLIENT_ID", "client-id")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_AUTHORIZE_URL", "https://sso.example.com/oauth2/authorize")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_TOKEN_URL", "https://sso.example.com/oauth2/token")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_USERINFO_URL", "https://sso.example.com/oauth2/userinfo")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_USER_ID_FIELDS", "uuid")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_USER_NAME_FIELDS", "displayNameCn")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_USER_EMAIL_FIELDS", "email")
    from app.services.oauth_service import oauth_service

    oauth_service.reload()

    async def fake_exchange_code_for_token(provider_key: str, code: str, redirect_uri: str):
        return {"access_token": "fake-token"}

    async def fake_get_user_info(provider_key: str, access_token: str):
        return {
            "uuid": "uuid-001",
            "uid": "A1234567",
            "employeeNumber": "1234567",
            "displayNameCn": "Zhang San",
            "email": "zhangsan@example.com",
        }

    monkeypatch.setattr("app.services.auth_service.oauth_service.exchange_code_for_token", fake_exchange_code_for_token)
    monkeypatch.setattr("app.services.auth_service.oauth_service.get_user_info", fake_get_user_info)

    result = asyncio.run(auth_service.login_with_oauth("corp-sso", "demo-code", "http://localhost/callback"))

    assert result.user.provider == "corp-sso"
    assert result.user.full_name == "Zhang San"
    assert result.user.role == "user"


def test_oauth_provider_list_logs_incomplete_provider_configuration(tmp_path, monkeypatch, caplog):
    initialize_isolated_runtime(tmp_path)

    monkeypatch.setattr(settings, "auth_oauth_providers", "corp-sso")
    monkeypatch.setenv("AUTH_OAUTH_CORP_SSO_CLIENT_ID", "client-id")
    from app.services.oauth_service import oauth_service

    oauth_service.reload()

    with caplog.at_level("WARNING"):
        providers = oauth_service.list_enabled_providers()

    assert providers == []
    assert "OAuth provider 'corp-sso' is declared but incomplete" in caplog.text
    assert "AUTH_OAUTH_CORP_SSO_CLIENT_SECRET" in caplog.text
    assert "AUTH_OAUTH_CORP_SSO_AUTHORIZE_URL" in caplog.text
    assert "AUTH_OAUTH_CORP_SSO_TOKEN_URL" in caplog.text
    assert "AUTH_OAUTH_CORP_SSO_USERINFO_URL" in caplog.text


def test_oauth_provider_list_reads_provider_details_from_env_file(monkeypatch):
    monkeypatch.setattr(settings, "auth_oauth_providers", "corp-sso")
    from app.services.oauth_service import oauth_service
    from app.services import oauth_service as oauth_module

    oauth_service.reload()
    monkeypatch.setattr(
        oauth_module,
        "_load_backend_env_file",
        lambda: {
            "AUTH_OAUTH_CORP_SSO_DISPLAY_NAME": "Company SSO",
            "AUTH_OAUTH_CORP_SSO_CLIENT_ID": "client-id",
            "AUTH_OAUTH_CORP_SSO_CLIENT_SECRET": "client-secret",
            "AUTH_OAUTH_CORP_SSO_AUTHORIZE_URL": "https://sso.example.com/oauth2/authorize",
            "AUTH_OAUTH_CORP_SSO_TOKEN_URL": "https://sso.example.com/oauth2/token",
            "AUTH_OAUTH_CORP_SSO_USERINFO_URL": "https://sso.example.com/oauth2/userinfo",
            "AUTH_OAUTH_CORP_SSO_SCOPE": "base.profile",
        },
    )

    providers = oauth_service.list_enabled_providers()

    assert len(providers) == 1
    assert providers[0]["provider_key"] == "corp-sso"
    assert providers[0]["display_name"] == "Company SSO"
    assert "client_id=client-id" in providers[0]["authorize_url_template"]


def test_host_bind_requires_platform_secret_and_matching_platform_key(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="poc-host",
        display_name="POC Host",
        host_type="embedded",
        description="host bind test platform",
        owner_user_id=admin.user_id,
    )

    payload = {
        "platform_key": platform["platform_key"],
        "host_name": "POC",
        "context": {
            "user": {"id": "user-1", "name": "User 1"},
            "extras": {"host_callback_base_url": "http://localhost:8000"},
        },
        "tools": [],
        "skills": [],
        "apis": [],
    }

    client = TestClient(app)
    unauthorized = client.post("/api/v1/host/bind", json=payload)
    assert unauthorized.status_code == 401

    forbidden = client.post(
        "/api/v1/host/bind",
        headers={"X-Aether-Platform-Secret": platform["host_secret"]},
        json={**payload, "platform_key": "standalone"},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "平台密钥与目标平台不匹配"


def test_host_bind_uses_conversation_key_to_control_reuse(tmp_path):
    initialize_isolated_runtime(tmp_path)
    settings.app_public_base_url = ""
    settings.manage_frontend_public_base_url = ""

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="poc-conversation",
        display_name="POC Conversation",
        host_type="embedded",
        description="host conversation test platform",
        owner_user_id=admin.user_id,
    )

    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}

    def bind(conversation_key: str):
        response = client.post(
            "/api/v1/host/bind",
            headers=headers,
            json={
                "platform_key": platform["platform_key"],
                "host_name": "POC",
                "conversation_key": conversation_key,
                "context": {
                    "user": {"id": "user-1", "name": "User 1"},
                    "extras": {"host_callback_base_url": "http://localhost:8000"},
                },
                "tools": [],
                "skills": [],
                "apis": [],
            },
        )
        assert response.status_code == 200
        return response.json()["data"]

    first = bind("thread-a")
    second = bind("thread-a")
    third = bind("thread-b")

    assert first["conversation_id"] == second["conversation_id"]
    assert first["session_id"] == second["session_id"]
    assert first["conversation_key"] == "thread-a"
    assert first["workbench_url"].startswith("http://127.0.0.1:5178?embed_token=")
    assert f"session_id={first['session_id']}" in first["workbench_url"]
    assert third["conversation_id"] != first["conversation_id"]
    assert third["session_id"] != first["session_id"]
    assert third["conversation_key"] == "thread-b"


def test_host_bind_reuses_conversation_when_session_id_collides_with_new_key(tmp_path):
    """回归: 同一 session_id 换 conversation_key 再绑定时不应撞 UNIQUE 约束。

    触发场景: 宿主首次 bind 生成 session S + conversation(key=A),第二次 bind 复用
    同一 session_id=S 但传入新 conversation_key=B。find_host_conversation 按 B 查不到,
    若不做幂等保护会重复 INSERT 同一 session_id 撞 UNIQUE → 500。
    """
    initialize_isolated_runtime(tmp_path)
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="idempotent-bind",
        display_name="Idempotent Bind",
        host_type="embedded",
        description="session_id idempotency test platform",
        owner_user_id=admin.user_id,
    )

    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    base_payload = {
        "platform_key": platform["platform_key"],
        "host_name": "POC",
        "context": {
            "user": {"id": "user-1", "name": "User 1"},
            "extras": {"host_callback_base_url": "http://localhost:8000"},
        },
        "tools": [],
        "skills": [],
        "apis": [],
    }

    # 第一次 bind: 正常创建会话,key=thread-a
    first = client.post(
        "/api/v1/host/bind",
        headers=headers,
        json={**base_payload, "conversation_key": "thread-a"},
    )
    assert first.status_code == 200
    session_id = first.json()["data"]["session_id"]
    first_conv_id = first.json()["data"]["conversation_id"]

    # 第二次 bind: 同一 session_id 但换 conversation_key=thread-b —— 不应 500
    second = client.post(
        "/api/v1/host/bind",
        headers=headers,
        json={**base_payload, "session_id": session_id, "conversation_key": "thread-b"},
    )
    assert second.status_code == 200
    second_data = second.json()["data"]

    # 复用同一 session_id 和 conversation,不会重复插入
    assert second_data["session_id"] == session_id
    assert second_data["conversation_id"] == first_conv_id

    # 确认 conversations 表仍只有该 session_id 的一条记录
    assert store_service.get_conversation_by_session(session_id) is not None


def test_host_bind_backfills_external_user_name_on_reuse(tmp_path):
    """回归: bind 复用已有会话时回填缺失的 external_user_name。

    触发场景: 会话先由 agent 运行时自动创建(engine.py,不写 external_user_name),
    之后宿主 bind 复用该会话(else 分支)。若不回填,管理界面只能 fallback 到
    external_user_id(如 "52"),而非显示真实用户名。
    """
    initialize_isolated_runtime(tmp_path)
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="backfill-name",
        display_name="Backfill Name",
        host_type="embedded",
        description="external_user_name backfill test",
        owner_user_id=admin.user_id,
    )

    # 模拟 engine 运行时自动创建会话(metadata 为空,不含 external_user_name)
    store_service.create_conversation(
        session_id="sess_backfill_test",
        title="新对话",
        host_name="POC",
        platform_id=platform["platform_id"],
        external_user_id="user-1",
        conversation_key="thread-a",
        metadata={},
    )

    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    response = client.post(
        "/api/v1/host/bind",
        headers=headers,
        json={
            "platform_key": platform["platform_key"],
            "host_name": "POC",
            "conversation_key": "thread-a",
            "context": {
                "user": {"id": "user-1", "name": "苏雷雷"},
                "extras": {"host_callback_base_url": "http://localhost:8000"},
            },
            "tools": [],
            "skills": [],
            "apis": [],
        },
    )
    assert response.status_code == 200

    # 验证 metadata 已回填 external_user_name
    conversation = store_service.get_conversation_by_session("sess_backfill_test")
    assert conversation is not None
    metadata = json.loads(conversation.get("metadata_json") or "{}")
    assert metadata.get("external_user_name") == "苏雷雷"


def test_host_tool_catalog_api_supports_atomic_source_updates_and_rebind(tmp_path):
    initialize_isolated_runtime(tmp_path)
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="dynamic-host-tools",
        display_name="Dynamic Host Tools",
        host_type="embedded",
        description="dynamic host tool catalog test",
        owner_user_id=admin.user_id,
    )
    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    page_tool = {
        "name": "current_page_tool",
        "description": "operate the current page",
        "endpoint": "/api/tools/current-page",
        "input_schema": {"type": "object", "properties": {}},
    }
    wait_tool = {
        **page_tool,
        "name": "inference_wait_task_stage",
        "endpoint": "/api/tools/wait-task-stage",
    }
    new_wait_tool = {
        **wait_tool,
        "input_schema": {"type": "object", "properties": {"wait_seconds": {"type": "integer"}}},
    }
    bind_payload = {
        "platform_key": platform["platform_key"],
        "host_name": "POC",
        "conversation_key": "dynamic-tools-thread",
        "context": {
            "user": {"id": "user-1", "name": "User 1"},
            "extras": {"host_callback_base_url": "http://localhost:8000"},
        },
        "tools": [page_tool, wait_tool],
        "tool_source_id": "host:page",
        "tool_update_mode": "replace_source",
        "tool_refresh_policy": "round_boundary",
    }
    bound = client.post("/api/v1/host/bind", headers=headers, json=bind_payload)
    assert bound.status_code == 200
    session_id = bound.json()["data"]["session_id"]
    initial_revision = bound.json()["data"]["tool_catalog_revision"]

    added = client.patch(
        f"/api/v1/host/sessions/{session_id}/tools",
        headers=headers,
        json={
            "source_id": "host:on-demand",
            "expected_revision": initial_revision,
            "operations": [{
                "op": "upsert",
                "tool": {
                    "name": "on_demand_tool",
                    "description": "perform an on-demand operation",
                    "endpoint": "/api/tools/on-demand",
                    "input_schema": {"type": "object", "properties": {}},
                },
            }, {"op": "upsert", "tool": wait_tool}],
        },
    )
    assert added.status_code == 200
    assert added.json()["data"]["added"] == ["on_demand_tool"]
    updated_revision = added.json()["data"]["revision"]

    stale = client.patch(
        f"/api/v1/host/sessions/{session_id}/tools",
        headers=headers,
        json={
            "source_id": "host:on-demand",
            "expected_revision": initial_revision,
            "operations": [{"op": "remove", "name": "on_demand_tool"}],
        },
    )
    assert stale.status_code == 409
    assert "版本冲突" in stale.json()["detail"]

    rebound = client.post(
        "/api/v1/host/bind",
        headers=headers,
        json={
            **bind_payload,
            "tools": [{**page_tool, "name": "next_page_tool"}, new_wait_tool],
            "conversation_id": bound.json()["data"]["conversation_id"],
        },
    )
    assert rebound.status_code == 200, rebound.text
    assert rebound.json()["data"]["session_id"] == session_id
    session_service._sessions.clear()
    catalog = client.get(
        f"/api/v1/host/sessions/{session_id}/tools",
        headers=headers,
        params={"include_descriptors": True},
    )
    assert catalog.status_code == 200
    catalog_data = catalog.json()["data"]
    assert catalog_data["revision"] > updated_revision
    assert catalog_data["refresh_policy"] == "round_boundary"
    assert {item["name"] for item in catalog_data["tools"]} == {
        "next_page_tool",
        "on_demand_tool",
        "inference_wait_task_stage",
    }
    sources_by_name = {item["name"]: item["source_ids"] for item in catalog_data["tools"]}
    assert sources_by_name == {
        "next_page_tool": ["host:page"],
        "on_demand_tool": ["host:on-demand"],
        "inference_wait_task_stage": ["host:page"],
    }
    wait_entry = next(item for item in catalog_data["tools"] if item["name"] == wait_tool["name"])
    assert wait_entry["descriptor"]["input_schema"] == new_wait_tool["input_schema"]
    cache = session_service.get_or_create(session_id).host_tool_collections["host:on-demand"]
    assert [item["name"] for item in cache] == ["on_demand_tool"]


def test_host_bind_materializes_platform_baseline_skills_for_new_and_existing_sessions(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="adcp",
        display_name="ADCP",
        host_type="embedded",
        description="host baseline skill test platform",
        owner_user_id=admin.user_id,
    )
    platform_root = platform_baseline_service.ensure_platform_root(platform["platform_key"])
    skill_dir = platform_root / "skills" / "new-folder"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: new-folder\ndescription: embedded baseline skill\n---\n\nhello from embedded baseline\n",
        encoding="utf-8",
    )

    client = TestClient(app)
    headers = {"X-Aether-Platform-Secret": platform["host_secret"]}
    payload = {
        "platform_key": platform["platform_key"],
        "host_name": "POC",
        "conversation_key": "thread-a",
        "context": {
            "user": {"id": "user-1", "name": "User 1"},
            "extras": {"host_callback_base_url": "http://localhost:8000"},
        },
        "tools": [],
        "skills": [],
        "apis": [],
    }

    first = client.post("/api/v1/host/bind", headers=headers, json=payload)
    assert first.status_code == 200
    session_id = first.json()["data"]["session_id"]
    session = session_service.get_or_create(session_id)
    assert any(item.name == "new-folder" for item in skill_service.list_for_session(session))

    session.baseline_root = ""
    session.platform_skills = []
    session.platform_files = []
    session_service.persist(session)

    rebound = client.post("/api/v1/host/bind", headers=headers, json=payload)
    assert rebound.status_code == 200
    repaired_session = session_service.get_or_create(session_id)
    assert any(item.name == "new-folder" for item in skill_service.list_for_session(repaired_session))


def test_embed_bootstrap_new_session_inherits_platform_baseline_skills(tmp_path):
    initialize_isolated_runtime(tmp_path)
    settings.app_public_base_url = ""
    settings.manage_frontend_public_base_url = ""

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="adcp",
        display_name="ADCP",
        host_type="embedded",
        description="embed bootstrap baseline skill test platform",
        owner_user_id=admin.user_id,
    )
    platform_root = platform_baseline_service.ensure_platform_root(platform["platform_key"])
    skill_dir = platform_root / "skills" / "new-folder"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: new-folder\ndescription: embedded baseline skill\n---\n\nhello from embedded baseline\n",
        encoding="utf-8",
    )

    client = TestClient(app)
    bind_response = client.post(
        "/api/v1/host/bind",
        headers={"X-Aether-Platform-Secret": platform["host_secret"]},
        json={
            "platform_key": platform["platform_key"],
            "host_name": "POC",
            "conversation_key": "thread-a",
            "context": {
                "user": {"id": "user-1", "name": "User 1"},
                "extras": {"host_callback_base_url": "http://localhost:8000"},
            },
            "tools": [],
            "skills": [],
            "apis": [],
        },
    )
    assert bind_response.status_code == 200
    bind_data = bind_response.json()["data"]
    embed_token = bind_data["token"]
    source_session_id = bind_data["session_id"]

    bootstrap_response = client.post(
        f"/api/v1/agent/sessions/bootstrap?session_id={source_session_id}",
        headers={"Authorization": f"Bearer {embed_token}"},
    )
    assert bootstrap_response.status_code == 200
    new_session_id = bootstrap_response.json()["data"]["session_id"]
    assert new_session_id != source_session_id

    summary_response = client.get(
        f"/api/v1/agent/sessions/{new_session_id}",
        headers={"Authorization": f"Bearer {embed_token}"},
    )
    assert summary_response.status_code == 200
    skills = summary_response.json()["data"]["skills"]
    assert any(item["name"] == "new-folder" for item in skills)


def test_embed_session_cannot_modify_shared_platform_baseline_file(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform = store_service.create_platform(
        platform_key="adcp",
        display_name="ADCP",
        host_type="embedded",
        description="shared baseline readonly test platform",
        owner_user_id=admin.user_id,
    )
    platform_root = platform_baseline_service.ensure_platform_root(platform["platform_key"])
    (platform_root / "work").mkdir(parents=True, exist_ok=True)
    (platform_root / "work" / "guide.txt").write_text("baseline guide\n", encoding="utf-8")

    client = TestClient(app)
    bind_response = client.post(
        "/api/v1/host/bind",
        headers={"X-Aether-Platform-Secret": platform["host_secret"]},
        json={
            "platform_key": platform["platform_key"],
            "host_name": "POC",
            "conversation_key": "thread-a",
            "context": {
                "user": {"id": "user-1", "name": "User 1"},
                "extras": {"host_callback_base_url": "http://localhost:8000"},
            },
            "tools": [],
            "skills": [],
            "apis": [],
        },
    )
    assert bind_response.status_code == 200
    bind_data = bind_response.json()["data"]
    embed_token = bind_data["token"]
    session_id = bind_data["session_id"]

    summary_response = client.get(
        f"/api/v1/agent/sessions/{session_id}",
        headers={"Authorization": f"Bearer {embed_token}"},
    )
    assert summary_response.status_code == 200
    files = summary_response.json()["data"]["files"]
    guide = next(item for item in files if item["name"] == "guide.txt")

    session = session_service.get_or_create(session_id)
    assert file_service.read_text(session, relative_path="work/guide.txt").strip() == "baseline guide"

    update_response = client.put(
        f"/api/v1/agent/files/{guide['file_id']}/content?session_id={session_id}",
        headers={"Authorization": f"Bearer {embed_token}"},
        json={"content": "mutated\n"},
    )
    assert update_response.status_code == 403
    assert "只读资源" in update_response.json()["detail"]
    assert (platform_root / "work" / "guide.txt").read_text(encoding="utf-8") == "baseline guide\n"


def test_host_tool_requires_auth_when_injection_is_enabled():
    session = AgentSession(
        session_id="sess-host-auth",
        host_context={"extras": {"host_callback_base_url": "http://localhost:8000"}},
        host_tools=[
            {
                "name": "secure_tool",
                "description": "secure tool",
                "endpoint": "/api/tool",
                "requires_auth": True,
                "auth_inject": True,
            }
        ],
    )

    with pytest.raises(RuntimeError, match="未提供 host auth"):
        asyncio.run(tool_service.execute(session, "secure_tool", {}))


def test_session_workboard_supports_manual_crud(tmp_path):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    session = conversation_service.bootstrap_admin_workbench(admin)

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {login.token}"}

    update_response = client.patch(
        f"/api/v1/agent/sessions/{session.session_id}/workboard",
        headers=headers,
        json={
            "ops": [
                {
                    "op": "add_item",
                    "id": "item-a",
                    "title": "Review TODO UX",
                    "notes": "Need direct edit controls",
                    "priority": "high",
                    "status": "pending",
                    "source": "user",
                    "owner": "user",
                },
                {
                    "op": "update_item",
                    "id": "item-a",
                    "status": "in_progress",
                    "notes": "Editing in progress",
                },
            ]
        },
    )

    assert update_response.status_code == 200
    payload = update_response.json()["data"]
    assert payload["items"][0]["id"] == "item-a"
    assert payload["items"][0]["status"] == "in_progress"
    assert payload["items"][0]["source"] == "user"

    get_response = client.get(
        f"/api/v1/agent/sessions/{session.session_id}/workboard",
        headers=headers,
    )
    assert get_response.status_code == 200
    assert get_response.json()["data"]["items"][0]["notes"] == "Editing in progress"

    delete_response = client.patch(
        f"/api/v1/agent/sessions/{session.session_id}/workboard",
        headers=headers,
        json={"ops": [{"op": "remove_item", "id": "item-a"}]},
    )
    assert delete_response.status_code == 200
    assert delete_response.json()["data"]["items"] == []


def test_platform_admin_can_audit_managed_platform_conversations(tmp_path):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform_admin = store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="platform-admin-001",
        full_name="Platform Admin",
        email="platform-admin@example.com",
    )
    other_admin = store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="other-admin-001",
        full_name="Other Admin",
        email="other-admin@example.com",
    )

    from app.services.token_service import token_service

    platform_admin_token, _ = token_service.create_user_token(platform_admin.user_id, platform_admin.role)

    managed_platform = store_service.create_platform(
        platform_key="audit-hub",
        display_name="Audit Hub",
        host_type="embedded",
        description="audit platform",
        owner_user_id=admin.user_id,
    )
    store_service.add_platform_admin(
        platform_id=managed_platform["platform_id"],
        user_id=platform_admin.user_id,
        assigned_by=admin.user_id,
    )
    unmanaged_platform = store_service.create_platform(
        platform_key="other-hub",
        display_name="Other Hub",
        host_type="embedded",
        description="other platform",
        owner_user_id=other_admin.user_id,
    )

    managed_session, _ = conversation_service.bootstrap_host_workbench(
        platform_key=managed_platform["platform_key"],
        external_user_id="user-a",
        external_user_name="User A",
        external_org_id="org-a",
        conversation_id=None,
        conversation_key="audit-1",
        host_name="Audit Host",
    )
    managed_session.messages = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]
    session_service.persist(managed_session)
    store_service.touch_conversation(managed_session.session_id, message_count=len(managed_session.messages))

    unmanaged_session, _ = conversation_service.bootstrap_host_workbench(
        platform_key=unmanaged_platform["platform_key"],
        external_user_id="user-b",
        external_user_name="User B",
        external_org_id="org-b",
        conversation_id=None,
        conversation_key="audit-2",
        host_name="Other Host",
    )

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {platform_admin_token}"}

    listing = client.get("/api/v1/admin/conversations", headers=headers)
    assert listing.status_code == 200
    items = listing.json()["data"]["items"]
    assert [item["session_id"] for item in items] == [managed_session.session_id]
    assert items[0]["external_user_name"] == "User A"

    detail = client.get(f"/api/v1/admin/conversations/{managed_session.session_id}", headers=headers)
    assert detail.status_code == 200
    detail_payload = detail.json()["data"]
    assert detail_payload["message_count"] == 2
    assert detail_payload["audit"]["platform_display_name"] == "Audit Hub"
    assert detail_payload["transcript"][0]["content"] == "hello"

    forbidden = client.get(f"/api/v1/admin/conversations/{unmanaged_session.session_id}", headers=headers)
    assert forbidden.status_code == 403


def test_platform_admin_runtime_list_hides_inactive_by_default(tmp_path, monkeypatch):
    initialize_isolated_runtime(tmp_path)

    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None
    platform_admin = store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="runtime-admin-001",
        full_name="Runtime Admin",
        email="runtime-admin@example.com",
    )

    from app.services.token_service import token_service

    platform_admin_token, _ = token_service.create_user_token(platform_admin.user_id, platform_admin.role)

    managed_platform = store_service.create_platform(
        platform_key="runtime-hub",
        display_name="Runtime Hub",
        host_type="embedded",
        description="runtime platform",
        owner_user_id=admin.user_id,
    )
    store_service.add_platform_admin(
        platform_id=managed_platform["platform_id"],
        user_id=platform_admin.user_id,
        assigned_by=admin.user_id,
    )
    unmanaged_platform = store_service.create_platform(
        platform_key="runtime-other",
        display_name="Runtime Other",
        host_type="embedded",
        description="other runtime platform",
        owner_user_id=admin.user_id,
    )

    managed_session = conversation_service.bootstrap_host_workbench(
        platform_key=managed_platform["platform_key"],
        external_user_id="runtime-user-a",
        external_user_name="Runtime User A",
        external_org_id="org-a",
        conversation_id=None,
        conversation_key="runtime-1",
        host_name="Runtime Host",
    )[0]
    managed_conversation = store_service.get_conversation_by_session(managed_session.session_id)
    assert managed_conversation is not None

    closed_session = conversation_service.bootstrap_host_workbench(
        platform_key=managed_platform["platform_key"],
        external_user_id="runtime-user-b",
        external_user_name="Runtime User B",
        external_org_id="org-a",
        conversation_id=None,
        conversation_key="runtime-2",
        host_name="Runtime Host",
    )[0]
    closed_conversation = store_service.get_conversation_by_session(closed_session.session_id)
    assert closed_conversation is not None

    other_session = conversation_service.bootstrap_host_workbench(
        platform_key=unmanaged_platform["platform_key"],
        external_user_id="runtime-user-c",
        external_user_name="Runtime User C",
        external_org_id="org-b",
        conversation_id=None,
        conversation_key="runtime-3",
        host_name="Other Runtime Host",
    )[0]
    other_conversation = store_service.get_conversation_by_session(other_session.session_id)
    assert other_conversation is not None

    now = datetime.now(timezone.utc).isoformat()
    store_service.upsert_workspace_runtime(
        workspace_id=managed_session.workspace_id,
        owner_session_id=managed_session.session_id,
        conversation_id=managed_conversation["conversation_id"],
        platform_id=managed_platform["platform_id"],
        owner_user_id=None,
        external_user_id="runtime-user-a",
        container_name="runtime-live",
        container_id="runtime-live-id",
        image=settings.sandbox_docker_image,
        status="running",
        generation=1,
        network_mode="bridge",
        created_at=now,
        updated_at=now,
        last_started_at=now,
        last_used_at=now,
        idle_expires_at=now,
        max_expires_at=now,
        destroyed_at=None,
        destroy_reason=None,
        restart_count=0,
        workspace_root="workspace-a",
        home_root="home-a",
        metadata={},
    )
    store_service.upsert_workspace_runtime(
        workspace_id=closed_session.workspace_id,
        owner_session_id=closed_session.session_id,
        conversation_id=closed_conversation["conversation_id"],
        platform_id=managed_platform["platform_id"],
        owner_user_id=None,
        external_user_id="runtime-user-b",
        container_name="runtime-closed",
        container_id="runtime-closed-id",
        image=settings.sandbox_docker_image,
        status="collected",
        generation=1,
        network_mode="bridge",
        created_at=now,
        updated_at=now,
        last_started_at=now,
        last_used_at=now,
        idle_expires_at=now,
        max_expires_at=now,
        destroyed_at=now,
        destroy_reason="admin_collected",
        restart_count=0,
        workspace_root="workspace-b",
        home_root="home-b",
        metadata={},
    )
    store_service.upsert_workspace_runtime(
        workspace_id=other_session.workspace_id,
        owner_session_id=other_session.session_id,
        conversation_id=other_conversation["conversation_id"],
        platform_id=unmanaged_platform["platform_id"],
        owner_user_id=None,
        external_user_id="runtime-user-c",
        container_name="runtime-other",
        container_id="runtime-other-id",
        image=settings.sandbox_docker_image,
        status="running",
        generation=1,
        network_mode="bridge",
        created_at=now,
        updated_at=now,
        last_started_at=now,
        last_used_at=now,
        idle_expires_at=now,
        max_expires_at=now,
        destroyed_at=None,
        destroy_reason=None,
        restart_count=0,
        workspace_root="workspace-c",
        home_root="home-c",
        metadata={},
    )

    async def fake_list_runtimes(*, refresh: bool = True):
        return store_service.list_workspace_runtimes()

    monkeypatch.setattr("app.api.routes.runtimes.workspace_runtime_service.list_runtimes", fake_list_runtimes)

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {platform_admin_token}"}

    listing = client.get("/api/v1/admin/runtimes", headers=headers)
    assert listing.status_code == 200
    assert [item["workspace_id"] for item in listing.json()["data"]] == [managed_session.workspace_id]

    all_items = client.get("/api/v1/admin/runtimes?include_inactive=true", headers=headers)
    assert all_items.status_code == 200
    assert {item["workspace_id"] for item in all_items.json()["data"]} == {
        managed_session.workspace_id,
        closed_session.workspace_id,
    }


def test_system_audit_overview_aggregates_host_platform_metrics(tmp_path):
    initialize_isolated_runtime(tmp_path)

    login = auth_service.login_with_password(
        settings.auth_system_admin_username,
        settings.auth_system_admin_password,
    )
    admin = store_service.get_user_by_username(settings.auth_system_admin_username)
    assert admin is not None

    platform = store_service.create_platform(
        platform_key="audit-overview-hub",
        display_name="Audit Overview Hub",
        host_type="embedded",
        description="system audit test platform",
        owner_user_id=admin.user_id,
    )
    secondary_admin = store_service.create_or_update_oauth_user(
        provider="corp-sso",
        provider_user_id="audit-overview-admin-001",
        full_name="Audit Overview Admin",
        email="audit-overview-admin@example.com",
    )
    store_service.add_platform_admin(
        platform_id=platform["platform_id"],
        user_id=secondary_admin.user_id,
        assigned_by=admin.user_id,
    )

    active_session, _ = conversation_service.bootstrap_host_workbench(
        platform_key=platform["platform_key"],
        external_user_id="tenant-user-a",
        external_user_name="Tenant User A",
        external_org_id="org-a",
        conversation_id=None,
        conversation_key="system-audit-a",
        host_name="Audit Overview Host",
    )
    active_session.messages = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
        {"role": "user", "content": "follow-up"},
    ]
    session_service.persist(active_session)
    store_service.touch_conversation(active_session.session_id, message_count=len(active_session.messages))
    active_conversation = store_service.get_conversation_by_session(active_session.session_id)
    assert active_conversation is not None

    closed_session, _ = conversation_service.bootstrap_host_workbench(
        platform_key=platform["platform_key"],
        external_user_id="tenant-user-b",
        external_user_name="Tenant User B",
        external_org_id="org-b",
        conversation_id=None,
        conversation_key="system-audit-b",
        host_name="Audit Overview Host",
    )
    closed_session.messages = [{"role": "user", "content": "runtime check"}]
    session_service.persist(closed_session)
    store_service.touch_conversation(closed_session.session_id, message_count=len(closed_session.messages))
    closed_conversation = store_service.get_conversation_by_session(closed_session.session_id)
    assert closed_conversation is not None

    now = datetime.now(timezone.utc).isoformat()
    store_service.upsert_workspace_runtime(
        workspace_id=active_session.workspace_id,
        owner_session_id=active_session.session_id,
        conversation_id=active_conversation["conversation_id"],
        platform_id=platform["platform_id"],
        owner_user_id=None,
        external_user_id="tenant-user-a",
        container_name="audit-overview-live",
        container_id="audit-overview-live-id",
        image=settings.sandbox_docker_image,
        status="running",
        generation=1,
        network_mode="bridge",
        created_at=now,
        updated_at=now,
        last_started_at=now,
        last_used_at=now,
        idle_expires_at=now,
        max_expires_at=now,
        destroyed_at=None,
        destroy_reason=None,
        restart_count=0,
        workspace_root="workspace-live",
        home_root="home-live",
        metadata={},
    )
    store_service.upsert_workspace_runtime(
        workspace_id=closed_session.workspace_id,
        owner_session_id=closed_session.session_id,
        conversation_id=closed_conversation["conversation_id"],
        platform_id=platform["platform_id"],
        owner_user_id=None,
        external_user_id="tenant-user-b",
        container_name="audit-overview-closed",
        container_id="audit-overview-closed-id",
        image=settings.sandbox_docker_image,
        status="collected",
        generation=1,
        network_mode="bridge",
        created_at=now,
        updated_at=now,
        last_started_at=now,
        last_used_at=now,
        idle_expires_at=now,
        max_expires_at=now,
        destroyed_at=now,
        destroy_reason="admin_collected",
        restart_count=0,
        workspace_root="workspace-closed",
        home_root="home-closed",
        metadata={},
    )
    store_service.create_platform_registration_request(
        applicant_user_id=secondary_admin.user_id,
        platform_key="future-audit-overview-hub",
        display_name="Future Audit Overview Hub",
        description="pending approval",
        justification="need another tenant surface",
    )

    client = TestClient(app)
    response = client.get(
        "/api/v1/admin/audit/overview",
        headers={"Authorization": f"Bearer {login.token}"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["platform_count"] == 1
    assert payload["platforms_with_traffic_count"] == 1
    assert payload["hosted_user_count"] == 2
    assert payload["conversation_count"] == 2
    assert payload["message_count"] == 4
    assert payload["active_runtime_count"] == 1
    assert payload["runtime_count"] == 2
    assert payload["platform_admin_assignment_count"] == 2
    assert payload["pending_registration_request_count"] == 1
    assert payload["platforms"][0]["display_name"] == "Audit Overview Hub"
    assert payload["platforms"][0]["hosted_user_count"] == 2
    assert payload["platforms"][0]["message_count"] == 4
