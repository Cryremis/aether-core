"""按消息来源规划可重建的文本窗口，不依据用户输入中的关键词判断重要性。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from app.services.context.message_groups import api_groups, latest_user_message


def real_user(message: dict) -> bool:
    return latest_user_message([message]) is not None


@dataclass
class Retention:
    required: list[dict]
    optional: list[dict]
    history: list[dict]

    def fit(self, head: list[dict], estimate: Callable, budget: int) -> list[dict]:
        """整条取舍；编译器是最终预算依据，二分避免逐条编译长历史。"""
        required = {id(item) for item in self.required}

        optional = self.optional

        def build(count):
            selected = required.union(id(item) for item in optional[:count])
            items = [m for m in self.history if id(m) in selected]
            return [*(m for m in items if m.get("role") == "system"), *head,
                    *(m for m in items if m.get("role") != "system")]

        full = build(len(self.optional))
        if estimate(full) <= budget:
            return full
        # 单个超大历史输入不能阻塞之后所有更短的修订。以实际编译成本验收每批，
        # 超限就拆分，完整保留能放下的项。预算耗尽时停止遍历。
        chosen = build(0)
        remaining = budget - estimate(chosen)
        if remaining <= 0:
            return chosen
        from app.services.context.token_estimation import TokenEstimator
        estimator = TokenEstimator()
        candidates = []
        for item in self.optional:
            cost = max(1, estimator.estimate_message_tokens(item))
            if cost <= remaining:
                candidates.append(item)
                remaining -= cost
        optional = candidates
        lo, hi = 0, len(optional) + 1
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if estimate(build(mid)) <= budget:
                lo = mid
            else:
                hi = mid
        return build(lo)


def retention(messages: list[dict], pinned: list[dict]) -> Retention:
    latest = latest_user_message(messages)
    required = [m for m in pinned if any(m is item for item in messages)]
    users, skills, answers = [], [], []
    for m in messages:
        if m.get("projection_only") or m.get("is_boundary_marker") or m.get("ephemeral"):
            continue
        if real_user(m) and m is not latest:
            users.append(m)
        elif m.get("kind") == "skill_context":
            skills.append(m)
        elif (not m.get("provider_payload") and m.get("role") == "assistant" and m.get("content") and not m.get("tool_calls")
              and not m.get("is_compact_summary") and m.get("status") != "incomplete"):
            answers.append(m)
    # 优先保留任务起点和最新修订。独立回答可保留，不能拆分工具调用与回执。
    optional = users[:1] + users[:0:-1] + skills[::-1] + answers[-1:]
    return Retention(required, optional, messages)


def history_for_summary(messages: list[dict]) -> list[dict]:
    """交接需要看到用户与助手的完整往来，保留的用户消息也为归纳提供语境。"""
    return [m for group in api_groups(messages) for m in group
            if not m.get("is_boundary_marker") and not m.get("projection_only")
            and m.get("role") != "system" and m.get("kind") not in {"context_budget", "runtime_snapshot"}]


def restore_latest_exchange(history: list[dict], candidate: list[dict], estimate: Callable, budget: int) -> list[dict]:
    """工具循环中保留刚收到的整组回执，避免把实际执行状态完全交给摘要推断。"""
    group = next((items for items in reversed(api_groups(history))
                  if any(m.get("role") in {"user", "assistant", "tool"} for m in items)), [])
    exchange = [m for m in group if m.get("role") in {"assistant", "tool"} and not m.get("projection_only")]
    if not exchange or exchange[-1].get("role") != "tool" or any(m.get("provider_payload") for m in exchange):
        return candidate
    calls = {call.get("id") for m in exchange for call in m.get("tool_calls") or []}
    if not calls or calls != {m.get("tool_call_id") for m in exchange if m.get("role") == "tool"}:
        return candidate
    restored = [*candidate, *exchange]
    return restored if estimate(restored) <= budget else candidate


def visible_history(history: list[dict], request: list[dict]) -> list[dict]:
    """无 ID 的旧记录只匹配本条。不能因一条旧记录而放开整个会话的可见性。"""
    ids = {m["message_id"] for m in request if m.get("message_id")}
    legacy = [m for m in request if not m.get("message_id") and m.get("role") != "system"
              and m.get("kind") != "request_runtime_state"]
    if legacy:
        # normalize_session 可能为旧消息补齐这些元数据。业务字段（含 subagent_id）必须一致。
        from collections import Counter
        from app.services.context.history_store import message_digest
        from app.services.context.message_adapter import context_message_adapter

        def key(m):
            normalized = m if m.get("message_id") else context_message_adapter.ensure_runtime_metadata(m)
            return message_digest({k: v for k, v in normalized.items()
                                   if k not in {"timestamp", "turn_index", "message_id"}})

        remaining = Counter(key(m) for m in legacy)
        for m in history:
            if m.get("message_id") in ids:
                continue
            digest = key(m)
            if remaining[digest]:
                ids.add(m["message_id"])
                remaining[digest] -= 1
    return [m for m in history if m.get("message_id") in ids]
