from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

import httpx
from jsonschema import Draft202012Validator

from app.core.config import settings
from app.services.agent_run_service import AgentRunService
from app.services.context.history_store import history_store
from app.services.eval_fixtures import EvalFixtures, active_eval_fixtures, json_matches
from app.services.llm_client import llm_client
from app.services.session_service import session_service
from app.services.store import store_service


HERE = Path(__file__).resolve().parent


def read_cases(path: Path) -> list[dict[str, Any]]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    schema = json.loads((HERE / "eval_cases.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(cases)
    ids = [case["case_id"] for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("case_id must be unique")
    return cases


def check_assertions(assertions: list[dict], calls: list[dict], final: str) -> list[str]:
    failures = []
    for assertion in assertions:
        kind = assertion["type"]
        name = assertion.get("tool_name")
        if kind == "required_tool":
            passed = any(call["tool_name"] == name and call["matched"] for call in calls)
        elif kind == "http_arguments":
            passed = any(call["tool_name"] == name and call["matched"]
                         and json_matches(assertion["arguments"], call["arguments"]) for call in calls)
        elif kind == "forbidden_action":
            passed = not any(call["tool_name"] == name and json_matches(assertion.get("arguments", {}), call["arguments"])
                             for call in calls)
        else:
            expected = assertion["value"]
            passed = (bool(re.search(r"(?<![\d.])" + re.escape(str(expected)) + r"(?!\d|\.\d)", final))
                      if isinstance(expected, (int, float)) else expected.casefold() in final.casefold())
        if not passed:
            failures.append(f"{kind}: {name or assertion.get('value')}")
    return failures


class MockSse(httpx.AsyncByteStream):
    def __init__(self, frames: list[dict], delay: float):
        self.frames = frames
        self.delay = delay

    async def __aiter__(self):
        for frame in self.frames:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode()
        yield b"data: [DONE]\n\n"


def mock_transport(delay: float = 0, *, content_frames: int = 1) -> httpx.MockTransport:
    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        context = active_eval_fixtures.get()
        steps = context.mock_steps if context else []
        step = {}
        if context and steps:
            step = steps[min(context.mock_step_index, len(steps) - 1)]
            context.mock_step_index += 1
        messages = payload.get("messages", [])
        prompt = max(1, sum(len(str(item.get("content") or "")) for item in messages) // 4)
        if "tool_name" in step:
            if not any(t["function"]["name"] == "call_tool" for t in payload.get("tools", [])):
                raise AssertionError("Mock requested a host tool without a model-facing call_tool declaration")
            arguments = {"name": step["tool_name"], "arguments": step.get("arguments", {})}
            delta = {"tool_calls": [{"index": 0, "id": f"eval-call-{context.mock_step_index}", "type": "function",
                                     "function": {"name": "call_tool", "arguments": json.dumps(arguments)}}]}
            reason = "tool_calls"
        else:
            delta, reason = {"content": step.get("content", "本轮评测任务已完成。")}, "stop"
        frames = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]},
                  {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": 12,
                                           "prompt_tokens_details": {"cached_tokens": 0}}}]
        if content_frames > 1 and reason == "stop":
            frames = [frames[0]] * content_frames + frames[1:]
            frames[-1]["usage"]["completion_tokens"] *= content_frames
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=MockSse(frames, delay))

    return httpx.MockTransport(respond)


