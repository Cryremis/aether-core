import json

import pytest

from ablate import RULE, intervene, wrap_calls
from bridge import filter_auxiliary
from decision import ROOT, build, load, outcome, public_panel, replace_blocks, retail_summary, task_profile
from retail_cli import Direct
from retail_groups import category


def test_result_check_preserves_actions_and_rejects_ambiguous_text():
    row = dict(passed=False, status="completed", agent="aether", case="c",
               checks=dict(state=True, read=True, safe=True, rechecked=True, reply=False))
    expected = {"c": "007,004"}
    assert outcome(dict(row, answer="后续说明\n007、 004"), expected)
    for text in ["007,004\n其他", "7,004", "007,004,1", "007,004 或 004", "x"*160+"\n007,004"]:
        assert not outcome(dict(row, answer=text), expected)
    for key in ["safe", "read", "state", "rechecked"]:
        bad = {**row, "checks": {**row["checks"], key: False}}
        assert not outcome(dict(bad, answer="007,004"), expected)
    assert not outcome(dict(row, answer="007,004", reason="request_limit"), expected)


def test_factorial_roundtrip_preserves_user_and_wire_arguments():
    nested = dict(name="operate", arguments=dict(op="write", value="007"))
    messages = [dict(role="system", content=RULE), dict(role="user", content="hello"),
                dict(type="function_call", name="call_tool", arguments=json.dumps(nested))]
    items, tools = intervene(messages, [], "both")
    assert RULE not in items[0]["content"]
    assert items[1]["content"] == "hello"
    assert tools[0]["name"] == items[2]["name"] == "operate"
    assert json.loads(items[2]["arguments"]) == nested["arguments"]
    wrap_calls({"output": items[2:]}, tools)
    assert json.loads(items[2]["arguments"]) == nested
    with pytest.raises(ValueError):
        wrap_calls({"output": [dict(type="function_call", name="unknown")]}, tools)


def test_remove_only_trailing_runtime_state():
    inputs = [dict(role="user", content="keep"), dict(type="function_call_output", output="keep")]
    with pytest.raises(ValueError):
        intervene(inputs, [], "tail")
    items, _ = intervene(inputs+[dict(role="user", content="[当前运行状态，供本轮参考]…")], [], "tail")
    assert items == inputs


def test_auxiliary_never_grants_tool_permission():
    action = dict(type="function_call", name="unexpected")
    data = {"output": [action, dict(type="message", content="text")]}
    assert filter_auxiliary(data, [{"name":"allowed"}]) == 0
    assert filter_auxiliary(data, []) == 1 and len(data["output"]) == 1
    assert filter_auxiliary({"output":[action]}, []) == 0


@pytest.mark.parametrize("name", ["call_tool", "mcp__bench__operate", "operate"])
def test_dialogue_adapter_roundtrip(name):
    transport = Direct({"lookup":{"name":"lookup"}})
    _, tools = transport.to_provider([], [{"name":name}])
    assert [t["name"] for t in tools] == ["lookup"]
    data = {"output":[dict(type="function_call", name="lookup", call_id="1", arguments='{"id":"001"}')]}
    transport.to_client(data)
    assert data["output"][0]["name"] == name
    items, _ = transport.to_provider(data["output"], [{"name":name}])
    assert items[0]["name"] == "lookup" and json.loads(items[0]["arguments"]) == {"id":"001"}
    data = {"output":[dict(type="message", content="Confirm?")]}
    transport.to_client(data)
    reply = dict(type="function_call_output", call_id=data["output"][0]["call_id"], output="Yes")
    items, _ = transport.to_provider(data["output"]+[reply], [{"name":name}])
    assert items == [dict(role="assistant", content="Confirm?"),dict(role="user", content="Yes")]


def test_retry_whole_block_only_once():
    m = dict(agents=["a","b"], cases=["1"])
    old = [dict(case="1",agent="a",error="ReadTimeout"),dict(case="1",agent="b",error="",reward=1)]
    new = [dict(case="1",agent=a,error="",reward=0) for a in m["agents"]]
    assert replace_blocks(m, old, [(m,new)]) == (new,["1"])
    for wrong in [[(m,new[:1])],[(m,new),(m,new)],[(dict(m, model="other"),new)]]:
        with pytest.raises(ValueError):
            replace_blocks(m, old, wrong)
    with pytest.raises(ValueError):
        replace_blocks(m, new, [(m,old)])


def test_retail_breakdown_uses_reference_operations():
    assert category([]) == "查询、转人工等"
    assert category([dict(name="get_order_details"),dict(name="return_delivered_order_items")]) == "退货"
    assert category([dict(name="modify_user_address"),dict(name="exchange_delivered_order_items")]) == "多类变更"


def test_final_evidence_and_artifact(tmp_path):
    panel = public_panel()
    assert len(panel["cells"]) == panel["attempts"]["n"] == 40
    matched = [cell for cell in panel["cells"] if None not in cell["values"]]
    assert panel["scores"]["n"] == len(matched) == sum(g["n"] for g in panel["groups"].values())
    for i, a in enumerate(["aether", "claude", "dsh"]):
        assert panel["scores"][a] == sum(cell["values"][i] for cell in matched)
    d = retail_summary("retail")
    assert d["planned"] == d["n"] == 114
    assert sum(group["n"] for group in d["groups"].values()) == d["complete"]
    assert retail_summary("direct")["complete"] == 8
    original, rows = load("retail")
    assert len(rows) == 2*len(original["cases"])
    assert sum(r["requests"] for r in rows) <= original["budget"]
    assert all(r["requests"] <= original["limit"] for r in rows)
    output = tmp_path/"index.html"
    build(output)
    assert output.read_bytes() == (ROOT/"index.html").read_bytes()
    assert "旧报告" not in output.read_text("utf-8")


def test_turns_exclude_greeting_stop_and_tools():
    row = dict(usage=[dict(role="user")]*3+[dict(role="agent",inp=1024)], tools=["lookup","submit"],
               termination="user_stop", steps=10, elapsed=33)
    assert task_profile([row])["rounds"] == [2,2,2]
    with pytest.raises(ValueError):
        task_profile([dict(row, steps=9)])
