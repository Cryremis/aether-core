"""One ordered stream of item operations for execution, resume and SSE."""
from __future__ import annotations

import json

from app.services.context.history_store import PRIVATE_READ_TOOLS


NOTICES = {
    "context_compacted": "上下文已压缩",
    "context_recovered": "上下文已恢复",
    "context_blocked": "上下文已阻塞",
    "context_warning": "上下文接近上限",
    "runtime_created": "沙箱已创建",
    "runtime_recreated": "沙箱已重建",
    "skill_injected": "Skill 已注入",
}


def notice(kind, key, data):
    detail = data.get("message") or data.get("reason") or ""
    if kind == "context_compacted":
        detail = f"输入估算 {int(data['tokens_before']):,} → {int(data['tokens_after']):,} tokens"
    elif kind == "skill_injected":
        detail = data["name"]
    return {"kind": "runtime_notice", "id": key, "eventType": kind, "title": NOTICES[kind], "detail": detail}


def operations(event):
    data = event.payload
    name = data.get("tool_name")
    if name == "suggest_memory":
        return []
    kind = event.type
    at = event.timestamp.isoformat()
    part = event.part_id or data.get("part_id")
    tool = data.get("id")
    changes = []
    if kind == "message_committed" and data.get("preceding_segment"):
        changes.append({"seal": data["preceding_segment"]})
    elif kind in {"content_delta", "reasoning_delta"}:
        category = kind.removesuffix("_delta")
        changes.append({"id": part or f"{event.run_id}-{category}-{data.get('round', 0)}",
                        "kind": category, "append": "content", "text": data.get("delta") or "",
                        "at": at, "set": {"status": "streaming"}})
    elif kind == "content_completed":
        changes.append({"id": part, "set": {"status": "incomplete" if data.get("status") == "incomplete" else "done"}})
    elif kind == "reasoning_completed":
        changes.append({"id": part, "set": {"status": "completed", "ended_at": at}})
    elif kind == "tool_started":
        display = data.get("tool_display") or {}
        changes.append({"id": tool, "kind": "tool", "set": {
            "toolName": name, "title": display.get("title") or name, "meta": display.get("meta") or "tool",
            "argumentsText": json.dumps(data.get("input") or {}, ensure_ascii=False, indent=2),
            "outputText": "", "status": "running"}})
    elif kind == "tool_output_delta":
        changes.append({"id": tool, "append": "liveOutputText", "text": data.get("text") or "", "limit": 65536})
    elif kind == "tool_finished":
        output = data.get("output", "")
        result = data.get("result") or {}
        aborted = (isinstance(result, dict) and result.get("status") == "aborted"
                   or isinstance(output, dict) and output.get("aborted"))
        if name in PRIVATE_READ_TOOLS:
            output = "历史查询结果仅本轮可用，需要时请重新检索。"
        changes.append({"id": tool, "set": {
            "status": "aborted" if aborted else "done", "liveOutputText": "",
            "outputText": output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, indent=2)}})
    elif kind == "completed" and data.get("final_answer_id"):
        changes.append({"id": data["final_part_id"], "set": {"finalAnswerId": data["final_answer_id"]}})
    elif kind == "aborted" or (kind == "completed" and str(data.get("subtype")).startswith(("aborted", "error", "timeout"))):
        changes.append({"stop": True})
    elif kind in NOTICES:
        key = data.get("compaction_id") or part
        changes.append({"id": key, "kind": "runtime_notice", "set": notice(kind, key, data)})
    return changes


def apply(blocks, event):
    for change in operations(event):
        if change.get("seal"):
            blocks.clear()
            continue
        if change.get("stop"):
            for block in blocks:
                if block.get("status") in {"streaming", "running"}:
                    block["status"] = "aborted"
            continue
        key = change["id"]
        block = next((b for b in reversed(blocks) if b.get("id") == key), None)
        if block is None:
            if not change.get("kind"):
                continue
            block = {"id": key, "kind": change["kind"]}
            if change["kind"] == "reasoning":
                block["started_at"] = change["at"]
            blocks.append(block)
        block.update(change.get("set", {}))
        if field := change.get("append"):
            value = block.get(field, "") + change["text"]
            block[field] = value[-change["limit"]:] if "limit" in change else value