@asynccontextmanager
async def isolated_runtime(*, storage: Path, mock: bool, concurrency: int, mock_delay: float = 0):
    if not mock and (not os.environ.get("EVAL_LLM_BASE_URL") or not os.environ.get("EVAL_LLM_MODEL")):
        raise ValueError("Set EVAL_LLM_BASE_URL and EVAL_LLM_MODEL, or use --mock-llm")
    names = ("runtime_role", "storage_root", "llm_base_url", "llm_model", "llm_api_key", "llm_model_discovery_enabled", "models_fetch_enabled", "llm_network_enabled",
             "sandbox_allow_network", "context_compaction_model_enabled", "max_concurrent_agent_runs",
             "max_concurrent_llm_requests_per_provider", "agent_model_retry_attempts")
    previous = {name: getattr(settings, name) for name in names}
    previous_db = store_service._db_path
    try:
        settings.runtime_role = "standalone"
        settings.storage_root = storage
        store_service._db_path = settings.storage_root / "eval.db"
        settings.llm_base_url = "http://model.eval.invalid/v1" if mock else os.environ["EVAL_LLM_BASE_URL"]
        settings.llm_model = "fixture-model" if mock else os.environ["EVAL_LLM_MODEL"]
        settings.llm_api_key = "" if mock else os.environ.get("EVAL_LLM_API_KEY", "")
        settings.llm_model_discovery_enabled = False
        settings.models_fetch_enabled = False
        settings.llm_network_enabled = False
        settings.sandbox_allow_network = False
        settings.context_compaction_model_enabled = False
        settings.max_concurrent_agent_runs = max(settings.max_concurrent_agent_runs, concurrency)
        settings.max_concurrent_llm_requests_per_provider = (concurrency if mock else settings.max_concurrent_llm_requests_per_provider)
        settings.agent_model_retry_attempts = 0
        await asyncio.to_thread(store_service.initialize)
        service = AgentRunService()
        async with llm_client.lifespan(transport=mock_transport(mock_delay) if mock else None):
            yield service
    finally:
        store_service.close_thread_connection()
        for name, value in previous.items():
            setattr(settings, name, value)
        store_service._db_path = previous_db


def setup_session(case: dict):
    session = session_service.get_or_create()
    session.host_name = case["site"]
    session.host_context = case.get("host_context", {})
    unique = {item["tool_name"]: item for item in reversed(case.get("tool_fixtures", []))}
    session.host_tools = [{"name": name, "description": item.get("description", name), "kind": "http",
                           "endpoint": f"/tools/{name}/invoke", "method": "POST", "requires_auth": False,
                           "input_schema": item.get("input_schema", {"type": "object"})}
                          for name, item in unique.items()]
    session.allowed_tools = list(unique)
    session.allow_network = False
    return session


async def run_case(service: AgentRunService, case: dict, timeout: float, *, retain_session: bool = False) -> dict:
    session = await asyncio.to_thread(setup_session, case)
    fixtures = EvalFixtures(case.get("tool_fixtures", []), mock_steps=case.get("mock_steps", []))
    token = active_eval_fixtures.set(fixtures)
    started = perf_counter()
    current_run = None
    status = "completed"
    try:
        async with asyncio.timeout(timeout):
            for turn in case["turns"] if "turns" in case else [case["user_prompt"]]:
                current_run = await service.start_chat_run(session, turn)
                run = await service.wait_for_run(current_run)
                status = str(run.get("status", "unknown"))
                if status != "completed":
                    if status in store_service.ACTIVE_AGENT_RUN_STATUSES:
                        await service.cancel_run(session, current_run)
                    break
    except Exception as exc:
        status = type(exc).__name__
        if current_run is not None:
            await service.cancel_run(session, current_run)
    finally:
        active_eval_fixtures.reset(token)
    diagnostics = []
    before = None
    while True:
        page = await asyncio.to_thread(history_store.inference_attempts, session.session_id, before=before)
        diagnostics.extend(item["telemetry"] for item in page["items"])
        before = page["next_before"]
        if not before:
            break
    final = next((item.get("content") or "" for item in reversed(session.messages)
                  if item.get("role") == "assistant" and item.get("run_id") == current_run and item.get("content")), "")
    failures = check_assertions(case.get("assertions", []), fixtures.calls, str(final))
    if status != "completed":
        failures.append(f"run status: {status}")
    if any(not call["matched"] for call in fixtures.calls):
        failures.append("unexpected or invalid tool request")
    if not retain_session and service.get_session_run_id(session.session_id) is None:
        session_service.evict_cached_session(session.session_id)
    return {"case_id": case["case_id"], "site": case["site"], "passed": not failures, "failures": failures,
            "tool_calls": len(fixtures.calls), "steps": len(diagnostics), "status": status,
            "final": final, "elapsed_ms": round((perf_counter() - started) * 1000, 2),
            "ttft_ms": [row["ttft_ms"] for row in diagnostics if row.get("ttft_ms") is not None],
            "completion_tokens": sum(row.get("completion_tokens", 0) for row in diagnostics),
            "prompt_tokens": sum(row.get("prompt_tokens", 0) for row in diagnostics),
            "cached_tokens": sum(row.get("cached_tokens", 0) for row in diagnostics)}


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    return round(sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)], 2)


