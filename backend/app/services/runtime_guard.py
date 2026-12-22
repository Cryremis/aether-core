"""在初始化之前拒绝会误伤现有运行的部署方式。"""
import os
from pathlib import Path

from app.core.config import settings


def standalone_lock(database: Path):
    path = database.with_name(database.name + ".owner")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            if not path.stat().st_size:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        handle.close()
        raise RuntimeError("Cannot acquire standalone database ownership. Run only one API per SQLite file.") from exc


def validate_cluster():
    if not settings.runtime_postgres_dsn:
        raise RuntimeError("RUNTIME_POSTGRES_DSN is required in cluster mode")
    if not settings.auth_secret_key or settings.auth_secret_key == "aethercore-dev-secret-key":
        raise RuntimeError("Configure a shared AUTH_SECRET_KEY for the cluster")
    if not settings.capability_secret_encryption_key:
        raise RuntimeError("Configure a shared CAPABILITY_SECRET_ENCRYPTION_KEY for the cluster")
    if settings.app_debug:
        raise RuntimeError("Set APP_DEBUG=false in cluster mode")
    if settings.runtime_role == "worker" and (not settings.runtime_node_id.strip()
            or settings.sandbox_executor != "docker" or not settings.sandbox_fail_closed
            or settings.sandbox_local_enabled):
        raise RuntimeError("Set RUNTIME_NODE_ID and use fail-closed Docker execution")
