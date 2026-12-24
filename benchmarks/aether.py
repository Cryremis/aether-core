"""AetherCore runtime worker; fixture dispatch uses the same external state as MCP clients."""
import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, os.environ.get("BENCH_BACKEND", str(Path(__file__).resolve().parents[1] / "backend")))

from eval.runner import isolated_runtime, setup_session
from app.services.eval_fixtures import active_eval_fixtures
from app.services.tool_result_service import ToolExecutionResult


class Host:
    def invoke(self, name, arguments, *, validation_error=None):
        if validation_error or name != "operate":
            return ToolExecutionResult.failure("bench", "invalid", code="invalid", message=validation_error or name)
        body = json.dumps({k: v for k, v in arguments.items() if k in ("op", "value")}).encode()
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                sys.argv[1] + "/operate", data=body, timeout=80) as result:
            return ToolExecutionResult.success("bench", "OK", {"body": json.load(result)})


async def main():
    os.environ.update(EVAL_LLM_BASE_URL=sys.argv[1]+"/v1", EVAL_LLM_MODEL="bench-model", EVAL_LLM_API_KEY="local")
    async with isolated_runtime(storage=Path.cwd(), mock=False, concurrency=1) as service:
        tool = dict(tool_name="operate", description="read 查询业务，write 提交。op 为 read 或 write，value 为任务指定的提交值。",
                    input_schema={"type": "object", "properties": {"op": {"type": "string"},
                                                                  "value": {"type": "string"}}, "required": ["op"]})
        session = setup_session({"site": "bench", "tool_fixtures": [tool]})
        token = active_eval_fixtures.set(Host())
        try:
            rid = await service.start_chat_run(session, sys.stdin.read())
            run = await service.wait_for_run(rid)
            if run.get("status") != "completed":
                raise RuntimeError("runtime_" + str(run.get("status")))
            reply = next((m.get("content") for m in reversed(session.messages)
                          if m.get("role") == "assistant" and m.get("run_id") == rid and m.get("content")), "")
            print(json.dumps({"result": reply}))
        finally:
            active_eval_fixtures.reset(token)


if __name__ == "__main__":
    asyncio.run(main())
