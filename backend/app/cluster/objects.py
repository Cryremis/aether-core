"""与在线工作目录解耦的不可变产物归档。上传成功且源版本未变时才发布清单。"""
from __future__ import annotations

import hashlib
import os
import tempfile
from functools import lru_cache
from pathlib import Path

from app.cluster.database import transaction
from app.core.config import settings


@lru_cache(maxsize=1)
def _client(endpoint):
    import boto3
    from botocore.config import Config

    return boto3.client("s3", endpoint_url=endpoint or None,
                        config=Config(connect_timeout=5, read_timeout=60, retries={"max_attempts": 3}))


def _version(stat):
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def archive(workspace_id: str, root: Path, path: Path):
    if not settings.runtime_s3_bucket:
        return
    relative = path.resolve(strict=True).relative_to(root.resolve(strict=True)).as_posix()
    if path.is_symlink() or not path.is_file():
        raise ValueError("Only regular workspace files can be archived")
    with path.open("rb") as stream, tempfile.TemporaryFile() as snapshot:
        version = _version(os.fstat(stream.fileno()))
        digest = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            snapshot.write(chunk)
        checksum = digest.hexdigest()
        prefix = hashlib.sha256(workspace_id.encode()).hexdigest()
        key = f"artifacts/v1/{prefix}/{checksum}"
        snapshot.seek(0)
        _client(settings.runtime_s3_endpoint).upload_fileobj(snapshot, settings.runtime_s3_bucket, key)
    with transaction() as tx:
        tx.lock(f"artifact:{workspace_id}:{relative}")
        if _version(path.stat()) != version:
            raise RuntimeError("Artifact changed while archiving")
        tx.execute("""INSERT INTO artifact_objects VALUES(?,?,?,?,?)
            ON CONFLICT(workspace_id,path) DO UPDATE SET object_key=excluded.object_key,
                digest=excluded.digest,size_bytes=excluded.size_bytes""",
            (workspace_id, relative, key, checksum, version[-1]))


def restore(workspace_id: str, relative: str, destination: Path):
    """运维恢复到新文件，不覆盖在线目录或复活已删除的用户文件。"""
    with transaction() as tx:
        row = tx.execute("SELECT * FROM artifact_objects WHERE workspace_id=? AND path=?",
                         (workspace_id, relative)).fetchone()
    if not row:
        raise FileNotFoundError(relative)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "download"
        _client(settings.runtime_s3_endpoint).download_file(settings.runtime_s3_bucket, row["object_key"], str(staged))
        with staged.open("rb") as stream:
            if staged.stat().st_size != row["size_bytes"] or hashlib.file_digest(stream, "sha256").hexdigest() != row["digest"]:
                raise RuntimeError("Artifact checksum mismatch")
        os.link(staged, destination)
