"""Market skill references and workspace-local writable views on the Docker host."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.core.config import settings
from app.services.shared_skill_service import shared_skill_service
from app.services.skill_loader import SkillValidationError, skill_loader
from app.services.skill_package import unpack_package
from app.services.store import store_service


_HEX = re.compile(r"[0-9a-f]{64}")
_ALIAS = re.compile(r"[a-z0-9][a-z0-9_-]{0,95}")


@dataclass(frozen=True)
class SkillView:
    alias: str
    name: str
    package_id: str
    directory: str
    scope: str
    entry_id: str
    version: str

    @property
    def logical(self) -> str:
        return f"{settings.sandbox_docker_skills_dir.rstrip('/')}/{self.alias}"


class MarketSkillWorkspace:
    def __init__(self):
        self._lease_lock = threading.RLock()
        self._leases: dict[str, tuple[int, list[SkillView]]] = {}
        self._verified_hosts: set[tuple[Path, str, str]] = set()

    def root(self) -> Path:
        return settings.resolved_storage_root / "market_skill_workspace"

    @staticmethod
    def principal(identity: dict) -> str | None:
        user_id = identity.get("user_id", identity.get("owner_user_id"))
        if user_id is not None:
            return f"user:{user_id}"
        if identity.get("platform_id") is not None and identity.get("external_user_id"):
            return f"embed:{identity['platform_id']}:{identity['external_user_id']}"
        return None

    def _prepare_package(self, artifact: Path) -> tuple[str, list[dict]]:
        with artifact.open("rb") as handle:
            package_id = hashlib.file_digest(handle, "sha256").hexdigest()
        registry = self.root() / "packages"
        target = registry / package_id
        with shared_skill_service._store_lock():
            if not target.exists():
                registry.mkdir(parents=True, mode=0o700, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=".stage-", dir=registry) as temporary:
                    stage = Path(temporary) / "package"
                    lower = stage / "lower"
                    lower.mkdir(parents=True)
                    raw = artifact.read_bytes()
                    if hashlib.sha256(raw).hexdigest() != package_id:
                        raise RuntimeError("技能制品在安装期间发生变化，请重试。")
                    skills = []
                    directories = unpack_package(lower, artifact.name, raw)
                    for index, directory in enumerate(directories):
                        definition = skill_loader.load_file(directory / "SKILL.md", "market")
                        if definition is None:
                            raise RuntimeError("技能缺少可读的 SKILL.md。")
                        slug = re.sub(r"[^a-z0-9_-]", "-", definition["name"].lower()).strip("-_") or "skill"
                        skills.append({"name": definition["name"], "slug": slug[:45], "directory": str(index)})
                        # Package data may be written through a merged view only. The backing
                        # directory is private to the host service and is never bound into a sandbox.
                        for path in directory.rglob("*"):
                            path.chmod(0o777 if path.is_dir() else (0o777 if path.stat().st_mode & 0o111 else 0o666))
                        directory.chmod(0o777)
                    # The source directories can be named "0", "1", etc. Move only after
                    # discovery, through a separate directory to avoid alias collisions.
                    backing = stage / "backing"
                    backing.mkdir()
                    for index, directory in enumerate(directories):
                        destination = backing / str(index)
                        destination.mkdir(mode=0o777)
                        destination.chmod(0o777)
                        # A package may provide SKILL.md at its root or have
                        # nested skill directories. Keep each skill's files
                        # attached to its closest discovered SKILL.md.
                        nested = {candidate for candidate in directories if candidate != directory and candidate.is_relative_to(directory)}
                        for source in directory.rglob("*"):
                            if any(source.is_relative_to(parent) for parent in nested):
                                continue
                            target_file = destination / source.relative_to(directory)
                            if source.is_dir():
                                target_file.mkdir(parents=True, exist_ok=True)
                                target_file.chmod(0o777)
                            else:
                                target_file.parent.mkdir(parents=True, exist_ok=True)
                                self._bind_blob(source, target_file)
                    size = sum(path.stat().st_size for path in backing.rglob("*") if path.is_file())
                    (stage / "size").write_text(str(size), encoding="ascii")
                    (stage / "skills.json").write_text(json.dumps(skills, ensure_ascii=False), encoding="utf-8")
                    shutil.rmtree(lower)
                    stage.rename(target)
            skills = json.loads((target / "skills.json").read_text(encoding="utf-8"))
            os.utime(target, None)
        return package_id, skills

    def _bind_blob(self, source: Path, target: Path, *, root: Path | None = None) -> None:
        # Lower trees are private host data. Their leaf modes must allow
        # sandbox writes through OverlayFS without ever writing this inode.
        blobs = self.root() / "blobs"
        blobs.mkdir(mode=0o700, exist_ok=True)
        with ExitStack() as stack:
            stream = stack.enter_context(self._open_file(source, root))
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > 50 * 1024 * 1024:
                raise ValueError("共享技能只支持不超过 50 MiB 的普通文件。")
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            executable = bool(before.st_mode & 0o111)
            blob = blobs / (digest + ("-x" if executable else "-f"))
            if not blob.exists():
                stream.seek(0)
                with tempfile.NamedTemporaryFile(dir=blobs, prefix=".stage-", delete=False) as output:
                    temporary = Path(output.name)
                    stack.callback(temporary.unlink, missing_ok=True)
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
                    output.flush()
                    with temporary.open("rb") as verify:
                        if hashlib.file_digest(verify, "sha256").hexdigest() != digest:
                            raise ValueError("保存期间技能文件发生变化，请重试。")
                    temporary.chmod(0o777 if executable else 0o666)
                    os.link(temporary, blob)
            os.link(blob, target)

    @staticmethod
    @contextmanager
    def _open_file(source: Path, root: Path | None):
        with ExitStack() as stack:
            flags = getattr(os, "O_NOFOLLOW", 0) | os.O_RDONLY | getattr(os, "O_BINARY", 0)
            parent_fd = None
            filename = source
            if root is not None:
                parts = source.relative_to(root).parts
                if not parts or ".." in parts:
                    raise FileNotFoundError("目标文件不存在。")
                parent_fd = os.open(root, flags | os.O_DIRECTORY)
                stack.callback(os.close, parent_fd)
                for folder in parts[:-1]:
                    parent_fd = os.open(folder, flags | os.O_DIRECTORY, dir_fd=parent_fd)
                    stack.callback(os.close, parent_fd)
                filename = parts[-1]
            fd = os.open(filename, flags | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
            stream = stack.enter_context(os.fdopen(fd, "rb"))
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise FileNotFoundError("目标不是普通文件。")
            yield stream

    def read(self, workspace, target: Path, limit: int = -1) -> bytes | None:
        if not target.is_relative_to(self._workspace_root(workspace.workspace_id)):
            return None
        for view in self.views(workspace):
            # Reject a path from a pre-reset generation or a revoked reference.
            root = self._slot(workspace.workspace_id, view) / "merged"
            if target.is_relative_to(root):
                try:
                    with self._open_file(target, root) as stream:
                        return stream.read(limit)
                except OSError as exc:
                    raise FileNotFoundError("共享技能文件不可读。") from exc
        raise FileNotFoundError("共享技能文件不可读，请刷新后重试。")

    def save_personal(self, workspace, principal: str, entry_id: str) -> dict:
        """Freeze current workspace edits as a private reference with shared file blobs."""
        views = [view for view in self.views(workspace) if view.entry_id == entry_id and view.scope != "platform"]
        if not views:
            raise FileNotFoundError("工作区没有可保存的市场技能。")
        source_row = next((row for row in self.installations(
            views[0].scope, principal if views[0].scope == "user" else workspace.workspace_id,
        ) if row["entry_id"] == entry_id and row["package_id"] == views[0].package_id), None)
        if source_row is None:
            raise ValueError("技能版本已变化，请在下一轮重试。")
        mounted = [(view, self.mount(workspace, view)) for view in views]
        registry = self.root() / "packages"
        package_id = hashlib.sha256(os.urandom(32)).hexdigest()
        with shared_skill_service._store_lock():
            with tempfile.TemporaryDirectory(prefix=".personal-", dir=registry) as temporary:
                stage = Path(temporary) / "package"
                backing = stage / "backing"
                backing.mkdir(parents=True)
                size, count = 0, 0
                for view, root in mounted:
                    target = backing / view.directory
                    target.mkdir(mode=0o777)
                    target.chmod(0o777)
                    if self._definition(view, root) is None:
                        raise ValueError("请先修好或恢复 SKILL.md。")
                    for source in root.rglob("*"):
                        info = source.lstat()
                        if source.is_symlink():
                            raise ValueError("请先移除技能中的符号链接，再保存个人版本。")
                        destination = target / source.relative_to(root)
                        if stat.S_ISDIR(info.st_mode):
                            destination.mkdir(parents=True, exist_ok=True)
                            destination.chmod(0o777)
                            continue
                        count += 1
                        size += info.st_size
                        if count > 1000 or size > 50 * 1024 * 1024:
                            raise ValueError("个人技能最多保存 1000 个文件、50 MiB。")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        self._bind_blob(source, destination, root=root)
                (stage / "size").write_text(str(size), encoding="ascii")
                (stage / "skills.json").write_text(source_row["skills_json"], encoding="utf-8")
                stage.rename(registry / package_id)
            with store_service._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                active = conn.execute("SELECT package_id FROM market_skill_references WHERE scope=? AND owner=? AND entry_id=?",
                                      (views[0].scope, workspace.workspace_id if views[0].scope == "session" else principal, entry_id)).fetchone()
                if not active or active["package_id"] != views[0].package_id:
                    raise ValueError("技能版本已变化，请重试。")
                conn.execute("""INSERT INTO market_skill_references(scope,owner,entry_id,version,package_id,skills_json)
                    VALUES('user',?,?,?,?,?) ON CONFLICT(scope,owner,entry_id) DO UPDATE SET
                    package_id=excluded.package_id,version=excluded.version,skills_json=excluded.skills_json""",
                    (principal, entry_id, source_row["version"], package_id, source_row["skills_json"]))
                conn.execute("UPDATE market_skill_references SET customized=1 WHERE scope='user' AND owner=? AND entry_id=?",
                             (principal, entry_id))
        return {"version": source_row["version"], "paths": [view.logical for view in views]}

    def package_size(self, package_id: str) -> int:
        if not _HEX.fullmatch(package_id):
            raise ValueError("共享技能包标识无效。")
        return int((self.root() / "packages" / package_id / "size").read_text(encoding="ascii"))

    def _require_host(self) -> None:
        if os.name != "posix" or not Path("/proc/self/mountinfo").is_file() or settings.sandbox_executor != "docker":
            raise RuntimeError("共享技能写入需要配置了 OverlayFS 的 Linux Docker 宿主。")

    def install(self, item: dict, *, scope: str, owner: str, workspace=None, actor: str | None = None) -> dict:
        self._require_host()
        package_id, skills = self._prepare_package(Path(item["artifact_path"]))
        previous = self.installations(scope, owner, include_paused=True)
        replacement = next((row for row in previous if row["entry_id"] == item["entry_id"]), None)
        if replacement and replacement["customized"] and replacement["package_id"] != package_id:
            raise ValueError("已保存个人版本，市场安装不会覆盖它。请先移除个人安装引用，再安装市场版本。")
        if replacement and replacement["version"] != item["version"]:
            self._guard_upgrade(replacement, owner)
        row = {**item, "scope": scope, "package_id": package_id, "skills_json": json.dumps(skills, ensure_ascii=False)}
        views = self._views([row])
        self.probe(views[0])
        if workspace is not None:
            self._check_aliases(workspace, views)
            for view in views:
                self.mount(workspace, view)
        with store_service._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT status FROM extension_entries WHERE entry_id=? AND platform_id IS ?",
                                  (item["entry_id"], item["platform_id"])).fetchone()
            if active is None or active["status"] != "active":
                raise ValueError("技能已下架，无法安装。")
            current = conn.execute("SELECT version,package_id FROM market_skill_references WHERE scope=? AND owner=? AND entry_id=?",
                                   (scope, owner, item["entry_id"])).fetchone()
            if (tuple(current) if current else None) != (
                (replacement["version"], replacement["package_id"]) if replacement else None
            ):
                raise ValueError("技能安装已变化，请刷新后重试。")
            conn.execute("""INSERT INTO market_skill_references
                (scope,owner,entry_id,version,package_id,skills_json) VALUES(?,?,?,?,?,?)
                ON CONFLICT(scope,owner,entry_id) DO UPDATE SET version=excluded.version,
                    package_id=excluded.package_id,skills_json=excluded.skills_json,paused=0""",
                (scope, owner, item["entry_id"], item["version"], package_id, row["skills_json"]))
            conn.execute("UPDATE extension_entries SET usage_count=usage_count+1 WHERE entry_id=?", (item["entry_id"],))
            if scope == "platform":
                conn.execute("""INSERT INTO extension_audit_events(entry_id,actor,action,revision,detail_json,created_at)
                    VALUES(?,?,'preset',?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
                    (item["entry_id"], actor or owner, item["revision"],
                     json.dumps({"platform_id": owner, "version": item["version"]})))
        if workspace is not None:
            with self._lease_lock:
                lease = self._leases.get(workspace.workspace_id)
                if lease:
                    previous_by_alias = {view.alias: view for view in lease[1]}
                    updated = {alias: view for alias, view in previous_by_alias.items()
                               if (view.entry_id, view.scope) != (item["entry_id"], scope)}
                    for view in views:
                        if updated.get(view.alias) is None or updated[view.alias].scope != "platform":
                            updated[view.alias] = view
                    self._leases[workspace.workspace_id] = (lease[0], sorted(updated.values(), key=lambda view: view.alias))
        return {"entry_id": item["entry_id"], "kind": "skill", "scope": scope, "version": item["version"],
                "paths": [view.logical for view in views]}

    def installations(self, scope: str, owner: str, *, include_paused=False) -> list[dict]:
        with store_service._connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT r.*,e.name,e.status,e.current_version
                FROM market_skill_references r JOIN extension_entries e USING(entry_id)
                WHERE scope=? AND owner=? AND (? OR (r.paused=0 AND (r.scope!='platform' OR e.status='active')))
                ORDER BY entry_id""", (scope, owner, include_paused))]

    def remove(self, scope: str, owner: str, name: str, *, actor: str | None = None) -> bool:
        rows = self.installations(scope, owner, include_paused=True)
        selected = next((row for row in rows if row["entry_id"] == name or row["name"].casefold() == name.casefold()
                         or any(s["name"].casefold() == name.casefold() for s in json.loads(row["skills_json"]))), None)
        if selected is None:
            return False
        with store_service._connect() as conn:
            removed = bool(conn.execute("DELETE FROM market_skill_references WHERE scope=? AND owner=? AND entry_id=?",
                                        (scope, owner, selected["entry_id"])).rowcount)
            if removed and scope == "platform":
                conn.execute("""INSERT INTO extension_audit_events(entry_id,actor,action,revision,detail_json,created_at)
                    SELECT entry_id,?,'remove_preset',revision,?,strftime('%Y-%m-%dT%H:%M:%SZ','now')
                    FROM extension_entries WHERE entry_id=?""",
                    (actor or owner, json.dumps({"platform_id": owner, "version": selected["version"]}), selected["entry_id"]))
            return removed

    def _views(self, rows: list[dict]) -> list[SkillView]:
        views = {}
        for row in rows:
            for index, skill in enumerate(json.loads(row["skills_json"])):
                suffix = hashlib.sha256(f"{row['entry_id']}:{index}".encode()).hexdigest()[:16]
                alias = f"{skill['slug']}--{suffix}"
                if not _ALIAS.fullmatch(alias) or not _HEX.fullmatch(row["package_id"]) or not skill["directory"].isdigit():
                    raise RuntimeError("共享技能引用无效。")
                views[alias] = SkillView(alias, skill["name"], row["package_id"], skill["directory"], row["scope"],
                                         row["entry_id"], row["version"])
        return sorted(views.values(), key=lambda view: view.alias)

    def views(self, workspace) -> list[SkillView]:
        with self._lease_lock:
            lease = self._leases.get(workspace.workspace_id)
            if lease:
                return lease[1]
        return self._load_views(workspace)

    def acquire_run(self, workspace) -> bool:
        if workspace is None:
            return False
        with self._lease_lock:
            current = self._leases.get(workspace.workspace_id)
            self._leases[workspace.workspace_id] = (current[0] + 1, current[1]) if current else (
                1, self._load_views(workspace))
        return True

    def release_run(self, workspace) -> None:
        with self._lease_lock:
            count, views = self._leases[workspace.workspace_id]
            if count == 1:
                del self._leases[workspace.workspace_id]
            else:
                self._leases[workspace.workspace_id] = count - 1, views

    def _load_views(self, workspace) -> list[SkillView]:
        identity = store_service.get_conversation_by_session(workspace.owner_session_id) or {}
        rows = []
        principal = self.principal(identity)
        if principal:
            rows.extend(self.installations("user", principal))
        rows.extend(self.installations("session", workspace.workspace_id))
        if identity.get("platform_id") is not None:
            rows.extend(self.installations("platform", str(identity["platform_id"])))
        result = self._views(rows)
        self._check_aliases(workspace, result)
        return result

    def _check_aliases(self, workspace, views: list[SkillView]) -> None:
        baseline = shared_skill_service.baseline_root(workspace)
        for view in views:
            for root in (workspace.skills_dir, baseline / "skills" if baseline else None):
                if root is not None and os.path.lexists(root / view.alias):
                    raise RuntimeError(f"技能目录 {view.alias} 与现有工作区文件冲突。")

    def _view_root(self, workspace_id: str, view: SkillView) -> Path:
        return self._workspace_root(workspace_id) / view.alias / f"{view.scope}-{view.package_id}"

    def _workspace_root(self, workspace_id: str) -> Path:
        return self.root() / "views" / hashlib.sha256(workspace_id.encode()).hexdigest()

    def _generations(self, workspace_id: str) -> dict[str, str]:
        path = self._workspace_root(workspace_id) / "current.json"
        try:
            generations = json.loads(path.read_text(encoding="ascii"))
        except FileNotFoundError:
            return {}
        if not isinstance(generations, dict) or not all(isinstance(item, str) and _HEX.fullmatch(item)
                                                        for item in generations.values()):
            raise RuntimeError("共享技能的工作区版本记录无效。")
        return generations

    @staticmethod
    def _generation_key(view: SkillView) -> str:
        return f"{view.alias}:{view.scope}:{view.package_id}"

    def generation(self, workspace_id: str, view: SkillView) -> str:
        return self._generations(workspace_id).get(self._generation_key(view), "")

    def _slot(self, workspace_id: str, view: SkillView) -> Path:
        root = self._view_root(workspace_id, view)
        generation = self.generation(workspace_id, view)
        return root / generation if generation else root

    def reset(self, workspace, entry_id: str) -> dict:
        views = [view for view in self.views(workspace) if view.entry_id == entry_id and view.scope != "platform"]
        if not views:
            raise FileNotFoundError("工作区没有可恢复的市场技能。")
        with shared_skill_service._store_lock():
            generations = self._generations(workspace.workspace_id)
            for view in views:
                root = self._view_root(workspace.workspace_id, view)
                generation = hashlib.sha256(os.urandom(32)).hexdigest()
                self._mount_at(root / generation, self._lower(view))
                generations[self._generation_key(view)] = generation
            from app.services.workspace_sync_service import workspace_sync_service
            workspace_sync_service._write_json(self._workspace_root(workspace.workspace_id) / "current.json", generations)
        return {"paths": [view.logical for view in views]}

    def container_aliases(self, workspace_id: str, container_name: str) -> set[str]:
        runtime = store_service.get_workspace_runtime(workspace_id) or {}
        if runtime.get("container_name") != container_name:
            return set()
        return set((runtime.get("metadata") or {}).get("runtime_spec", {}).get("market_skill_views", {}))

    def _guard_upgrade(self, old: dict, owner: str) -> None:
        if old["scope"] == "platform":
            return
        if old["scope"] == "session":
            workspaces = [owner]
        else:
            with store_service._connect() as conn:
                rows = conn.execute("""SELECT w.workspace_id,c.owner_user_id,c.platform_id,c.external_user_id
                    FROM agent_workspaces w JOIN conversations c ON c.session_id=w.owner_session_id""").fetchall()
            workspaces = [row["workspace_id"] for row in rows if self.principal(dict(row)) == owner]
        for view in self._views([old]):
            for workspace_id in workspaces:
                upper = self._slot(workspace_id, view) / "upper"
                if upper.is_dir() and next(upper.iterdir(), None) is not None:
                    raise ValueError("该版本存在工作区修改，请保留当前版本或先将修改保存为私有技能。")

    def _lower(self, view: SkillView) -> Path:
        lower = self.root() / "packages" / view.package_id / "backing" / view.directory
        if not (lower / "SKILL.md").is_file():
            raise RuntimeError("共享技能版本不可用，请联系管理员。")
        return lower

    def catalog(self, scope: str, owner: str) -> list[dict]:
        rows = self.installations(scope, owner)
        return [{**definition, "path": f"{view.logical}/SKILL.md", "base_dir": view.logical}
                for view in self._views(rows) if (
                    definition := self._definition(view, self._lower(view), immutable=True)) is not None]

    def definitions(self, workspace) -> list[dict]:
        return [definition for view in self.views(workspace) if (
            definition := self._definition(view, self.mount(workspace, view))) is not None]

    def _definition(self, view: SkillView, root: Path, *, immutable: bool = False) -> dict | None:
        path = root / "SKILL.md"
        if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            return None
        source = "upload" if view.scope == "session" else view.scope
        try:
            with self._open_file(path, None if immutable else root) as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                return None
            result = skill_loader.load_bytes(raw, source, path_label="SKILL.md", fallback_name=view.name)
        except (SkillValidationError, OSError):
            # Editing a SKILL.md temporarily into an invalid state should not
            # stop unrelated tools or hide its files from the workspace.
            return None
        return dict(result, market_view=True, path=str(path), runtime_base_dir=view.logical, base_dir=str(root),
                    scope=view.scope, market_entry_id=view.entry_id) if result else None

    def _mount_at(self, slot: Path, lower: Path) -> Path:
        self._require_host()
        merged = slot / "merged"
        paths = [lower, slot / "upper", slot / "work", merged]
        if any(any(character in str(path) for character in ",:\n\r") for path in paths):
            raise RuntimeError("共享技能存储路径包含 OverlayFS 不支持的字符。")
        if os.path.ismount(merged):
            return merged
        private_views = self.root() / "views"
        if slot.is_relative_to(private_views):
            private_views.mkdir(mode=0o700, exist_ok=True)
            private_views.chmod(0o700)
        for path in paths[1:]:
            path.mkdir(parents=True, exist_ok=True)
        paths[1].chmod(0o777)
        result = subprocess.run(["mount", "-t", "overlay", "overlay", "-o",
            f"nosuid,nodev,lowerdir={lower},upperdir={paths[1]},workdir={paths[2]},redirect_dir=on,index=off", str(merged)],
            capture_output=True, timeout=15)
        if result.returncode != 0 or not os.path.ismount(merged):
            raise RuntimeError("无法挂载共享技能目录，请检查 Docker 宿主的 OverlayFS 配置。")
        return merged

    def mount(self, workspace, view: SkillView) -> Path:
        with shared_skill_service._store_lock():
            return self._mount_at(self._slot(workspace.workspace_id, view), self._lower(view))

    def probe(self, view: SkillView) -> None:
        command = settings.sandbox_docker_command.strip()
        docker = shutil.which(command) if command else None
        if not docker:
            raise RuntimeError("找不到用于共享技能的 Docker 命令。")
        key = (self.root(), docker, settings.sandbox_docker_image)
        with shared_skill_service._store_lock():
            if key in self._verified_hosts:
                return
            slot = Path(tempfile.mkdtemp(prefix=".probe-", dir=self.root()))
            name = "aether-skill-probe-" + os.urandom(8).hex()
            try:
                merged = self._mount_at(slot, self._lower(view))
                result = subprocess.run([docker, "run", "--rm", "--name", name,
                    "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                    "--user", "10001:10001", "--mount", f"type=bind,src={merged},dst=/mnt/aether-skill,readonly",
                    "--entrypoint", "/bin/sh", settings.sandbox_docker_image,
                    "-c", "test -r /mnt/aether-skill/SKILL.md"], capture_output=True, timeout=25)
                if result.returncode:
                    raise RuntimeError("Docker 无法读取宿主侧共享技能挂载，请检查存储挂载命名空间。")
                self._verified_hosts.add(key)
            except subprocess.TimeoutExpired as exc:
                subprocess.run([docker, "rm", "-f", name], capture_output=True, timeout=10)
                raise RuntimeError("Docker 共享技能挂载检查超时。") from exc
            finally:
                merged = slot / "merged"
                if os.path.ismount(merged):
                    subprocess.run(["umount", str(merged)], check=True, capture_output=True, timeout=15)
                shutil.rmtree(slot)

    @staticmethod
    def _release_overlay_work(slot: Path) -> None:
        # 只在成功卸载后移除内核创建的空白占位目录。非空、链接或其他权限均保留。
        work = slot / "work"
        if work.is_symlink() or work.is_mount():
            return
        placeholder = work / "work"
        try:
            info = placeholder.lstat()
            if stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0:
                placeholder.rmdir()
        except FileNotFoundError:
            pass
        except OSError as exc:
            import errno
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise

    def unmount_workspace(self, workspace_id: str) -> None:
        root = self._workspace_root(workspace_id)
        if not root.exists():
            return
        with shared_skill_service._store_lock():
            for path in list(root.glob("*/*/merged")) + list(root.glob("*/*/*/merged")):
                if os.path.ismount(path):
                    subprocess.run(["umount", str(path)], check=True, capture_output=True, timeout=15)
                    self._release_overlay_work(path.parent)

    def delete_workspace(self, workspace_id: str) -> None:
        self.unmount_workspace(workspace_id)
        root = self._workspace_root(workspace_id)
        with shared_skill_service._store_lock():
            if root.exists():
                if any(os.path.ismount(path) for path in list(root.glob("*/*/merged")) + list(root.glob("*/*/*/merged"))):
                    raise RuntimeError("工作区技能目录仍在使用，无法清理。")
                shutil.rmtree(root)
            with store_service._connect() as conn:
                conn.execute("DELETE FROM market_skill_references WHERE scope='session' AND owner=?", (workspace_id,))

    def collect_garbage(self, grace_seconds: int = 24 * 3600) -> None:
        if not self.root().exists():
            return
        with shared_skill_service._store_lock():
            with store_service._connect() as conn:
                live = {row[0] for row in conn.execute("SELECT DISTINCT package_id FROM market_skill_references")}
            # A retained writable layer can be reused after reinstalling the same
            # version. Preserve its lower package until the workspace is deleted.
            live.update(path.name.split("-", 1)[-1] for path in (self.root() / "views").glob("*/*/*"))
            with self._lease_lock:
                live.update(view.package_id for _, views in self._leases.values() for view in views)
            cutoff = time.time() - grace_seconds
            for package in (self.root() / "packages").glob("*"):
                if _HEX.fullmatch(package.name) and package.name not in live and package.stat().st_mtime < cutoff:
                    shutil.rmtree(package)
            for blob in (self.root() / "blobs").glob("*"):
                info = blob.stat()
                if info.st_nlink == 1 and info.st_mtime < cutoff:
                    blob.unlink()

    def resolve(self, workspace, relative: str) -> Path | None:
        parts = relative.split("/", 2)
        if len(parts) < 2 or parts[0] != "skills" or "--" not in parts[1]:
            return None
        for view in self.views(workspace):
            if view.alias == parts[1]:
                root = self.mount(workspace, view)
                target = (root / (parts[2] if len(parts) == 3 else "")).resolve()
                if not target.is_relative_to(root.resolve()):
                    raise ValueError("技能路径超出共享目录。")
                return target
        return None


market_skill_workspace = MarketSkillWorkspace()
