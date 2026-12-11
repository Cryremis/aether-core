# backend/app/services/skill_service.py
from __future__ import annotations

from html import escape
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.schemas.agent import SkillCard
from app.services.session_service import session_service
from app.services.session_types import AgentSession
from app.services.skill_loader import skill_loader
from app.services.skill_names import legacy_skill_key, skill_directory_name, skill_key
from app.services.context.host_context import bounded_host_context


class SkillService:
    """管理内置技能、宿主技能与用户上传技能。"""

    def __init__(self) -> None:
        self._built_in_skills: list[dict[str, Any]] = []
        self._built_in_snapshot: tuple[tuple[str, int, int], ...] = ()

    def ensure_built_in_layout(self) -> None:
        self._built_in_root().mkdir(parents=True, exist_ok=True)
        self.reload_built_in_skills()

    def reload_built_in_skills(self) -> None:
        self._refresh_built_in_skills(force=True)

    def list_for_session(self, session: AgentSession) -> list[SkillCard]:
        return [self._to_card(item) for item in self._all_skill_definitions(session)]

    def build_system_prompt(self, session: AgentSession) -> str:
        context = bounded_host_context(session.host_context or {})
        skill_listing = self._format_skill_listing(session)
        sandbox_paths = self._sandbox_path_map()
        return (
            "你是 AetherCore 的生产级工作台 Agent。\n"
            "你运行在服务端受限沙箱中，必须优先通过工具读取文件、执行脚本、生成产物，并保持过程可追踪。\n"
            "要求：\n"
            "1. 默认使用中文，用户明确要求其他语言时遵循其要求。IP、URL、路径、命令与标识符必须保持原样。\n"
            "2. 处理文件前优先使用 list、read、glob、grep 等工具确认路径和内容，不要臆测。\n"
            "3. 如需运行命令，优先使用 sandbox_shell，并把最终可下载结果写入工作目录。\n"
            "4. 当宿主工具可直接提供更可靠的数据时，优先调用宿主工具。\n"
            "5. 最终回答必须简洁，说明你做了什么、产出了什么文件、还有什么风险。\n"
            "6. 技能不是普通提示词片段。若用户任务明显匹配某个技能，必须先调用 invoke_skill 加载该技能，再继续执行任务。\n"
            "7. 不要只提到某个技能而不调用 invoke_skill；技能加载后，严格遵循该技能中的工作流与约束。\n\n"
            f"## 宿主信息\n宿主名称: {session.host_name or 'AetherCore'}\n"
            f"宿主上下文: {context}\n\n"
            "## 沙箱路径约定\n"
            f"沙箱根目录: {sandbox_paths['root']}\n"
            f"技能目录: {sandbox_paths['skills']}\n"
            f"工作目录: {sandbox_paths['work']}\n"
            f"日志目录: {sandbox_paths['logs']}\n"
            "所有工具中的相对路径，都应当优先按沙箱根目录解析；用户上传文件和你生成的文件统一位于 `work/` 下。\n\n"
            "## 可用技能\n"
            f"{skill_listing}"
        )

    def build_core_system_prompt(self) -> str:
        return (
            "你是 AetherCore 的生产级工作台 Agent。\n"
            "你运行在服务端受限沙箱中，必须优先通过工具读取文件、执行脚本、生成产物，并保持过程可追踪。\n"
            "要求：\n"
            "1. 默认使用中文，用户明确要求其他语言时遵循其要求。IP、URL、路径、命令与标识符必须保持原样。\n"
            "2. 处理文件前优先使用 list、read、glob、grep 等工具确认路径和内容，不要臆测。\n"
            "3. 如需运行命令，优先使用 sandbox_shell，并把最终可下载结果写入工作目录。\n"
            "4. 当宿主工具可直接提供更可靠的数据时，优先调用宿主工具。\n"
            "5. 最终回答必须简洁，说明你做了什么、产出了什么文件、还有什么风险。\n"
            "6. 技能不是普通提示词片段。若用户任务明显匹配某个技能，必须先调用 invoke_skill 加载该技能，再继续执行任务。\n"
            "7. 不要只提到某个技能而不调用 invoke_skill；技能加载后，严格遵循该技能中的工作流与约束。"
        )

    def build_environment_prompt(self, session: AgentSession) -> str:
        return (f"## 宿主信息\n宿主名称: {session.host_name or 'AetherCore'}\n"
                f"宿主上下文: {bounded_host_context(session.host_context or {})}\n\n"
                f"{self.build_static_environment_prompt()}\n\n## 可用技能\n{self._format_skill_listing(session)}")

    def build_static_environment_prompt(self) -> str:
        sandbox_paths = self._sandbox_path_map()
        return (
            "## 沙箱路径约定\n"
            f"沙箱根目录: {sandbox_paths['root']}\n"
            f"技能目录: {sandbox_paths['skills']}\n"
            f"工作目录: {sandbox_paths['work']}\n"
            f"日志目录: {sandbox_paths['logs']}\n"
            "所有工具中的相对路径，都应当优先按沙箱根目录解析；用户上传文件和你生成的文件统一位于 `work/` 下。"
        )

    def build_live_environment_prompt(self, session: AgentSession) -> str:
        return (f"宿主：{session.host_name or 'AetherCore'}\n"
                f"宿主观察资料（完整内容可用 host_context_read 按需读取）：{bounded_host_context(session.host_context or {}, max_chars=4000)}\n\n"
                f"可用技能：\n{self._format_skill_listing(session)}")

    def _sandbox_path_map(self) -> dict[str, str]:
        return {
            "root": settings.sandbox_docker_workspace_mount,
            "skills": settings.sandbox_docker_skills_dir,
            "work": settings.sandbox_docker_work_dir,
            "logs": settings.sandbox_docker_logs_dir,
        }

    def install_skill_upload(
        self,
        session: AgentSession,
        *,
        filename: str,
        raw_bytes: bytes,
        isolated: bool = False,
    ) -> list[SkillCard]:
        if session.workspace is None:
            raise RuntimeError("会话工作区未初始化。")
        if not raw_bytes:
            raise RuntimeError("上传的技能文件为空。")

        suffix = Path(filename).suffix.lower()
        target_root = self.session_skill_root(session) if isolated else session.workspace.skills_dir
        if suffix == ".zip":
            self._install_skill_zip(target_root, raw_bytes)
        else:
            self._install_single_skill_file(target_root, filename, raw_bytes)

        uploaded_skills = self._load_skills_from_disk(target_root, source="upload")
        session_service.replace_uploaded_skills(session, uploaded_skills)
        return [self._to_card(item) for item in uploaded_skills]

    def session_skill_root(self, session: AgentSession) -> Path:
        import hashlib
        key = hashlib.sha256(session.session_id.encode()).hexdigest()[:32]
        return session.workspace.skills_dir / ".sessions" / key

    def delete_uploaded_skill(self, session: AgentSession, skill_name: str) -> bool:
        if session.workspace is None:
            return False
        from app.services.market_skill_workspace import market_skill_workspace
        if market_skill_workspace.remove("session", session.workspace.workspace_id, skill_name):
            return True
        normalized = skill_key(skill_name)
        isolated_root = self.session_skill_root(session)
        for item in self._load_skills_from_disk(isolated_root, source="upload"):
            if skill_key(item["name"]) == normalized:
                import shutil
                shutil.rmtree(Path(item["path"]).parent)
                return True
        loaded_by_dir = {
            Path(item["path"]).parent.resolve(): skill_key(str(item.get("name") or ""))
            for item in self._load_skills_from_disk(session.workspace.skills_dir, source="upload")
        }
        for directory in session.workspace.skills_dir.iterdir() if session.workspace.skills_dir.exists() else []:
            if directory.is_dir() and (skill_key(directory.name) == normalized or loaded_by_dir.get(directory.resolve()) == normalized):
                import shutil
                shutil.rmtree(directory)
                uploaded = self._load_skills_from_disk(session.workspace.skills_dir, source="upload")
                session_service.replace_uploaded_skills(session, uploaded)
                return True
        return False

    def invoke_skill(self, session: AgentSession, skill_name: str) -> dict[str, Any]:
        skill = self.resolve_skill(session, skill_name)
        if skill is None:
            available = ", ".join(item["name"] for item in self._all_skill_definitions(session))
            raise RuntimeError(f"技能 {skill_name} 不存在。当前可用技能: {available}")

        if session.workspace and skill.get("path") and not skill.get("market_view"):
            source = Path(skill["path"]).parent.resolve()
            if not source.is_relative_to(session.workspace.root.resolve()):
                from app.services.shared_skill_service import shared_skill_service
                destination, logical_dir = shared_skill_service.reference(session.workspace, source, name=str(skill["name"]))
                # 从发布后的同一版本读取说明，避免注入旧正文、执行新资源。
                published = skill_loader.load_file(destination / "SKILL.md", source=str(skill["source"]), fallback_name=str(skill["name"]))
                if published is None:
                    raise RuntimeError("共享技能内容为空。")
                skill = dict(published, base_dir=str(destination), runtime_base_dir=logical_dir)
        final_content = self._render_skill_content(session, skill)
        return {
            "skill": {
                "name": skill["name"],
                "description": skill["description"],
                "source": skill["source"],
                "allowed_tools": skill.get("allowed_tools", []),
                "tags": skill.get("tags", []),
            },
            "injected_messages": [
                {
                    "role": "user",
                    "content": final_content,
                    "kind": "skill_context",
                    "visible_in_transcript": False,
                }
            ],
        }

    def resolve_skill(self, session: AgentSession, skill_name: str) -> dict[str, Any] | None:
        normalized = skill_key(skill_name)
        items = self._all_skill_definitions(session)
        for item in items:
            if skill_key(item["name"]) == normalized:
                return item
        matches = [item for item in items if item["name"].isascii() and legacy_skill_key(item["name"]) == normalized]
        return matches[0] if len(matches) == 1 else None

    def inspect_skill(self, session: AgentSession, name: str, source: str, file_path: str | None) -> dict:
        from app.services.skill_preview import preview_installed

        for item in self._all_skill_definitions(session, readonly=True):
            if item["name"] == name and item["source"] == source:
                reader = None
                if item.get("market_view"):
                    from app.services.market_skill_workspace import market_skill_workspace
                    def reader(path, limit):
                        data = market_skill_workspace.read(session.workspace, path, limit)
                        if data is None:
                            raise FileNotFoundError("技能文件不可用，请刷新后重试。")
                        return data
                preview = preview_installed(item if source != "host" else dict(item, path=None), file_path, file_reader=reader)
                return {**self._to_card(item).model_dump(), **preview}
        raise FileNotFoundError("当前会话中没有该技能")

    def _all_skill_definitions(self, session: AgentSession, *, readonly: bool = False) -> list[dict[str, Any]]:
        self._refresh_built_in_skills()
        if readonly and session.baseline_root:
            session.platform_skills = self._load_skills_from_disk(self._baseline_root(session) / "skills", source="platform")
        elif not readonly:
            self._refresh_platform_skills(session)
        skills = [*self._built_in_skills, *session.host_skills, *session.platform_skills]
        try:
            from app.services.capability_service import capability_service
            skills.extend(item for item in capability_service.list_user_skills(
                user_id=getattr(session, "owner_user_id", None),
                platform_id=getattr(session, "platform_id", None),
                external_user_id=getattr(session, "external_user_id", None),
            ) if not item.get("market_view"))
        except Exception:
            pass
        platform_skill_names = {skill_key(s.get("name", "")) for s in session.platform_skills}
        if session.workspace is not None:
            workspace_skills = self._load_skills_from_disk(session.workspace.skills_dir, source="upload")
            workspace_skills.extend(self._load_skills_from_disk(self.session_skill_root(session), source="upload"))
            workspace_skills = [s for s in workspace_skills if skill_key(s.get("name", "")) not in platform_skill_names]
            if not readonly and workspace_skills != session.uploaded_skills:
                session.uploaded_skills = workspace_skills
            skills.extend(workspace_skills)
        else:
            skills.extend(session.uploaded_skills)
        if session.workspace is not None:
            from app.services.market_skill_workspace import market_skill_workspace
            skills.extend(market_skill_workspace.definitions(session.workspace))
        deduped: dict[str, dict[str, Any]] = {}
        disabled = set(session.disabled_capability_ids)
        current_keys = {skill_key(item["name"]) for item in skills}
        for item in skills:
            materialized = item if readonly else self._ensure_materialized(session, item)
            key = skill_key(str(materialized.get("name", "")))
            legacy = legacy_skill_key(materialized["name"]) if materialized["name"].isascii() else None
            if key in disabled or f"skill:{key}" in disabled:
                continue
            if legacy and legacy not in current_keys and f"skill:{legacy}" in disabled:
                continue
            existing = deduped.get(key)
            if existing and existing.get("source") == "platform":
                continue
            deduped[key] = materialized
        return list(deduped.values())

    def _refresh_built_in_skills(self, *, force: bool = False) -> None:
        built_in_root = self._built_in_root()
        snapshot = self._directory_snapshot(built_in_root)
        if not force and snapshot == self._built_in_snapshot:
            return
        self._built_in_skills = self._load_skills_from_disk(
            built_in_root,
            source="built_in",
        )
        self._built_in_snapshot = snapshot

    def _baseline_root(self, session: AgentSession) -> Path:
        from app.services.shared_skill_service import shared_skill_service
        if session.workspace is not None:
            root = shared_skill_service.baseline_root(session.workspace)
            if root is not None:
                return root
        return Path(session.baseline_root)

    def _refresh_platform_skills(self, session: AgentSession) -> None:
        if not session.baseline_root:
            return
        latest_platform_skills = self._load_skills_from_disk(self._baseline_root(session) / "skills", source="platform")
        if latest_platform_skills == session.platform_skills:
            return
        session_service.replace_platform_assets(
            session,
            files=session.platform_files,
            skills=latest_platform_skills,
        )

    def _load_skills_from_disk(self, root: Path, source: str) -> list[dict[str, Any]]:
        loaded = skill_loader.load_directory(root, source=source)
        for item in loaded:
            item["base_dir"] = str(Path(item["path"]).parent)
        return loaded

    def _directory_snapshot(self, root: Path) -> tuple[tuple[str, int, int], ...]:
        if not root.exists():
            return ()
        snapshot: list[tuple[str, int, int]] = []
        for skill_file in sorted(root.glob("*/SKILL.md")):
            stat = skill_file.stat()
            snapshot.append((str(skill_file.resolve(strict=False)), stat.st_mtime_ns, stat.st_size))
        return tuple(snapshot)

    def _built_in_root(self) -> Path:
        configured_root = settings.built_in_skills_dir
        if configured_root.is_absolute():
            return configured_root

        if configured_root.parts and configured_root.parts[0] == settings.storage_root.name:
            relative_parts = configured_root.parts[1:]
            if relative_parts:
                return settings.resolved_storage_root.joinpath(*relative_parts)
            return settings.resolved_storage_root

        storage_root = settings.storage_root
        if not storage_root.is_absolute():
            storage_parts = storage_root.parts
            if configured_root.parts[: len(storage_parts)] == storage_parts:
                return settings.resolved_storage_root / configured_root.relative_to(storage_root)

        return settings.backend_root / configured_root

    def _ensure_materialized(self, session: AgentSession, item: dict[str, Any]) -> dict[str, Any]:
        source = item.get("source", "")
        if source in ("platform", "built_in"):
            return item
        if item.get("path") or session.workspace is None or not item.get("content"):
            return item

        materialized_dir = session.workspace.skills_dir / skill_directory_name(item["name"])
        materialized_dir.mkdir(parents=True, exist_ok=True)
        skill_path = materialized_dir / "SKILL.md"

        import yaml

        metadata = yaml.safe_dump({key: item[key] for key in ("name", "description", "allowed_tools", "tags")
                                   if key in item}, allow_unicode=True)
        skill_path.write_text(f"---\n{metadata}---\n\n{str(item['content']).strip()}\n", encoding="utf-8")

        item["path"] = str(skill_path)
        item["base_dir"] = str(materialized_dir)
        return item

    def _render_skill_content(self, session: AgentSession, skill: dict[str, Any]) -> str:
        base_dir = str(
            skill.get("base_dir")
            or (Path(skill["path"]).parent if skill.get("path") else session.workspace.skills_dir if session.workspace else "")
        )
        normalized_dir = base_dir.replace("\\", "/")
        if session.workspace and settings.sandbox_executor == "docker":
            try:
                relative = Path(base_dir).resolve().relative_to(session.workspace.root.resolve())
                normalized_dir = settings.sandbox_docker_workspace_mount.rstrip("/") + "/" + relative.as_posix()
            except ValueError:
                pass
        if settings.sandbox_executor == "docker" and skill.get("runtime_base_dir"):
            normalized_dir = str(skill["runtime_base_dir"])
        body = str(skill.get("content", "")).strip()
        body = body.replace("${AETHER_SKILL_DIR}", normalized_dir)
        body = body.replace("${AETHER_WORKSPACE_ID}", session.workspace_id)
        return (
            f"<aether_skill name=\"{escape(skill['name'])}\" source=\"{escape(skill['source'])}\">\n"
            f"Base directory for this skill: {normalized_dir}\n\n"
            f"{body}\n"
            "</aether_skill>"
        )

    def _format_skill_listing(self, session: AgentSession) -> str:
        items = self._all_skill_definitions(session)
        if not items:
            return "暂无额外技能。"
        lines = []
        for item in items:
            lines.append(
                f"- {item['name']}: {item['description']} "
                f"(来源: {item['source']}, 标签: {', '.join(item.get('tags', [])) or '无'})"
            )
        return "\n".join(lines)

    def _install_single_skill_file(self, target_root: Path, filename: str, raw_bytes: bytes) -> None:
        from app.services.skill_package import install_package
        install_package(target_root, filename, raw_bytes)

    def _install_skill_zip(self, target_root: Path, raw_bytes: bytes) -> None:
        from app.services.skill_package import install_package
        install_package(target_root, "skills.zip", raw_bytes)

    def _to_card(self, item: dict[str, Any]) -> SkillCard:
        return SkillCard(
            market_entry_id=item.get("market_entry_id"),
            capability_id=f"skill:{skill_key(item['name'])}",
            name=item["name"],
            description=item["description"],
            source=item["source"],
            allowed_tools=item.get("allowed_tools", []),
            tags=item.get("tags", []),
        )


skill_service = SkillService()
