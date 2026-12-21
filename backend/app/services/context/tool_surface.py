"""Keep provider declarations independent of late-bound tool definitions."""
from __future__ import annotations

import json
from dataclasses import replace

from app.core.config import settings
from app.services.skill_tools import DEFINITIONS, visible_schemas
from app.services.tool_display_service import tool_display_service

CALL = {
    "type": "function",
    "function": {
        "name": "call_tool",
        "description": "调用已发现的宿主、MCP 或技能工具。用 discover_tools 查询当前参数定义。",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
            "required": ["name", "arguments"], "additionalProperties": False,
        },
    },
}


def surface(catalog):
    direct, deferred = [], {}
    for schema in catalog.schemas:
        name = schema["function"]["name"]
        if name in catalog.host_descriptors_by_name or name in DEFINITIONS:
            deferred[name] = schema["function"]
        else:
            direct.append(schema)
    if deferred or any(s["function"]["name"] == "discover_tools" for s in direct):
        direct.append(CALL)
    return direct, deferred


def dispatch(name, arguments, direct, deferred):
    clean, note = tool_display_service.split_arguments(name, arguments, direct)
    if name != "call_tool":
        if name in deferred:
            raise ValueError("动态工具请使用 call_tool 调用")
        return name, clean, note
    target = clean.get("name")
    if not isinstance(target, str) or target not in deferred:
        raise ValueError("当前工具不可用，请重新查询 discover_tools")
    if set(clean) != {"name", "arguments"} or not isinstance(clean["arguments"], dict):
        raise ValueError("call_tool 需要 name 和对象类型的 arguments")
    return target, clean["arguments"], note


def listing(direct, deferred):
    if not deferred:
        return ""
    names = sorted(deferred)
    if not any(item["function"]["name"] == "discover_tools" for item in direct):
        return "可通过 call_tool 调用：" + json.dumps(
            [deferred[name] for name in names], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
    from app.services.context.inference_telemetry import fingerprint
    version = fingerprint(deferred)[:12]
    return f"可通过 call_tool 调用的动态工具（版本 {version}，使用 discover_tools 查询定义）：" + ", ".join(names)


def budget_tools(session, tools):
    from app.services.tool_service import tool_service
    if not settings.context_agent_budget_enabled:
        return [tool for tool in tools if tool["function"]["name"] not in {"context_compact", "get_context_remaining"}]
    if session.allowed_tools is not None and "context_compact" not in session.allowed_tools:
        return tools
    if any(tool.get("function", {}).get("name") == "context_compact" for tool in tools):
        return tools
    compact_schema = tool_service.get_context_compact_schema()
    return [*tools, compact_schema]


def compile_catalog(session, snapshot):
    from app.services.prompt_service import prompt_service

    catalog = replace(snapshot, schemas=tuple(visible_schemas(session, snapshot.schemas)))
    direct, deferred = surface(catalog)
    direct = budget_tools(session, direct)
    schemas = prompt_service.canonical_tools(tool_display_service.annotate_schemas(direct))
    return catalog, direct, deferred, schemas
