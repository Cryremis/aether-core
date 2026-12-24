"""Offline checks for the panel, uncertainty analysis and recovery policy."""
import json
from pathlib import Path

import pytest

from analysis_stats import adjust_holm, paired_difference, sign_flip, study_summary
from recover import blocks
from report import build
from study import panel
from tasks import FILES, MCP, TAU, World


def test_cluster_bootstrap_preserves_all_siblings():
    values = [("a", 1), ("a2", -1), ("b", 1), ("b2", -1)]
    result = paired_difference(values, {"a":1, "a2":1, "b":2, "b2":2})
    assert result["groups"] == 2 and result["delta"] == 0
    assert "ci" not in result
    distinct = paired_difference(values, {}, primary=True)
    assert distinct["ci"][0] < 0 < distinct["ci"][1]
    assert distinct["p"] == 1


def test_sign_flip_and_multiple_comparisons():
    assert sign_flip([1, 1, 1, 1, 1]) == 2/32
    assert sign_flip([0, 0]) == 1
    tests = [{"p":0.4},{"p":0.01},{"p":0.012}]
    adjust_holm(tests)
    assert [t["holm"] for t in tests] == pytest.approx([0.4,0.03,0.03])


def test_timing_comparison_has_matching_units_and_does_not_conflate_missing():
    manifest = {"agents":["a","b"], "repeats":2}
    rows = [dict(case="x", agent=a, rep=r, passed=(r==0 or a=="b"), elapsed=t, requests=1,
                 usage=[{"inp":100, "out":10}] if r==0 else [])
            for r in range(2) for a,t in (("a",5+r),("b",9+r))]
    out = study_summary(manifest, rows, ["x"])
    assert out["systems"]["a"]["variable"] == 1
    diff = out["comparisons"]["b"]
    assert diff["success"]["delta"] == -0.5
    assert diff["elapsed"]["both_passed"] == {"n":1,"delta":-4}
    assert "tokens" not in diff and "active" not in diff


def test_recovery_replaces_matched_blocks_only_for_transport_errors():
    manifest = {"agents":["a","b"], "cases":["x"], "repeats":1}
    rows = [dict(agent=a, case="x", rep=0, status="completed", passed=False) for a in ("a","b")]
    assert not list(blocks(manifest,rows))
    rows[1].update(status="invalid",reason="ConnectError")
    assert list(blocks(manifest,rows))[0][2] == rows
    rows[0].update(status="failed",reason="request_limit")
    assert not list(blocks(manifest,rows))
    with pytest.raises(ValueError):
        list(blocks(manifest,rows+rows))


@pytest.mark.skipif(not (TAU.exists() and MCP.exists() and FILES.exists()), reason="public task assets unavailable")
def test_frozen_panel_correct_path_and_empty_action(tmp_path):
    tasks = panel()
    assert len(set(g for g,_ in tasks)) == 12
    assert len({c.id for _,c in tasks}) == 24
    for _, case in tasks:
        world = World(case,tmp_path/case.id)
        assert not world.grade(case.answer)["read"]
        world.operate("read")
        if case.write=="move":
            values = json.loads(world.data)
            duplicates = [n for n,v in values.items() if list(values.values()).count(v)>1]
            world.operate("write",",".join(duplicates))
        elif case.write:
            world.operate("write",case.write)
        if case.id.startswith("retry"):
            world.operate("read")
        assert all(world.grade(case.answer).values()),case.id


def test_study_artifact_has_full_budget_accounting_and_reproducibility(tmp_path):
    root = Path(__file__).resolve().parent / "results"
    path = root / "paired.jsonl"
    manifest,*rows = map(json.loads,path.read_text("utf-8").splitlines())
    assert len(rows) == 216
    assert sum(r["requests"] for r in rows+manifest["excluded"]) <= manifest["budget"]
    assert all(r.get("active",0)<=r["elapsed"] for r in rows)
    fresh = tmp_path/"paired.html"
    build(path,fresh)
    assert fresh.read_text("utf-8") == (root/"paired.html").read_text("utf-8")
