"""Release checks for a dedicated canary database. Never print environment values."""
import argparse
import os
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit


def validate_config(cfg, *, isolated):
    secrets = [cfg.auth_secret_key, cfg.capability_secret_encryption_key, cfg.auth_system_admin_password]
    if min(map(len, secrets)) < 24 or len(set(secrets)) != 3:
        raise ValueError("Use independent auth, encryption and bootstrap secrets of at least 24 characters")
    if cfg.app_env != "production" or not cfg.clustered or cfg.app_debug:
        raise ValueError("Expected production cluster settings")
    if not (cfg.runtime_provider_rpm and cfg.runtime_provider_tpm and cfg.llm_api_key and cfg.llm_model):
        raise ValueError("Set model credentials and nonzero RPM/TPM budgets")
    if cfg.runtime_provider_tpm < cfg.llm_max_tokens:
        raise ValueError("TPM budget cannot cover one model response")
    if not cfg.cors_origins or any(not v.startswith("https://") or "*" in v for v in cfg.cors_origins):
        raise ValueError("Use explicit HTTPS CORS origins")
    if isolated:
        if cfg.llm_base_url != "http://fixture:8000/v1" or cfg.llm_api_key != "isolated":
            raise ValueError("Isolated checks require the internal model fixture")
    elif (urlsplit(cfg.llm_base_url).scheme != "https" or not urlsplit(cfg.llm_base_url).hostname
          or not cfg.llm_ssl_verify or cfg.llm_api_key == "isolated"):
        raise ValueError("Use a verified HTTPS model endpoint")


def validate_capacity(members, limit, provider_slots):
    workers = [m["metrics"] for m in members if m["role"] == "worker"]
    if not workers:
        raise ValueError("No worker capacity")
    main = [w["main_slots"] for w in workers]
    model = [w["model_slots"] for w in workers]
    # 首档允许单节点。千路目标预留最大一台节点故障和 30% 执行余量。
    reserve = max(main) if limit >= 1000 else 0
    available = sum(main) - reserve
    if limit > available or (limit >= 1000 and limit * 10 > available * 7):
        raise ValueError("Insufficient worker capacity for requested stage")
    print(f"main_slots={sum(main)} concurrent_model_ceiling={min(provider_slots, sum(model))}")


def check(mode, limit):
    from app.cluster.database import schema, transaction
    from app.core.config import settings as cfg
    from app.services.runtime_guard import validate_cluster

    isolated = os.environ.get("ISOLATED_TEST") == "1"
    validate_cluster()
    validate_config(cfg, isolated=isolated)
    root = cfg.resolved_storage_root
    if not root.is_dir() or shutil.disk_usage(root).free < 1024**3:
        raise ValueError("Missing storage or less than 1 GiB free")
    with tempfile.TemporaryFile(dir=root):
        pass
    if mode == "worker" and not isolated:
        subprocess.run(["docker", "image", "inspect", cfg.sandbox_docker_image],
                       check=True, stdout=subprocess.DEVNULL, timeout=10)
    if mode != "bootstrap":
        schema()
    workers = int(os.environ["EXPECTED_WORKERS"])
    if workers < 1:
        raise ValueError("Expected at least one worker")
    required = (workers+2)*(cfg.runtime_db_pool_size+6) + cfg.runtime_admission_slots + 10
    with transaction() as tx:
        maximum, reserved, replica, privileged = tx.execute("""SELECT
            current_setting('max_connections')::int, current_setting('superuser_reserved_connections')::int,
            pg_is_in_recovery(), rolsuper FROM pg_roles WHERE rolname=current_user""").fetchone()
        if privileged or replica or required > maximum-reserved:
            raise ValueError(f"Require non-superuser on writable primary with {required} usable connections")
        if mode in {"preflight", "before-start"}:
            if tx.execute("SELECT max_inflight FROM runtime_rollout").fetchone()[0]:
                raise ValueError("Refusing to deploy with open admission")
        if mode == "preflight":
            from app.cluster import dispatch
            state = dispatch.stats()
            if state["max_inflight"] or state["expired"] or state["unresolved_effects"]:
                raise ValueError("Close admission and resolve pending issues before release")
            if any(state[key] for key in ("admitting", "queued", "leased", "executing")):
                raise ValueError("Drain outstanding work first")
            roles = [m["role"] for m in state["members"]]
            if roles.count("worker") != workers or roles.count("scheduler") != 1:
                raise ValueError("Unexpected live cluster membership")
            validate_capacity(state["members"], limit, cfg.runtime_provider_slots)
    print(f"OK {mode} workers={workers} db_budget={required} isolated={isolated}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["bootstrap", "worker", "before-start", "preflight"])
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    check(args.mode, args.limit)
