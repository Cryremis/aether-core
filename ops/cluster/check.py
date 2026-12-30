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
    if not (cfg.llm_api_key and cfg.llm_model):
        raise ValueError("Set model credentials and model name")
    if 0 < cfg.runtime_provider_tpm < cfg.llm_max_tokens:
        raise ValueError("TPM budget cannot cover one model response")
    if not cfg.cors_origins or any(not v.startswith("https://") or "*" in v for v in cfg.cors_origins):
        raise ValueError("Use explicit HTTPS CORS origins")
    if isolated:
        if cfg.llm_base_url != "http://fixture:8000/v1" or cfg.llm_api_key != "isolated":
            raise ValueError("Isolated checks require the internal model fixture")
    elif (urlsplit(cfg.llm_base_url).scheme != "https" or not urlsplit(cfg.llm_base_url).hostname
          or not cfg.llm_ssl_verify or cfg.llm_api_key == "isolated"):
        raise ValueError("Use a verified HTTPS model endpoint")


def validate_capacity(members, limit, provider_slots, min_model_slots=0, policy="redundant"):
    if policy not in {"redundant", "capacity"}:
        raise ValueError("Unknown CAPACITY_POLICY")
    redundant = limit >= 1000 and policy == "redundant"
    workers = [m["metrics"] for m in members if m["role"] == "worker"]
    if not workers:
        raise ValueError("No worker capacity")
    # Count all workers that fail together as one unit. Never infer host independence from worker IDs.
    domains = {}
    for worker in workers:
        domain = worker.get("failure_domain", "").strip()
        if redundant and not domain:
            raise ValueError("Declare FAILURE_DOMAIN on every worker for the 1000-run stage")
        slots = domains.setdefault(domain, [0, 0])
        slots[0] += worker["main_slots"]
        slots[1] += worker["model_slots"]
    main, model = zip(*domains.values())
    reserve = max(main) if redundant else 0
    available = sum(main) - reserve
    if limit > available or (limit >= 1000 and limit * 10 > available * 7):
        raise ValueError("Insufficient worker capacity for requested stage")
    # 单一上游的并发上限同时受全局配额和各进程槽位限制。
    provider_slots = provider_slots or sum(model)
    model_ceiling = min(provider_slots, sum(model))
    model_available = min(provider_slots, sum(model) - (max(model) if redundant else 0))
    if not 0 <= min_model_slots <= limit:
        raise ValueError("Model target must be between zero and the run limit")
    if min_model_slots > model_available:
        raise ValueError(f"Require {min_model_slots} model slots, only {model_available} available after reserve")
    print(f"capacity_policy={policy} main_slots={sum(main)} concurrent_model_ceiling={model_ceiling} "
          f"model_slots_after_reserve={model_available} min_model_slots={min_model_slots}")


def audit_storage(root):
    """Run in the API container as the application user. Never change ownership or follow links."""
    failures = checked = 0

    def inaccessible(_):
        nonlocal failures
        failures += 1

    for directory, dirs, files in os.walk(root, onerror=inaccessible, followlinks=False):
        checked += 1
        if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
            failures += 1
        for name in files:
            path = os.path.join(directory, name)
            if os.path.islink(path):
                continue
            checked += 1
            if not os.access(path, os.R_OK):
                failures += 1
    print(f"storage_checked={checked} inaccessible={failures}")
    if failures:
        raise ValueError("Check migrated storage ownership and permissions before opening admission")


def check(mode, limit, min_model_slots=0):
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
    if mode == "storage-audit":
        audit_storage(root)
        return
    if mode == "worker" and not isolated:
        subprocess.run(["docker", "image", "inspect", cfg.sandbox_docker_image],
                       check=True, stdout=subprocess.DEVNULL, timeout=10)
    if mode != "bootstrap":
        schema()
    workers = int(os.environ["EXPECTED_WORKERS"])
    policy = os.getenv("CAPACITY_POLICY", "redundant")
    if policy not in {"redundant", "capacity"}:
        raise ValueError("Expected CAPACITY_POLICY=redundant or capacity")
    if cfg.runtime_local_workers > workers:
        raise ValueError("LOCAL_WORKERS exceeds EXPECTED_WORKERS")
    if mode == "worker" and cfg.runtime_local_workers > 1:
        if not cfg.runtime_failure_domain.strip() or len(cfg.runtime_node_id) > 124:
            raise ValueError("Local replicas need FAILURE_DOMAIN and a NODE_ID of at most 124 characters")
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
            if tx.execute("""SELECT EXISTS (SELECT FROM shell_jobs WHERE state IN ('starting','running'))
                    OR EXISTS (SELECT FROM tool_resource_leases WHERE expires>extract(epoch FROM clock_timestamp()))""").fetchone()[0]:
                raise ValueError("Drain shell jobs and tool leases before release")
        if mode in {"preflight", "resize"}:
            from app.cluster import dispatch
            state = dispatch.stats()
            if state["expired"] or state["unresolved_effects"]:
                raise ValueError("Resolve lease or tool issues before release")
            if mode == "resize" and not state["max_inflight"]:
                raise ValueError("Use open for closed admission")
            if mode == "preflight" and any(state[key] for key in (
                    "max_inflight", "admitting", "queued", "leased", "executing")):
                raise ValueError("Drain outstanding work first")
            roles = [m["role"] for m in state["members"]]
            if roles.count("worker") != workers or roles.count("scheduler") != 1:
                raise ValueError("Unexpected live cluster membership")
            validate_capacity(state["members"], limit, cfg.runtime_provider_slots, min_model_slots, policy)
    print(f"OK {mode} workers={workers} db_budget={required} isolated={isolated}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["bootstrap", "worker", "before-start", "preflight", "resize", "storage-audit"])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--min-model-slots", type=int, default=0)
    args = parser.parse_args()
    check(args.mode, args.limit, args.min_model_slots)
