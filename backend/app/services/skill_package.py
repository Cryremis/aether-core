"""技能上传、草稿及市场共用的包校验与安装入口。"""
from __future__ import annotations

import io
import shutil
import stat
import tempfile
import threading
import zipfile
from pathlib import Path, PurePosixPath

from app.services.skill_loader import skill_loader, SkillValidationError
from app.services.skill_names import skill_directory_name, skill_key

_lock = threading.RLock()


def package_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    members = [member for member in archive.infolist() if not member.is_dir()]
    if not members or len(members) > 1000 or sum(member.file_size for member in members) > 50 * 1024 * 1024:
        raise SkillValidationError("技能包必须有文件，且不超过 1000 个文件或 50 MiB")
    result = {}
    for member in members:
        path = PurePosixPath(member.filename.replace("\\", "/"))
        if path.is_absolute() or ".." in path.parts or ":" in str(path) or stat.S_ISLNK(member.external_attr >> 16):
            raise SkillValidationError("非法技能包路径或符号链接")
        result[path.as_posix()] = member
    return result


def unpack_package(root: Path, filename: str, raw: bytes) -> list[Path]:
    if not raw or len(raw) > 20 * 1024 * 1024:
        raise SkillValidationError("技能文件必须介于 1 字节和 20 MiB 之间")
    if filename.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                for name, member in package_members(archive).items():
                    target = root.joinpath(*PurePosixPath(name).parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(member))
                    if (member.external_attr >> 16) & 0o111:
                        target.chmod(0o755)
        except zipfile.BadZipFile as exc:
            raise SkillValidationError("无效的 zip 技能包") from exc
    else:
        loaded = skill_loader.load_bytes(raw, "upload", path_label=filename)
        if not loaded:
            raise SkillValidationError("技能文件为空")
        name = skill_directory_name(loaded["name"])
        (root / name).mkdir()
        (root / name / "SKILL.md").write_bytes(raw)
    discovered = skill_loader.discover_uploaded_skills(root, source="upload")
    names = [skill_key(item.definition["name"]) for item in discovered]
    if len(names) != len(set(names)):
        raise SkillValidationError("技能包包含重名技能")
    return [item.directory for item in discovered]


def install_package(target: Path, filename: str, raw: bytes) -> None:
    with _lock, tempfile.TemporaryDirectory(prefix="aether-skill-") as directory:
        staging = Path(directory) / "staging"
        staging.mkdir()
        skills = unpack_package(staging, filename, raw)
        target.mkdir(parents=True, exist_ok=True)
        backups = Path(directory) / "backups"
        backups.mkdir()
        installed: list[Path] = []
        moved: list[tuple[Path, Path]] = []
        try:
            installed_by_name = {skill_key(item["name"]): Path(item["path"]).parent
                                 for item in skill_loader.load_directory(target, source="upload")}
            for index, source in enumerate(skills):
                definition = skill_loader.load_file(source / "SKILL.md", "upload")
                assert definition is not None
                key = skill_key(definition["name"])
                destination = installed_by_name.get(key)
                if destination is None:
                    destination = target / source.name
                    if source == staging or destination.exists():
                        destination = target / skill_directory_name(definition["name"])
                    if destination.exists():
                        raise SkillValidationError("技能目录与另一项技能重名")
                if destination.exists():
                    backup = backups / str(index)
                    shutil.move(str(destination), str(backup))
                    moved.append((backup, destination))
                installed.append(destination)
                shutil.copytree(source, destination)
        except Exception:
            for destination in installed:
                shutil.rmtree(destination, ignore_errors=True)
            for backup, destination in moved:
                shutil.move(str(backup), str(destination))
            raise
