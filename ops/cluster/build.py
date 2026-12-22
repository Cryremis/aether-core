"""Build from an explicit allowlist. Never send the checkout or runtime data to Docker."""
import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1] / "backend"


def build(tag, wheels=None):
    with tempfile.TemporaryDirectory(prefix="aether-image-") as tmp:
        root = Path(tmp)
        for name in ("Dockerfile", "linux-amd64.lock", "check.py", "monitor.py"):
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
        if wheels:
            for file in wheels.glob("*.whl"):
                shutil.copyfile(file, root / "wheels" / file.name)
            options = ["--network=none", "--build-arg", "PIP_NO_INDEX=1"]
        subprocess.run(["docker", "build", "--pull=false", "--platform=linux/amd64",
                        *options, "-t", tag, tmp], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("tag")
    parser.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    build(args.tag, args.wheels)
