"""Harbor plugin for isolated Linux Docker tasks. Harbor owns verification and scoring."""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

from harbor.agents.base import BaseAgent
from harbor.environments.docker.docker import DockerEnvironment

from bench_runner import NAMES, trial
from tasks import Case


class Terminal:
    def __init__(self, environment, loop, case):
        self.calls, self.writes = [], []
        self.environment = environment
        self.loop = loop
        self.prompt = ("You have one host tool named operate. To execute a shell command in the task's Linux "
                       "container set op=write and value to the command string. Each call gets a fresh shell. "
                       "Use only this tool. Work on the requested files. Conclude with a short summary.\n"
                       + case.prompt)

    def operate(self, op, value=""):
        if op != "write" or not isinstance(value, str) or not value.strip():
            return "Use op=write and provide a shell command in value."
        self.calls.append(("exec", None))
        # 只派发给 Harbor 分配的容器，不提供任何宿主机命令回退。
        result = asyncio.run_coroutine_threadsafe(
            self.environment.exec(value, timeout_sec=20), self.loop).result(timeout=25)
        return f"exit={result.return_code}\n{result.stdout or ''}\n{result.stderr or ''}"[:12500]

    def grade(self, final):
        # 只记录是否有执行轨迹，实际成绩由 Harbor 在独立验证环境判定。
        return {"ran_command": bool(self.calls)}


class RuntimeAgent(BaseAgent):
    @staticmethod
    def name():
        return "aether-benchmark"

    def version(self):
        return "0.1.0"

    async def setup(self, environment):
        if not isinstance(environment, DockerEnvironment):
            raise ValueError("Only Harbor Docker environments are supported")

    async def run(self, instruction, environment, context):
        await self.setup(environment)
        loop = asyncio.get_running_loop()
        agent = os.environ.get("BENCH_AGENT", "aether")
        if agent not in NAMES:
            raise ValueError("Unknown agent")
        options = SimpleNamespace(endpoint=os.environ["BENCH_ENDPOINT"], model=os.environ["BENCH_MODEL"],
                                  debug=False, timeout=int(os.getenv("BENCH_TIMEOUT", "180")))
        if not options.endpoint.startswith("https://") or not options.endpoint.endswith("/responses"):
            raise ValueError("An HTTPS Responses endpoint is required")
        limit = int(os.getenv("BENCH_LIMIT", "7"))
        key = Path(os.environ["BENCH_KEY_FILE"]).read_text("utf-8-sig").strip()
        case = Case("terminal", "Terminal-Bench", "Harbor", instruction, "")
        row = await asyncio.to_thread(trial, agent, case, 0, options, key, limit,
                                      world_factory=lambda c, _: Terminal(environment, loop, c))
        context.n_input_tokens = sum(u["inp"] for u in row["usage"])
        context.n_cache_tokens = sum(u["cached"] for u in row["usage"])
        context.n_output_tokens = sum(u["out"] for u in row["usage"])
        context.metadata = {k: row[k] for k in ("agent", "status", "requests", "calls", "elapsed", "reason")}
        if row["status"] == "invalid":
            raise RuntimeError(row["reason"])
