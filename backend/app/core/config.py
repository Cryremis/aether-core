# backend/app/core/config.py
from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """AetherCore 后端配置。"""

    app_name: str = "AetherCore Backend"
    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8100
    app_public_base_url: str = ""
    app_debug: bool = True

    cors_origins: list[str] = Field(default_factory=lambda: ["*"])

    llm_provider: str = "openai_compatible"
    llm_provider_name: str = "volcengine"
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    llm_model: str = "ep-20260214160206-k72dd"
    llm_api_key: str = ""
    llm_timeout_seconds: int = 180
    llm_max_tokens: int = 32000
    llm_temperature: float | None = None
    llm_frequency_penalty: float | None = None
    llm_presence_penalty: float | None = None
    llm_network_enabled: bool = True
    llm_network_allowed_domains: list[str] = Field(default_factory=list)
    llm_network_blocked_domains: list[str] = Field(default_factory=list)
    llm_network_max_search_results: int = 8
    llm_network_fetch_timeout_seconds: int = 30
    llm_network_fetch_max_bytes: int = 2 * 1024 * 1024
    llm_network_user_agent: str = "AetherCore/1.0"
    llm_ssl_verify: bool = True

    # models.dev 模型能力目录拉取（内网无法访问外网时置 false，走本地缓存/内置配置）
    models_fetch_enabled: bool = True
    llm_model_discovery_enabled: bool = True
    context_agent_budget_enabled: bool = False
    context_compaction_timeout_seconds: float = Field(default=120.0, gt=0)
    context_compaction_model_enabled: bool = True

    http_client_ssl_verify: bool = True
    mcp_allowed_private_hosts: str = ""

    auth_secret_key: str = "aethercore-dev-secret-key"
    auth_algorithm: str = "HS256"
    auth_access_token_expire_minutes: int = 60 * 24 * 7
    auth_embed_token_expire_minutes: int = 60 * 24
    auth_system_admin_username: str = "admin"
    auth_system_admin_password: str = "admin123456"
    auth_oauth_providers: str = ""
    auth_oauth_config_json: str = ""
    capability_secret_encryption_key: str = ""

    agent_max_turns: int = 32
    agent_max_runtime_seconds: int = 3600
    agent_max_stall_rounds: int = 5
    agent_max_continuations: int = Field(default=2, ge=0, le=16)
    agent_model_retry_attempts: int = Field(default=6, ge=0, le=16)
    agent_model_retry_window_seconds: int = Field(default=120, ge=1, le=1800)
    agent_waiting_input_timeout_seconds: int = Field(default=1800, ge=1)
    agent_waiting_input_sweep_interval_seconds: int = Field(default=60, ge=1)
    agent_event_prune_startup_delay_seconds: int = Field(default=0, ge=0, le=604800)
    agent_run_event_retention_seconds: int = Field(default=86400, ge=0, le=315360000)
    agent_event_batch_size: int = Field(default=32, ge=1, le=256)
    agent_subscriber_queue_bytes: int = Field(default=4194304, ge=65536, le=67108864)
    agent_event_prune_interval_seconds: float = Field(default=5, ge=0.1, le=3600)
    session_cache_entries: int = Field(default=256, ge=0, le=100000)
    session_cache_ttl_seconds: int = Field(default=900, ge=1)
    session_cache_bytes: int = Field(default=128 * 1024 * 1024, ge=0)
    runtime_role: Literal["standalone", "api", "worker", "scheduler"] = "standalone"
    runtime_postgres_dsn: str = Field(default="", repr=False)
    runtime_db_pool_size: int = Field(default=16, ge=4, le=256)
    runtime_lease_seconds: int = Field(default=60, ge=10, le=3600)
    runtime_claim_batch: int = Field(default=16, ge=1, le=64)
    runtime_startup_slots: int = Field(default=32, ge=1, le=4096)
    runtime_admission_slots: int = Field(default=8, ge=1, le=32)
    runtime_admission_batch: int = Field(default=32, ge=1, le=64)
    runtime_recovery_attempts: int = Field(default=2, ge=0, le=10)
    runtime_queue_capacity: int = Field(default=2048, ge=1)
    runtime_tenant_queue_capacity: int = Field(default=256, ge=1)
    runtime_queue_deadline_seconds: int = Field(default=120, ge=1)
    runtime_node_id: str = Field(default="", max_length=128)
    runtime_local_workers: int = Field(default=1, ge=1, le=128)
    runtime_failure_domain: str = Field(default="", max_length=128)
    runtime_sandbox_slots: int = Field(default=16, ge=1, le=1024)
    runtime_s3_bucket: str = ""
    runtime_s3_endpoint: str = ""
    runtime_provider_slots: int = Field(default=32, ge=0, le=2147483647)
    runtime_provider_rpm: int = Field(default=0, ge=0)
    runtime_provider_tpm: int = Field(default=0, ge=0)
    max_concurrent_agent_runs: int = Field(default=128, ge=1, le=4096)
    max_concurrent_llm_requests_per_provider: int = Field(default=32, ge=0, le=4096)
    llm_queue_timeout_seconds: float = Field(default=10, gt=0, le=300)
    host_tool_timeout_seconds: int = 120
    # 平台、工具名、请求方法及解析后的完整回调 URL 必须全部匹配。
    verified_read_only_host_tools: list[tuple[int, str, str, str]] = Field(default_factory=list)
    tool_timeout_max_seconds: int = Field(default=1800, ge=1)

    storage_root: Path = Path("storage")
    sessions_dir_name: str = "sessions"
    built_in_skills_dir: Path = Path("storage/built_in_skills")
    metadata_db_name: str = "aethercore.db"

    sandbox_executor: str = "docker"
    sandbox_fail_closed: bool = True
    sandbox_local_enabled: bool = False
    sandbox_shell: str = "bash"
    sandbox_command_timeout_seconds: int = 120
    sandbox_command_max_timeout_seconds: int = 0
    sandbox_cancel_grace_seconds: int = 2
    sandbox_force_kill_grace_seconds: int = 3
    sandbox_runtime_busy_wait_seconds: int = 8
    sandbox_output_char_limit: int = 12000
    sandbox_file_read_limit_bytes: int = 131072
    sandbox_allow_network: bool = True
    sandbox_env_whitelist: list[str] = Field(
        default_factory=lambda: ["PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC"]
    )
    sandbox_blocked_command_keywords: list[str] = Field(
        default_factory=lambda: [
            "curl ",
            "wget ",
            "invoke-webrequest",
            "irm ",
            "scp ",
            "ssh ",
            "ftp ",
            "telnet ",
            "docker ",
            "kubectl ",
            "shutdown",
            "restart-computer",
            "stop-computer",
            "format ",
            "format-volume",
            "mount ",
            "dism ",
        ]
    )
    sandbox_docker_command: str = "docker"
    sandbox_docker_image: str = "aethercore-sandbox:latest"
    sandbox_docker_workspace_mount: str = "/workspace"
    sandbox_docker_work_dir: str = "/workspace/work"
    sandbox_docker_skills_dir: str = "/workspace/skills"
    sandbox_docker_logs_dir: str = "/workspace/logs"
    sandbox_docker_home_dir: str = "/workspace/home"
    sandbox_docker_cache_dir: str = "/workspace/cache"
    sandbox_docker_user: str = "sandbox"
    sandbox_docker_network_mode: str = "bridge"
    sandbox_docker_auto_dns_from_host: bool = True
    sandbox_docker_dns_servers: list[str] = Field(default_factory=list)
    sandbox_proxy_enabled: bool = False
    sandbox_proxy_http: str = ""
    sandbox_proxy_https: str = ""
    sandbox_proxy_all: str = ""
    sandbox_proxy_no_proxy: str = ""
    sandbox_proxy_inherit_host_proxy: bool = True
    sandbox_docker_env_passthrough: list[str] = Field(
        default_factory=lambda: [
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "ALL_PROXY",
            "all_proxy",
            "PIP_INDEX_URL",
            "PIP_EXTRA_INDEX_URL",
            "PIP_TRUSTED_HOST",
        ]
    )
    sandbox_docker_memory: str = "1g"
    sandbox_docker_cpus: str = "1.0"
    sandbox_docker_pids_limit: int = 128
    sandbox_docker_read_only_rootfs: bool = False
    sandbox_docker_tmpfs: list[str] = Field(
        default_factory=lambda: [
            "/tmp:size=256m",
            "/var/tmp:size=64m",
        ]
    )
    sandbox_runtime_idle_ttl_seconds: int = 60 * 60 * 24
    sandbox_runtime_max_age_seconds: int = 60 * 60 * 24 * 7
    sandbox_runtime_gc_interval_seconds: int = 300

    # 定时任务调度。默认单进程内启用；关闭后只保留任务管理 API，不触发后台执行。
    scheduler_enabled: bool = True
    scheduler_tick_seconds: float = Field(default=5.0, ge=0.1, le=60)
    scheduler_workers: int = Field(default=4, ge=1, le=64)
    scheduler_lease_seconds: int = Field(default=120, ge=15, le=3600)
    schedule_max_per_owner: int = Field(default=50, ge=1, le=10_000)
    schedule_min_interval_seconds: int = Field(default=60, ge=60, le=86_400)

    manage_backend_port: int = 8100
    manage_frontend_port: int = 5178
    manage_frontend_public_base_url: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @cached_property
    def backend_root(self) -> Path:
        return Path(__file__).resolve().parents[2]

    @property
    def local_model_slots(self) -> int:
        # 0 继承进程连接池上限，不额外限制单个上游。
        return min(self.max_concurrent_llm_requests_per_provider or self.max_concurrent_agent_runs,
                   self.max_concurrent_agent_runs)

    @property
    def main_run_slots(self) -> int:
        capacity = self.max_concurrent_agent_runs
        return capacity - max(1, capacity // 8) if capacity > 1 else 1

    @property
    def clustered(self) -> bool:
        return self.runtime_role != "standalone"

    @cached_property
    def project_root(self) -> Path:
        return self.backend_root.parent

    @property
    def resolved_storage_root(self) -> Path:
        if self.storage_root.is_absolute():
            return self.storage_root
        # 存储根目录固定落在 backend/storage，避免受启动 cwd 影响读到项目根目录下的另一套运行态数据。
        return self.backend_root / self.storage_root

    @property
    def sessions_root(self) -> Path:
        return self.resolved_storage_root / self.sessions_dir_name

    @property
    def metadata_db_path(self) -> Path:
        return self.resolved_storage_root / self.metadata_db_name

    @property
    def platform_baselines_root(self) -> Path:
        return self.resolved_storage_root / "platform_baselines"

    @property
    def resolved_app_public_base_url(self) -> str:
        configured = self.app_public_base_url.strip()
        if configured:
            return configured.rstrip("/")
        host = self.app_host.strip()
        if not host or host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        return f"http://{host}:{self.app_port}"

    @property
    def resolved_manage_frontend_public_base_url(self) -> str:
        configured = self.manage_frontend_public_base_url.strip()
        if configured:
            return configured.rstrip("/")
        if self.app_public_base_url.strip():
            return self.resolved_app_public_base_url
        host = self.app_host.strip()
        if not host or host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        return f"http://{host}:{self.manage_frontend_port}"


settings = Settings()
