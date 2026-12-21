"""Immutable user work files at branch boundaries, outside the sandbox."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

from app.core.config import settings


def _objects(session):
    return settings.sessions_root / "session-state" / session.session_id / "versions"


def _store(root, stream):
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as output:
        temp = Path(output.name)
        try:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
            output.close()
            key = digest.hexdigest()
            if not (root / key).exists():
                os.replace(temp, root / key)
            return key
        finally:
            output.close()
            temp.unlink(missing_ok=True)


def capture(session):
    root = _objects(session)
    base = session.workspace.work_dir
    index = root / "index"
    prior = json.loads(index.read_bytes()) if index.exists() else {}
    updated = {}
    entries = []

    def propagate(error):
        raise error

    if base.is_symlink() or base.resolve() != session.workspace.root.resolve() / "work":
        raise ValueError("工作目录不是独立的普通目录")
    paths = []
    for parent, directories, files in os.walk(base, onerror=propagate, followlinks=False):
        paths.extend(Path(parent) / entry for entry in [*directories, *files])
    for path in sorted(paths):
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("工作区包含链接，无法安全快照")
        if not path.resolve().is_relative_to(base):
            raise ValueError("工作区路径在快照期间变化")
        name = path.relative_to(base).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries.append([name, None, info.st_mode & 0o777, info.st_uid, info.st_gid])
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("工作区包含特殊文件")
        signature = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        cached = prior.get(name)
        if cached and cached[0] == signature and (root / cached[1]).is_file() and os.name == "posix":
            updated[name] = cached
            entries.append([name, cached[1], info.st_mode & 0o777, info.st_uid, info.st_gid])
            continue
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not os.path.samestat(info, before) or not path.resolve().is_relative_to(base.resolve()):
                raise ValueError("文件在快照期间变化")
            key = _store(root, stream)
            after = os.fstat(stream.fileno())
            if ((before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                    or not os.path.samestat(after, path.lstat())):
                raise ValueError("文件在快照期间变化")
        updated[name] = [signature, key]
        entries.append([name, key, info.st_mode & 0o777, info.st_uid, info.st_gid])
    version = _store(root, io.BytesIO(json.dumps(entries, separators=(",", ":")).encode()))
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(json.dumps(updated, separators=(",", ":")).encode())
            output.close()
            os.replace(temp, index)
        finally:
            output.close()
            temp.unlink(missing_ok=True)
    return version


def branch(source, target, messages):
    # 共享不可变对象的磁盘块，写入沙箱时必须复制，禁止沙箱修改源对象。
    src, dst = _objects(source), _objects(target)
    dst.mkdir(parents=True, exist_ok=True)

    def inherit(key):
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("文件版本无效")
        obj = dst / key
        if not obj.exists():
            os.link(src / key, obj)
        return obj

    base = target.workspace.work_dir.resolve()
    permissions = []
    head = messages[-1].get("work_version")
    for version in {m["work_version"] for m in messages if m.get("work_version")}:
        for name, key, mode, uid, gid in json.loads(inherit(version).read_bytes()):
            blob = inherit(key) if key else None
            if version != head:
                continue
            path = base / name
            if not path.resolve().is_relative_to(base) or path.is_symlink():
                raise ValueError("文件版本路径无效")
            if blob:
                path.parent.mkdir(parents=True, exist_ok=True)
                with blob.open("rb") as inp, path.open("xb") as out:
                    shutil.copyfileobj(inp, out)
            else:
                path.mkdir(parents=True, exist_ok=True)
            permissions.append((path, mode, uid, gid))
    # 先写完子项，再恢复只读目录的属主和权限。
    for path, mode, uid, gid in reversed(permissions):
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(path, uid, gid)
        path.chmod(mode & 0o777)
