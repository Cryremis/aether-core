"""Independent, read-only sources. Copying creates a new file in this session only."""
from contextlib import ExitStack, contextmanager
import hashlib
import os
import re
import stat

from app.core.config import settings
from app.services.personal_memory import Unavailable
from app.services.store import store_service

MAX_BYTES = 8 * 1024 * 1024


def workspace(row):
    wid = row.get("workspace_id")
    if not wid or not re.fullmatch(r"ws_[a-zA-Z0-9_-]+", wid):
        return None
    data = store_service.get_workspace(wid)
    if not data or data["status"] != "active" or data["owner_session_id"] != row["session_id"]:
        return None
    return settings.sessions_root / "workspaces" / wid / "sandbox"


def roots(row, personal, disabled, kinds):
    base = workspace(row)
    if base:
        yield "file", "work", base / "work"
        if not disabled:
            yield "skill", "workspace", base / "skills"
            key = hashlib.sha256(row["session_id"].encode()).hexdigest()[:32]
            yield "skill", "session", base / "skills" / ".sessions" / key
    if disabled or "skill" not in kinds:
        return
    from app.services.market_skill_workspace import market_skill_workspace as market
    owners = []
    if base:
        owners.append(("session", row["workspace_id"]))
    if personal and row["platform_id"]:
        owners.append(("platform", str(row["platform_id"])))
    if personal:
        uid = row["owner_user_id"]
        external = row["external_user_id"] or ""
        if uid or re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", external) and not row["external_org_id"]:
            identity = f"user_{uid}" if uid else f"embed_{row['platform_id']}_{external}"
            yield "skill", "personal", settings.resolved_storage_root / "users" / identity / "skills"
            owners.append(("user", market.principal(row)))
    for scope, owner in owners:
        for view in market._views(market.installations(scope, owner)):
            yield "skill", f"market/{view.alias}/{view.version}", market._lower(view)


def safe_name(name):
    return bool(name and not name.endswith((" ", ".")) and name[0] != "."
                and not any(ord(c) < 32 for c in name)
                and not re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.I) and not any(c in name for c in "/\\:\0")
                and not name.lower().endswith((".pem", ".key", ".p12", ".pfx", ".env"))
                and name.casefold() not in {"id_rsa", "id_ed25519", "credentials", "node_modules", "__pycache__"})


@contextmanager
def parent_handle(path):
    root = settings.resolved_storage_root.absolute()
    if not path.absolute().is_relative_to(root) or ".." in path.parts or path.resolve() != path.absolute():
        raise Unavailable("NOT_AVAILABLE")
    if os.name == "nt":
        yield None
        return
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(root, flags)
        stack.callback(os.close, fd)
        for name in path.relative_to(root).parts:
            fd = os.open(name, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def read_file(path, market=False):
    with parent_handle(path.parent) as fd:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        if path.is_symlink() or path.resolve() != path.absolute():
            raise Unavailable("NOT_AVAILABLE")
        with os.fdopen(os.open(path if fd is None else path.name, flags, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_nlink != 1 and not market):
                raise Unavailable("NOT_AVAILABLE")
            if info.st_size > MAX_BYTES:
                raise Unavailable("CONTENT_UNAVAILABLE")
            data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise Unavailable("CONTENT_UNAVAILABLE")
            return data


def inventory(root, issues):
    if not root.exists():
        return
    todo = [root]
    scanned = 0
    while todo:
        folder = todo.pop()
        try:
            with parent_handle(folder) as fd:
                names = sorted(os.listdir(folder if fd is None else fd))
            for name in names:
                if not safe_name(name):
                    continue
                scanned += 1
                if scanned > 2000:
                    issues.add("FILE_SCAN_LIMIT")
                    return
                path = folder / name
                if path.is_symlink() or path.resolve() != path.absolute():
                    continue
                if path.is_dir():
                    todo.append(path)
                elif path.is_file():
                    yield path
        except (OSError, Unavailable):
            issues.add("FILE_UNAVAILABLE")


def copy_into(row, name, data):
    base = workspace(row)
    if not base or not safe_name(name):
        raise Unavailable("INVALID_DESTINATION")
    target = base / "work"
    with parent_handle(target) as fd:
        flags = os.O_WRONLY | os.O_EXCL | os.O_CREAT | getattr(os, "O_BINARY", 0)
        try:
            handle = os.open(target / name if fd is None else name, flags, 0o664, dir_fd=fd)
        except FileExistsError:
            raise Unavailable("DESTINATION_EXISTS") from None
        with os.fdopen(handle, "wb") as output:
            output.write(data)
    return {"path": f"work/{name}", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
