from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from app.services.tool_result_service import ToolExecutionResult


def json_matches(expected: Any, actual: Any) -> bool:
    """对象按字段匹配，数组保持顺序和长度，布尔值与数字严格区分。"""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(key in actual and json_matches(value, actual[key])
                                                for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(
            json_matches(left, right) for left, right in zip(expected, actual))
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    return expected == actual


@dataclass
class EvalFixtures:
    fixtures: list[dict[str, Any]]
    calls: list[dict[str, Any]] = field(default_factory=list)
    mock_steps: list[dict[str, Any]] = field(default_factory=list)
    mock_step_index: int = 0

    def invoke(self, name: str, arguments: dict[str, Any], *, validation_error: str | None = None) -> ToolExecutionResult:
        match = next((fixture for fixture in self.fixtures if fixture["tool_name"] == name
                      and json_matches(fixture.get("arguments", {}), arguments)), None)
        call = {"tool_name": name, "arguments": arguments, "matched": match is not None and not validation_error}
        self.calls.append(call)
        if validation_error or match is None:
            return ToolExecutionResult.failure("eval.fixture", "评测已拦截工具调用",
                code="EVAL_FIXTURE_MISSING" if match is None else "EVAL_INVALID_ARGUMENTS",
                message=validation_error or "没有匹配的本地工具回执")
        status = match.get("http_status", 200)
        data = {"http_status": status, "body": match["response"]}
        if status >= 400:
            return ToolExecutionResult.failure("eval.fixture", "模拟宿主请求失败", code="EVAL_HTTP_ERROR",
                                               message=f"HTTP {status}", data=data)
        return ToolExecutionResult.success("eval.fixture", "模拟宿主回执", data)


# 仅由本地 Eval 脚本设置。线上 HTTP、配置数据和模型输出均无法启用该拦截器。
active_eval_fixtures: ContextVar[EvalFixtures | None] = ContextVar("active_eval_fixtures", default=None)