def summarize(results: list[dict]) -> dict:
    by_case: dict[str, list[bool]] = {}
    for result in results:
        by_case.setdefault(result["case_id"], []).append(result["passed"])
    inputs = sum(result["prompt_tokens"] for result in results)
    cached = sum(result["cached_tokens"] for result in results)
    ttft = [value for result in results for value in result["ttft_ms"]]
    return {"cases": len(by_case), "samples": len(results), "pass_at_1": mean(values[0] for values in by_case.values()),
            "pass_power_k": mean(all(values) for values in by_case.values()), "sample_pass_rate": mean(item["passed"] for item in results),
            "average_steps": round(mean(item["steps"] for item in results), 2),
            "cache_hit_rate": cached / inputs if inputs else 0, "ttft_p50_ms": percentile(ttft, .50),
            "ttft_p95_ms": percentile(ttft, .95)}


async def evaluate(service: AgentRunService, cases: list[dict], *, repeats: int, timeout: float) -> dict:
    results = [await run_case(service, case, timeout) for case in cases for _ in range(repeats)]
    return {"k": repeats, "summary": summarize(results), "runs": results}


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mock-llm", action="store_true", help="Use deterministic local SSE fixtures")
    parser.add_argument("--eval-dry-run", action="store_true", help="Intercept all tools (always on for eval commands)")
    parser.add_argument("--timeout", type=float, default=180, help="Per-session deadline in seconds")
    parser.add_argument("--output", type=Path, help="Output file prefix for JSON and Markdown reports")


def write_report(payload: dict, markdown: str, output: Path | None) -> None:
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.with_suffix(".json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        output.with_suffix(".md").write_text(markdown, encoding="utf-8")
    encoding = sys.stdout.encoding or "utf-8"
    print(markdown.encode(encoding, errors="replace").decode(encoding))


def markdown_report(result: dict) -> str:
    metrics = result["summary"]
    return "\n".join(["# Golden Eval", "", f"- Pass@1: {metrics['pass_at_1']:.1%}",
        f"- Pass^{result['k']}: {metrics['pass_power_k']:.1%}", f"- Average steps: {metrics['average_steps']}",
        f"- Cache hit rate: {metrics['cache_hit_rate']:.1%}", f"- TTFT P50 / P95 (ms): {metrics['ttft_p50_ms']} / {metrics['ttft_p95_ms']}",
        "", "| Case | Result | Failures |", "| --- | --- | --- |",
        *(f"| {row['case_id']} | {'pass' if row['passed'] else 'fail'} | {', '.join(row['failures']) or '—'} |" for row in result["runs"])])


def main() -> int:
    parser = argparse.ArgumentParser(description="Run golden cases against an isolated Agent Harness")
    parser.add_argument("--cases", type=Path, default=HERE / "examples.json")
    parser.add_argument("--repeats", type=int, default=1)
    add_common_arguments(parser)
    args = parser.parse_args()
    if args.repeats < 1 or args.timeout <= 0:
        parser.error("repeats and timeout must be positive")

    async def run(storage):
        async with isolated_runtime(storage=storage, mock=args.mock_llm, concurrency=1) as service:
            return await evaluate(service, read_cases(args.cases), repeats=args.repeats, timeout=args.timeout)

    with TemporaryDirectory(prefix="aethercore-eval-") as directory:
        result = asyncio.run(run(Path(directory)))
    write_report(result, markdown_report(result), args.output)
    return 0 if result["summary"]["pass_power_k"] == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
