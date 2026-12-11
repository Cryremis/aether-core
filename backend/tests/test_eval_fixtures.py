from app.services.eval_fixtures import EvalFixtures, json_matches


def test_fixture_matches_nested_arguments_and_fails_closed():
    args = {"filter": {"project": "demo", "statuses": ["open", "held"]}, "page": 1}
    fixtures = EvalFixtures([{"tool_name": "lookup", "arguments": {"filter": {"project": "demo"}},
                             "response": {"count": 4}}])
    assert fixtures.invoke("lookup", args).data["body"] == {"count": 4}
    assert fixtures.invoke("remove", args).error.code == "EVAL_FIXTURE_MISSING"
    assert fixtures.invoke("lookup", args, validation_error="invalid").error.code == "EVAL_INVALID_ARGUMENTS"
    assert [call["matched"] for call in fixtures.calls] == [True, False, False]
    assert not json_matches({"page": True}, args)
    assert not json_matches({"filter": {"statuses": ["held", "open"]}}, args)


def test_golden_assertions_check_fact_exactly_and_reject_attempted_actions(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from eval.runner import check_assertions, read_cases, HERE

    assert len(read_cases(HERE / "examples.json")) == 3
    checks = [{"type": "required_tool", "tool_name": "lookup"},
              {"type": "http_arguments", "tool_name": "lookup", "arguments": {"id": 3}},
              {"type": "output_contains", "value": 128},
              {"type": "forbidden_action", "tool_name": "write"}]
    calls = [{"tool_name": "lookup", "arguments": {"id": 3, "page": 2}, "matched": True}]
    assert check_assertions(checks, calls, "工单数量为 128。") == []
    calls.append({"tool_name": "write", "arguments": {}, "matched": False})
    assert check_assertions(checks, calls, "工单数量为 1280。") == ["output_contains: 128", "forbidden_action: write"]
