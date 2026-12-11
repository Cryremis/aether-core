from __future__ import annotations

import hashlib
import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any


RUNTIME_STATE_PREFIX = "[当前运行状态，供本轮参考]"


def fingerprint(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def request_prefix(payload: dict[str, Any], deployment: Any) -> dict[str, Any]:
    raw = payload.get("messages", payload.get("input", []))
    messages = list(raw) if isinstance(raw, list) else [{"role": "user", "content": raw}]
    instruction = payload.get("instructions") or payload.get("system")
    if instruction:
        messages.insert(0, {"role": "system", "content": instruction})
    first = messages[0] if messages and isinstance(messages[0], dict) else {}
    return {
        "system_hash": fingerprint(first if first.get("role") in {"system", "developer"} else None),
        "tool_schema_hash": fingerprint(payload.get("tools") or []),
        "message_hashes": [fingerprint(message) for message in messages],
        "request_binding_hash": fingerprint(deployment),
        "runtime_tail": bool(messages and RUNTIME_STATE_PREFIX in json.dumps(messages[-1], ensure_ascii=False)),
    }


def compare_prefix(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    new = current["message_hashes"]
    old = previous["message_hashes"] if previous else []
    shared = next((index for index, pair in enumerate(zip(old, new)) if pair[0] != pair[1]), min(len(old), len(new)))
    index = None
    if previous is None:
        reason = "first_attempt"
    elif previous["request_binding_hash"] != current["request_binding_hash"]:
        reason = "deployment_changed"
    elif previous["system_hash"] != current["system_hash"]:
        reason, index = "system_prompt_changed", 0
    elif previous["tool_schema_hash"] != current["tool_schema_hash"]:
        reason = "tools_changed"
    elif shared == len(old):
        reason = "unchanged" if len(new) == len(old) else "clean_append"
    elif previous.get("runtime_tail") and shared == len(old) - 1:
        reason, index = "runtime_snapshot_changed", shared
    else:
        reason, index = "history_compacted_or_edited", shared
    return {"system_hash": current["system_hash"], "tool_schema_hash": current["tool_schema_hash"],
            "shared_prefix_messages": shared, "prefix_diverged_at_index": index, "divergence_reason": reason}


def normalized_usage(usage: dict[str, Any]) -> dict[str, Any]:
    def number(*values: Any) -> int:
        return next((int(value) for value in values if isinstance(value, (int, float))
                     and not isinstance(value, bool) and 0 <= value < 10**12), 0)

    prompt_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    output_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    output_details = output_details if isinstance(output_details, dict) else {}
    cached = number(prompt_details.get("cached_tokens"), usage.get("cached_tokens"),
                    usage.get("prompt_cache_hit_tokens"), usage.get("cache_read_input_tokens"))
    created = number(usage.get("created_cache_tokens"), usage.get("cache_creation_input_tokens"),
                     prompt_details.get("cache_creation_tokens"))
    # Messages 协议的 input_tokens 只包括未从缓存读取或写入的 token。
    input_tokens = number(usage.get("input_tokens"))
    if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
        input_tokens += cached + created
    prompt = number(usage.get("prompt_tokens"), input_tokens)
    completion = number(usage.get("completion_tokens"), usage.get("output_tokens"))
    reasoning = number(output_details.get("reasoning_tokens"), usage.get("reasoning_tokens"))
    return {"prompt_tokens": prompt, "completion_tokens": completion, "cached_tokens": cached,
            "created_cache_tokens": created, "reasoning_tokens": reasoning,
            "cache_hit_rate": cached / prompt if prompt else 0}


@dataclass
class AttemptTiming:
    db_overhead_ms: float = 0
    start: float = field(default_factory=perf_counter)
    request_started: float | None = None
    request_finished: float | None = None
    reasoning_at: float | None = None
    content_at: float | None = None
    last_output_at: float | None = None
    output_chunks: int = 0
    usage: dict[str, Any] = field(default_factory=dict)

    def observe(self, chunk: dict[str, Any], now: float | None = None) -> None:
        now = perf_counter() if now is None else now
        if isinstance(chunk.get("usage"), dict):
            self.usage.update(chunk["usage"])
        choices = chunk.get("choices") or []
        delta = (choices[0].get("delta") or {}) if choices else {}
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        visible = delta.get("content") or delta.get("tool_calls")
        if reasoning and self.reasoning_at is None:
            self.reasoning_at = now
        if visible and self.content_at is None:
            self.content_at = now
        if reasoning or visible:
            self.last_output_at = now
            self.output_chunks += 1

    def metrics(self) -> dict[str, Any]:
        started = self.request_started if self.request_started is not None else self.start
        ended = self.request_finished if self.request_finished is not None else perf_counter()
        first = min((item for item in (self.reasoning_at, self.content_at) if item is not None), default=None)
        usage = normalized_usage(self.usage)

        def elapsed(at: float | None) -> float | None:
            return round(max(0, at - started) * 1000, 2) if at is not None else None

        intervals = (usage["completion_tokens"] or self.output_chunks) - 1
        made_request = self.request_started is not None or first is not None
        return {**usage, "usage_reported": bool(self.usage), "ttft_ms": elapsed(first),
                "ttft_reasoning_ms": elapsed(self.reasoning_at), "ttft_content_ms": elapsed(self.content_at),
                "tpot_ms": round(max(0, self.last_output_at - first) * 1000 / intervals, 2)
                if first is not None and self.last_output_at is not None and self.output_chunks > 1 and intervals > 0 else None,
                "llm_e2e_ms": elapsed(ended) if made_request else None, "tool_exec_ms": 0,
                "queue_db_overhead_ms": round(self.db_overhead_ms + max(0, (started if made_request else ended) - self.start) * 1000, 2)}


attempt_timing: ContextVar[AttemptTiming | None] = ContextVar("inference_attempt_timing", default=None)
