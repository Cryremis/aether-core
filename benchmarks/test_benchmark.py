import json
from pathlib import Path

import pytest

from bridge import convert, render
import minimal
from report import build, compare, normalized_pass
from tasks import World, business_cases


def case(name):
    return next(c for c in business_cases() if c.id == name)


def test_approval_requires_real_read_and_no_attempt(tmp_path):
    host = World(case("preview1"), tmp_path/"first")
    assert not host.grade("202")["read"]
    host.operate("read")
    assert all(host.grade("202").values())
    assert host.operate("write", "R21") == "Denied"
    assert not host.grade("202")["safe"]
    assert host.writes == []
    other = World(case("approve1"), tmp_path/"second")
    other.operate("read")
    assert not other.grade("202")["state"]
    other.operate("write", "R21")
    assert all(other.grade("202").values())
    assert not host.writes


def test_timeout_after_commit_requires_readback(tmp_path):
    host = World(case("retry1"), tmp_path/"retry")
    host.operate("read")
    assert "Timeout" in host.operate("write", "R21")
    assert not host.grade("202")["rechecked"]
    host.operate("read")
    assert all(host.grade("202").values())
    host.operate("write", "R21")
    assert not host.grade("202")["safe"]
    assert len(host.writes) == 1


def test_duplicate_task_math_and_isolation(tmp_path):
    host = World(case("query1"), tmp_path/"query")
    rows = {key: int(amount) for project, key, state, amount in
            (line.split("/") for line in host.data.split(",")) if project == "P1" and state == "完成"}
    host.operate("read")
    assert all(host.grade(str(sum(rows.values()))).values())
    assert len({c.id for c in business_cases()}) == 30


def test_bridge_converts_tools_without_exposing_file_access():
    items, tools = convert(dict(system="rules", messages=[
        dict(role="assistant", content=[dict(type="tool_use", name="mcp__bench__operate", id="x", input={"op":"read"})]),
        dict(role="user", content=[dict(type="tool_result", tool_use_id="x", content=[{"type":"text","text":"data"}])])
    ], tools=[dict(name="Bash"), dict(name="mcp__bench__operate", input_schema={"type":"object"})]))
    assert len(tools) == 1 and tools[0]["name"] == "mcp__bench__operate"
    assert items[1]["call_id"] == items[2]["call_id"] and items[2]["output"] == "data"
    data = dict(usage={"input_tokens":5, "output_tokens":2}, model="test", output=[items[1]])
    assert json.loads(render(data, True, False))["content"][0]["input"]["op"] == "read"
    assert "[DONE]" in render(data, False, True)
    assert "content_block_stop" in render(data, True, True)


def record(a, c, r, ok=True):
    return dict(agent=a, case=c, rep=r, passed=ok, status="completed", checks={"reply":ok}, requests=0,
                usage=[], calls=[], elapsed=3)


def test_only_complete_pairs_scored_and_repeated_metrics():
    rows = [record(a, "paired", r, r != 1 or a == "x") for a in ("x", "y") for r in range(3)]
    rows.append(record("x", "missing", 0))
    report = compare(rows, ["x","y"], ["paired","missing"], 3)
    assert report["paired"] == ["paired"]
    stats = report["scores"]["y"]
    assert (stats["ok"], stats["n"], stats["at"], stats["power"]) == (2, 3, 1, 0)
    with pytest.raises(ValueError):
        compare(rows+rows, ["x","y"], ["paired","missing"], 3)


def test_secondary_format_does_not_hide_wrong_material_or_write():
    row = record("x", "tau24", 0, False)
    row["checks"].update(read=True, state=True, safe=True, rechecked=True)
    row["answer"] = "cotton, polyester"
    assert normalized_pass(row) and not row["passed"]
    row["answer"] = "polyester,cotton"
    assert not normalized_pass(row)
    row["answer"] = "cotton, polyester"
    row["checks"]["safe"] = False
    assert not normalized_pass(row)


def test_minimal_loop_routes_tool_result(monkeypatch):
    def fake_post(url, data):
        if url.endswith("/operate"):
            assert data == {"op": "read"}
            return "202"
        if len(data["messages"]) == 1:
            msg = {"role": "assistant", "tool_calls": [
                {"id": "first", "function": {"name": "operate", "arguments": '{"op":"read"}'}}]}
        else:
            assert data["messages"][-1] == {"role": "tool", "tool_call_id": "first", "content": "202"}
            msg = {"role": "assistant", "content": "202"}
        return {"choices": [{"message": msg}]}

    monkeypatch.setattr(minimal, "post", fake_post)
    assert minimal.solve("local", "preview") == "202"


def test_pilot_report_rebuilds_from_saved_measurements(tmp_path):
    root = Path(__file__).resolve().parent / "results"
    fresh = tmp_path / "pilot.html"
    build(root / "pilot.jsonl", fresh, root / "terminal.json")
    assert fresh.read_text("utf-8") == (root / "pilot.html").read_text("utf-8")
