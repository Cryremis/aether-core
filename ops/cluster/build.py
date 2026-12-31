"""Build from an explicit allowlist. Never send the checkout or runtime data to Docker."""
import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1] / "backend"


def build(tag, wheels=None, arch="amd64", runtime_base=None):
    if runtime_base:
        if wheels or not re.fullmatch(r"sha256:[0-9a-f]{64}", runtime_base):
            raise ValueError("Use a local runtime image ID without wheels")
        actual = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}} {{.Config.WorkingDir}}",
             runtime_base], text=True)
        if actual.strip() != f"{runtime_base} linux/{arch} /srv/backend":
            raise ValueError("Base image or platform mismatch")
    with tempfile.TemporaryDirectory(prefix="aether-image-") as tmp:
        root = Path(tmp)
        shutil.copyfile(HERE / f"linux-{arch}.lock", root / "requirements.lock")
        for name in ("Dockerfile", "check.py", "monitor.py"):
            shutil.copyfile(HERE / name, root / name)
        shutil.copyfile(BACKEND / "pyproject.toml", root / "pyproject.toml")
        for folder, suffixes in (("app", {".py", ".sql"}), ("storage/built_in_skills", {".md"})):
            for file in (BACKEND / folder).rglob("*"):
                if file.suffix not in suffixes or not file.is_file() or file.is_symlink():
                    continue
                dest = root / file.relative_to(BACKEND)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, dest)
        (root / "wheels").mkdir()
        options = []
        if runtime_base:
            # 仅在依赖未变时复用受信镜像，清空镜像内旧代码，避免已删除模块残留。
            shutil.copyfile(HERE / "Dockerfile.refresh", root / "Dockerfile")
            options = ["--network=none", "--build-arg", f"RUNTIME_BASE={runtime_base}"]
        if wheels:
            for file in wheels.glob("*.whl"):
                shutil.copyfile(file, root / "wheels" / file.name)
            options = ["--network=none", "--build-arg", "PIP_NO_INDEX=1"]
        subprocess.run(["docker", "build", "--pull=false", f"--platform=linux/{arch}",
                        *options, "-t", tag, tmp], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("tag")
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--arch", choices=["amd64", "arm64"], default="amd64")
    parser.add_argument("--runtime-base", help="Trusted previous local runtime ID, unchanged dependencies only")
    args = parser.parse_args()
    build(args.tag, args.wheels, args.arch, args.runtime_base)
