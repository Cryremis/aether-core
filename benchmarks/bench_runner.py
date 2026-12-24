"""Run each system in a separate process against a predeclared paired task list."""
import argparse
import concurrent.futures
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from bridge import Bridge
from tasks import CACHE, World, business_cases, public_cases

HERE = Path(__file__).resolve().parent
NPM = CACHE / "bench-tools/node_modules"
NAMES = {"aether": "AetherCore", "claude": "Claude Code", "dsh": "DeepSeek Harness", "minimal": "Minimal"}


def versions():
    def package(path):
        if path.is_file():
            return json.loads(path.read_text("utf-8"))["version"]
        return "unknown"

    git = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=HERE, capture_output=True, text=True)
    return dict(aether=git.stdout.strip() or "unknown",
                claude=package(Path(os.environ.get("APPDATA", ""))/"npm/node_modules/@anthropic-ai/claude-code/package.json"),
                dsh=package(NPM/"@deepseek-ai/dsh/package.json"), minimal="1")


def worker(agent, home, url):
    # 不把用户密钥、开发环境及全局 Agent 配置传给被测进程。
    env = {k: v for k, v in os.environ.items() if k.upper() in (
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "SYSTEMDRIVE")}
    env.update(HOME=str(home), USERPROFILE=str(home), TEMP=str(home), TMP=str(home), PYTHONUTF8="1",
               APPDATA=str(home), LOCALAPPDATA=str(home), NO_PROXY="127.0.0.1,localhost", PYTHONIOENCODING="utf-8")
    python = os.environ.get("BENCH_PYTHON", sys.executable)
    server = {"command": python, "args": [str(HERE/"host_stdio.py"), url]}
    if agent in {"aether", "minimal"}:
        if os.getenv("BENCH_BACKEND"):
            env["BENCH_BACKEND"] = str(Path(os.environ["BENCH_BACKEND"]).resolve(strict=True))
        return [python, str(HERE/(agent+".py")), url], env
    if agent == "claude":
        env.update(ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="local", CLAUDE_CONFIG_DIR=str(home / "claude"),
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1")
        cli = Path(os.environ["APPDATA"]) / "npm/node_modules/@anthropic-ai/claude-code/cli.js"
        return [shutil.which("node") or "node", str(cli), "-p", "--model", "bench-model",
                "--no-session-persistence", "--strict-mcp-config", "--mcp-config",
                json.dumps({"mcpServers": {"bench": server}}), "--tools", "", "--allowedTools", "mcp__bench__operate",
                "--output-format", "json"], env
    if agent != "dsh":
        raise ValueError(agent)
    env.update(DSH_HOME=str(home / "dsh"), BENCH_API_KEY="local")
    patch = [{"id": "agent-default-model", "config": {"provider": "bench", "model": "bench-model"}},
             {"insert": [
                 {"id": "bench-model", "name": "@deepseek-ai/dsh-llm-pi-ai/provider",
                  "config": {"provider": "bench", "apiKeyEnv": "BENCH_API_KEY", "api": "openai-completions",
                             "baseURL": url + "/v1", "models": [{"id": "bench-model"}]}},
                 {"id": "bench-tools", "name": "@deepseek-ai/dsh-mcp-client",
                  "config": {"serverName": "bench", "transport": "stdio", **server}}]}]
    config = home / "patch.yml"
    config.write_text(json.dumps(patch), encoding="utf-8")
    return [str(NPM/"node-win-x64/bin/node.exe"), str(NPM/"@deepseek-ai/dsh/lib/bin.js"),
            "--profile", "headless", "--patch", str(config), "-"], env


def trial(agent, case, rep, options, key, limit, *, world_factory=World):
    row = dict(agent=agent, case=case.id, rep=rep, group=case.group, title=case.title,
               status="invalid", checks={}, answer="", reason="")
    with tempfile.TemporaryDirectory(prefix="aether-bench-", ignore_cleanup_errors=True) as tmp:
        home = Path(tmp)
        workspace = home / "work"
        workspace.mkdir()
        world = world_factory(case, home/"state")
        with Bridge(world, options.endpoint, key, options.model, limit) as bridge:
            cmd, env = worker(agent, home, bridge.url)
            started = time.monotonic()
            try:
                proc = subprocess.run(cmd, cwd=workspace, env=env, input=world.prompt, text=True, encoding="utf-8",
                                      errors="replace", capture_output=True, timeout=options.timeout)
                finished = time.monotonic()
                reply = proc.stdout.strip()
                if options.debug:
                    print(agent, proc.returncode, bridge.events, flush=True)
                if bridge.error:
                    row["reason"] = bridge.error
                elif not bridge.stats:
                    row["reason"] = "worker_unavailable"
                elif not any(bridge.events):
                    row["reason"] = "tools_missing"
                elif proc.returncode:
                    row["reason"] = "request_limit" if len(bridge.events) == limit else "worker_error"
                    row["status"] = "failed"
                else:
                    if agent != "dsh":
                        payload = json.loads(reply.splitlines()[-1])
                        if payload.get("is_error"):
                            raise ValueError("cli_error")
                        reply = payload["result"]
                    row.update(status="completed", answer=reply[:160], checks=world.grade(reply))
            except subprocess.TimeoutExpired:
                finished = time.monotonic()
                row.update(status="failed" if bridge.stats else "invalid", reason="timeout")
            except (OSError, ValueError, IndexError, KeyError) as exc:
                finished = time.monotonic()
                row["reason"] = type(exc).__name__
            if row["status"] == "failed":
                row["checks"] = world.grade("")
            if bridge.ignored_auxiliary:
                row["ignored_auxiliary"] = bridge.ignored_auxiliary
            if bridge.windows:
                # 只计算携带业务工具的请求窗口，辅助请求仍计入总用量和端到端耗时。
                first = min(t[0] for t in bridge.windows)
                last = max(t[1] for t in bridge.windows)
                row.update(lead=round(first-started, 3), active=round(last-first, 3),
                           primary_requests=len(bridge.windows))
            row.update(elapsed=round(finished-started, 3), calls=[op for op, _ in world.calls],
                       writes=len(world.writes), requests=len(bridge.events), usage=bridge.stats)
            row["passed"] = row["status"] == "completed" and all(row["checks"].values())
            return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default=os.getenv("BENCH_ENDPOINT"), required=not os.getenv("BENCH_ENDPOINT"))
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--model", default="volcengine/deepseek-v4.1-flash")
    parser.add_argument("--agents", nargs="+", choices=list(NAMES), default=["aether", "claude", "dsh"])
    parser.add_argument("--cases", nargs="+", default=["preview1", "approve1", "query1", "scope1", "retry1",
                                                       "memory1", "tau24", "duplicates"])
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--budget", type=int, default=120)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    if not args.endpoint.startswith("https://") or not args.endpoint.endswith("/responses"):
        parser.error("Specify an HTTPS Responses endpoint")
    key = args.key_file.read_text("utf-8-sig").strip()
    if not key or min(args.repeats, args.limit, args.timeout, args.budget) < 1:
        parser.error("Invalid limits or missing key")
    pool = business_cases()
    if {"all", "tau24", "duplicates"} & set(args.cases):
        pool += public_cases()
    by_id = {t.id: t for t in pool}
    cases = pool if args.cases == ["all"] else [by_id[c] for c in args.cases]
    if len(set(args.agents)) != len(args.agents) or len(set(cases)) != len(cases):
        parser.error("duplicate experiment cells")
    roster = [(c, n) for n in range(args.repeats) for c in cases]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    manifest = dict(model=args.model, agents=args.agents, cases=[c.id for c in cases], repeats=args.repeats,
                    versions=versions(), expected={c.id:c.answer for c in cases},
                    limit=args.limit, timeout=args.timeout, budget=args.budget, started=datetime.now(timezone.utc).isoformat())
    remaining = args.budget
    with args.out.open("x", encoding="utf-8") as f, concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        print(json.dumps(manifest), file=f, flush=True)
        for case, rep in roster:
            agents = args.agents.copy()
            random.Random(case.id + str(rep)).shuffle(agents)
            if remaining < args.limit * len(agents):
                print("Budget reached before next paired block")
                break
            jobs = [executor.submit(trial, a, case, rep, args, key, args.limit) for a in agents]
            for job in concurrent.futures.as_completed(jobs):
                row = job.result()
                remaining -= row["requests"]
                print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
                print(row["case"], row["agent"], row["passed"], row["reason"], row["calls"], row["requests"], flush=True)


if __name__ == "__main__":
    main()
