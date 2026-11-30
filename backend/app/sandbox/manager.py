# backend/app/sandbox/manager.py
import os
from pathlib import Path

from app.core.config import settings
from app.sandbox.models import SandboxWorkspace


class SandboxManager:
    """负责准备可被多个上下文共享的工作区。"""

    _SESSION_ROOTS = ("skills", "work", "logs")
    _WRITABLE_DIR_MODE = 0o777

    def ensure_workspace(
        self,
        workspace_id: str,
        owner_session_id: str,
        baseline_root: Path | None = None,
    ) -> SandboxWorkspace:
        workspace = self.describe_workspace(workspace_id, owner_session_id, baseline_root)
        for directory in [workspace.skills_dir, workspace.work_dir, workspace.logs_dir, workspace.home_dir,
                          workspace.cache_dir, workspace.overlay_work_dir, workspace.metadata_dir]:
            directory.mkdir(parents=True, exist_ok=True)
            self._ensure_writable_permissions(directory)

        for name in self._SESSION_ROOTS:
            overlay_dir = workspace.overlay_work_dir / name
            overlay_dir.mkdir(parents=True, exist_ok=True)
            self._ensure_writable_permissions(overlay_dir)

        self._ensure_writable_permissions(workspace.root)
        return workspace

    def describe_workspace(self, workspace_id: str, owner_session_id: str, baseline_root: Path | None = None) -> SandboxWorkspace:
        session_root = (settings.sessions_root / "workspaces" / workspace_id / "sandbox").resolve()
        skills_dir = session_root / "skills"
        work_dir = session_root / "work"
        logs_dir = session_root / "logs"
        home_dir = session_root / "home"
        cache_dir = session_root / "cache"
        overlay_work_dir = session_root / ".overlay-work"
        metadata_dir = session_root / "metadata"

        return SandboxWorkspace(
            workspace_id=workspace_id,
            owner_session_id=owner_session_id,
            root=session_root,
            baseline_root=baseline_root.resolve() if baseline_root else None,
            skills_dir=skills_dir,
            work_dir=work_dir,
            logs_dir=logs_dir,
            home_dir=home_dir,
            cache_dir=cache_dir,
            overlay_work_dir=overlay_work_dir,
            metadata_dir=metadata_dir,
        )

    def _ensure_writable_permissions(self, target: Path) -> None:
        try:
            target.chmod(self._WRITABLE_DIR_MODE)
        except OSError:
            # 某些宿主文件系统不支持 chmod；这里尽力而为即可。
            return

    def ensure_within_workspace(self, workspace: SandboxWorkspace, target: Path) -> Path:
        resolved = target.resolve(strict=False)
        root = workspace.root.resolve(strict=False)
        common = Path(os.path.commonpath([str(root), str(resolved)]))
        if common != root:
            raise ValueError("目标路径超出沙箱范围。")
        return resolved

    def resolve_logical_path(self, workspace: SandboxWorkspace, relative_path: str) -> Path:
        normalized = relative_path.replace("\\", "/").strip("/")
        if not normalized:
            return workspace.root

        from app.services.market_skill_workspace import market_skill_workspace
        skill_path = market_skill_workspace.resolve(workspace, normalized)
        if skill_path is not None:
            return skill_path

        from app.services.shared_skill_service import shared_skill_service
        shared = shared_skill_service.resolve(workspace, normalized)
        if shared is not None:
            return shared

        upper_candidate = self.ensure_within_workspace(workspace, workspace.root / normalized)
        if upper_candidate.exists():
            return upper_candidate

        effective_baseline = shared_skill_service.baseline_root(workspace)
        if effective_baseline is not None:
            baseline_candidate = (effective_baseline / normalized).resolve(strict=False)
            baseline_root = effective_baseline.resolve(strict=False)
            common = Path(os.path.commonpath([str(baseline_root), str(baseline_candidate)]))
            if common == baseline_root and baseline_candidate.exists():
                return baseline_candidate
        return upper_candidate


sandbox_manager = SandboxManager()
