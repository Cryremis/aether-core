"""Run the mock workload entirely inside an isolated Docker network namespace."""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
IMAGE = "aethercore-load:local"


def build():
    # 只上传包清单。不向构建上下文发送工作区文件、.env 或用户数据。
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copyfile(HERE / "pyproject.toml", Path(tmp) / "pyproject.toml")
        (Path(tmp) / "Dockerfile").write_text("""FROM python:3.11-slim
WORKDIR /srv
COPY pyproject.toml .
RUN python -c "import tomllib; p=tomllib.load(open('pyproject.toml','rb'))['project']; print(*p['dependencies'], *p['optional-dependencies']['cluster'], sep=chr(10))" > requirements.txt && python -m pip install --timeout 60 --retries 3 --disable-pip-version-check --no-cache-dir -r requirements.txt
ENV PYTHONDONTWRITEBYTECODE=1
USER 65534
ENTRYPOINT ["python","-u","-m","eval.cluster_burst"]
""", encoding="utf-8")
        wheelhouse = HERE.parent / ".runtime" / "linux-wheels"
        if wheelhouse.is_dir():
            shutil.copytree(wheelhouse, Path(tmp) / "wheels")
            recipe = Path(tmp) / "Dockerfile"
            recipe.write_text(recipe.read_text(encoding="utf-8").replace("COPY pyproject.toml .",
                "COPY pyproject.toml .\nCOPY wheels /wheels\nENV PIP_NO_INDEX=1 PIP_FIND_LINKS=/wheels"),
                encoding="utf-8")
        subprocess.run(["docker", "build", "--pull=false", "-t", IMAGE, tmp], check=True)


def run(options):
    name = "aether-load-" + secrets.token_hex(8)
    password = secrets.token_hex(24)
    env = {**os.environ, "POSTGRES_PASSWORD": password}
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as source:
        # 仅此临时目录供无特权容器写回报告。
        if os.name == "posix":
            os.chmod(tmp, 0o733)
            os.chmod(source, 0o755)
        # 固定本次执行的代码与迁移摘要，避免热编辑使不同进程加载不同版本。
        for folder in ("app", "eval"):
            shutil.copytree(HERE / folder, Path(source) / folder,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env*", "*.log"))
        pg = subprocess.check_output(["docker", "run", "-d", "--rm", "--pull=never", "--network=none",
            "--memory=3g", "--pids-limit=256", "--tmpfs", "/var/lib/postgresql/data:size=2g",
            "-e", "POSTGRES_PASSWORD", "postgres:15-alpine", "-c", "max_connections=150"],
            text=True, env=env, timeout=60).strip()
        try:
            import time
            for _ in range(100):
                check = subprocess.run(["docker", "exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                                       capture_output=True, timeout=10)
                if not check.returncode:
                    break
                time.sleep(.2)
            else:
                raise TimeoutError("PostgreSQL did not start")
            # 两个容器共享仅有 loopback 的网络，测试容器不持有 Docker socket。
            args = ["docker", "run", "--rm", "--init", "--name", name, "--pull=never",
                    "--network", "container:" + pg, "--read-only", "--tmpfs", "/tmp:size=1g",
                    "--memory=5g", "--pids-limit=768",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges", "-e", "POSTGRES_PASSWORD"]
            for folder in ("app", "eval"):
                args.extend(["--mount", f"type=bind,src={Path(source) / folder},dst=/srv/{folder},readonly"])
            args.extend(["--mount", f"type=bind,src={tmp},dst=/report", IMAGE, "--local-container",
                         *options.arguments, "--output", "/report/result.json"])
            result = subprocess.run(args, env=env)
            output = Path(tmp) / "result.json"
            if output.is_file():
                options.output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(output, options.output)
            return result.returncode
        finally:
            subprocess.run(["docker", "stop", "-t", "2", name], capture_output=True, timeout=30)
            subprocess.run(["docker", "stop", "-t", "2", pg], check=True, timeout=30)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--output", type=Path)
    options, options.arguments = parser.parse_known_args()
    if options.build:
        build()
    if options.output:
        return run(options)
    if not options.build:
        parser.error("Provide --build or --output")
    return 0


if __name__ == "__main__":
    sys.exit(main())
