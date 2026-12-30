"""Run pinned τ² Retail on the official state machine, simulator and evaluator."""
import argparse
import asyncio
import concurrent.futures
import json
import logging
import os
import queue
import random
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from unittest.mock import patch

import httpx

from ablate import MODEL, FORMAT, RULE
from bridge import convert, encode, render

REV = "9daa383b5fe51615248e320759c86a9e100ba5fa"
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ.setdefault("TAU2_DATA_DIR", str(Path(__file__).resolve().parents[1]/".runtime/bench-tau2/data"))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--endpoint", required=True)
    p.add_argument("--key-file", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--agents", nargs="+", choices=["standard", "base", "both", "aether", "claude", "dsh"], default=["base", "both"])
    p.add_argument("--workers", type=int, default=10)
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--budget", type=int, default=5000)
    p.add_argument("--ids", nargs="+")
    p.add_argument("--direct", action="store_true", help="Translate CLI operate calls to the official function schemas")
    p.add_argument("--model", default=MODEL)
    args = p.parse_args()
    if not args.endpoint.startswith("https://") or not args.endpoint.endswith("/responses"):
        p.error("HTTPS Responses endpoint required")
    if min(args.budget, args.limit, args.workers) < 1:
        p.error("positive limits required")
    checkout = Path(os.environ["TAU2_DATA_DIR"]).resolve().parent
    if subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip() != REV:
        p.error("τ² source revision mismatch")
    from loguru import logger
    logger.remove()
    from tau2 import TextRunConfig
    import tau2
    if not Path(tau2.__file__).resolve().is_relative_to(checkout):
        p.error("Use the editable install from the pinned τ² checkout")
    from tau2.run import get_tasks, build_orchestrator, run_simulation
    from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, MultiToolMessage
    from tau2.utils import llm_utils
    from litellm import ModelResponse
    sys.path.append(str(Path(sys.base_prefix)/"Lib/site-packages"))
    from aether import isolated_runtime, active_eval_fixtures, ToolExecutionResult, setup_session
    from eval import runner
    from app.services.tool_service import tool_service
    logging.disable(logging.CRITICAL)
    cfg = TextRunConfig(domain="retail", llm_agent="openai/agent", llm_user="openai/customer",
                        agent="llm_agent", communicate_scoring={"scorer": "substring"})
    tasks = get_tasks("retail", task_ids=args.ids)
    rng = random.Random(1222)
    rng.shuffle(tasks)
    jobs = [(t, a) for t in tasks for a in rng.sample(args.agents, len(args.agents))]
    clients = {"aether", "claude", "dsh"}
    reserved = args.limit * sum(a in clients for _, a in jobs)
    if reserved >= args.budget:
        p.error("reserve enough budget for simulator and clients")
    local = threading.local()
    lock = threading.Lock()
    count = 0
    key = args.key_file.read_text("utf-8-sig").strip()

    def request(h, items, tools, role):
        nonlocal count
        with lock:
            if count >= args.budget-reserved or h.row["requests"] >= args.limit:
                h.row["error"] = "budget" if count >= args.budget-reserved else "limit"
                raise RuntimeError("limit")
            count += 1
            h.row["requests"] += 1
        r = client.post(args.endpoint, json=dict(model=args.model, input=items, tools=tools,
                        max_output_tokens=2048, stream=False, thinking={"type": "disabled"}))
        if r.status_code != 200:
            h.row["error"] = "http"+str(r.status_code)
        r.raise_for_status()
        data = r.json()
        u = data["usage"]
        h.row["usage"].append(dict(model=data["model"], role=role, inp=u["input_tokens"], out=u["output_tokens"]))
        return data

    def complete(model, messages, tools=None, **kwargs):
        # 原版模拟用户和参考 Agent 仍由 τ² 构造消息，只替换推理传输。
        items, _ = convert({"messages": messages})
        functions = [dict(type="function", **t["function"]) for t in tools or []]
        role = "user" if "customer" in model else "agent" if model.endswith("/agent") else "judge"
        data = request(local.h, items, functions, role)
        return ModelResponse(**json.loads(render(data, False, False)))

    async def handle(req):
        h = active_eval_fixtures.get()
        try:
            body = json.loads(req.content)
            items, tools = convert(body)
            items[0]["content"] += "\n"+h.policy
            if h.variant == "both":
                items[0]["content"] = items[0]["content"].replace(RULE, FORMAT)
                tools = h.functions
                for item in items:
                    if item.get("type") == "function_call" and item["name"] == "call_tool":
                        inner = json.loads(item["arguments"])
                        item.update(name=inner["name"], arguments=encode(inner["arguments"]))
            data = await asyncio.to_thread(request, h, items, tools, "agent")
            for item in data["output"]:
                if item["type"] == "function_call":
                    if item["name"] not in {t["name"] for t in tools}:
                        raise ValueError("undeclared tool")
                    if h.variant == "both":
                        item.update(name="call_tool", arguments=encode(dict(name=item["name"],
                                    arguments=json.loads(item["arguments"]))))
            return httpx.Response(200, text=render(data, False, body.get("stream", False)),
                                  headers={"content-type": "text/event-stream"})
        except Exception as exc:
            h.row["error"] = h.row["error"] or type(exc).__name__
            return httpx.Response(400, json={"error": {"message": "model failure"}})

    async def execute(session, tool_name, arguments, **kwargs):
        # 只转发到当前 τ² 会话，不接触真实宿主或命令环境。
        h = active_eval_fixtures.get()
        if tool_name not in h.names:
            return h.invoke(tool_name, arguments)
        async with h.serial:
            future = concurrent.futures.Future()
            call = ToolCall(id=kwargs.get("tool_call_id") or "r"+str(h.row["requests"]),
                            name=tool_name, arguments=arguments)
            h.outgoing.put((AssistantMessage(role="assistant", tool_calls=[call]), future))
            response = await asyncio.wrap_future(future)
            if response.error:
                return ToolExecutionResult.failure("retail", "error", code="invalid", message=response.content or "error")
            return ToolExecutionResult.success("retail", "OK", {"body": response.content})

    class Dialogue:
        def __init__(self, task, variant):
            self.row = dict(case=task.id, agent=variant, requests=0, usage=[], error="", reward=None)
            self.variant = variant
            self.outgoing = queue.Queue()
            self.serial = asyncio.Lock()
            self.pending = self.running = self.session = None

        def invoke(self, name, arguments, *, validation_error=None):
            return ToolExecutionResult.failure("retail", "invalid", code="invalid", message=validation_error or name)

        async def turn(self, content):
            token = active_eval_fixtures.set(self)
            try:
                if self.session is None:
                    fixtures = [dict(tool_name=f["name"], description=f.get("description", ""),
                                     input_schema=f["parameters"]) for f in self.functions]
                    self.session = await asyncio.to_thread(setup_session, {"site": "retail", "tool_fixtures": fixtures})
                rid = await self.service.start_chat_run(self.session, content)
                run = await self.service.wait_for_run(rid)
                if run["status"] != "completed":
                    raise RuntimeError("run")
                answer = next(m["content"] for m in reversed(self.session.messages) if m.get("role") == "assistant"
                              and m.get("run_id") == rid and m.get("content"))
                self.outgoing.put((AssistantMessage(role="assistant", content=answer), None))
            except Exception as exc:
                self.outgoing.put((exc, None))
            finally:
                active_eval_fixtures.reset(token)

        def step(self, message, state):
            if isinstance(message, (ToolMessage, MultiToolMessage)):
                self.pending.set_result(message.tool_messages[0] if isinstance(message, MultiToolMessage) else message)
            else:
                self.running = asyncio.run_coroutine_threadsafe(self.turn(message.content), self.loop)
            reply, self.pending = self.outgoing.get(timeout=180)
            if isinstance(reply, Exception):
                raise reply
            return reply, state

        def simulate(self, task):
            start = time.monotonic()
            local.h = self
            live = None
            try:
                orch = build_orchestrator(cfg, task, seed=1222)
                if self.variant in clients:
                    from retail_cli import LiveRetail
                    live = LiveRetail(orch, self.variant, args, key)
                    orch.agent.generate_next_message = live.step
                elif self.variant != "standard":
                    self.functions = [dict(type="function", **t.openai_schema["function"]) for t in orch.agent.tools]
                    self.names = {f["name"] for f in self.functions}
                    self.policy = orch.agent.system_prompt + "\nAvailable retail tools:\n" + encode(self.functions)
                    orch.agent.generate_next_message = self.step
                sim = run_simulation(orch)
                info = sim.reward_info
                self.row.update(reward=info.reward, termination=sim.termination_reason.value,
                                breakdown=info.reward_breakdown, steps=len(sim.messages),
                                tools=[call.name for m in sim.messages for call in getattr(m, "tool_calls", None) or []])
            except Exception as e:
                self.row["error"] = self.row["error"] or type(e).__name__
                if args.ids and len(args.ids) < 4:
                    print(type(e).__name__, [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(e.__traceback__)[-6:]])
            finally:
                if live:
                    live.finish(self.row)
                if self.pending and not self.pending.done():
                    self.pending.cancel()
                if self.running:
                    self.running.cancel()
            self.row["elapsed"] = round(time.monotonic()-start, 2)
            return self.row

    async def batch(root):
        async with isolated_runtime(storage=root, mock=True, concurrency=args.workers) as service:
            sem = asyncio.Semaphore(args.workers)
            finished = 0

            async def run(task, variant):
                nonlocal finished
                async with sem:
                    if count >= args.budget-reserved:
                        return
                    h = Dialogue(task, variant)
                    h.loop, h.service = asyncio.get_running_loop(), service
                    row = await h.loop.run_in_executor(pool, h.simulate, task)
                    out.write(encode(row)+"\n")
                    out.flush()
                    finished += 1
                    if finished <= 6 or finished % 10 == 0 or finished == len(jobs):
                        print(finished, len(jobs), count, variant, task.id, row["error"], row["reward"], flush=True)

            await asyncio.gather(*(run(*job) for job in jobs))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
            httpx.Client(headers={"Authorization": "Bearer "+key}, timeout=65, trust_env=False) as client, \
            concurrent.futures.ThreadPoolExecutor(args.workers) as pool, args.out.open("x", encoding="utf-8") as out, \
            patch.object(runner, "mock_transport", lambda d: httpx.MockTransport(handle)), \
            patch.object(tool_service, "execute", execute), patch.object(llm_utils, "completion", complete):
        out.write(encode(dict(rev=REV, cases=[t.id for t in tasks], agents=args.agents, seed=1222,
                              budget=args.budget, limit=args.limit, model=args.model, communication="substring",
                              domain="retail", workers=args.workers, direct=args.direct))+"\n")
        asyncio.run(batch(Path(tmp)))


if __name__ == "__main__":
    main()
