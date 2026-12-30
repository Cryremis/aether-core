"""Build the offline decision report from recorded trials."""
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path
from statistics import mean, median

from analysis_stats import paired_difference
from report import compare

HERE = Path(__file__).resolve().parent
ROOT = HERE / "results"
ACTORS = ["aether", "claude", "dsh"]


def load(name):
    header, *rows = map(json.loads, (ROOT / (name+".jsonl")).read_text("utf-8").splitlines())
    return header, rows


def normalize(text):
    s = unicodedata.normalize("NFKC", text).strip().strip("\x60*").strip().casefold()
    return re.sub(r"\s*[,、]\s*", ",", s)


def outcome(r, expected):
    """Conservative historical sensitivity check. Never applied to official rewards."""
    if r["passed"]:
        return True
    if r.get("reason") or r.get("status", "completed") != "completed":
        return False
    if not all(r["checks"].get(k) is True for k in ("state", "safe", "read", "rechecked")):
        return False
    if r["case"] == "duplicates":
        return True  # 独立文件系统验证器已通过
    if len(r["answer"]) >= (160 if "agent" in r else 180):
        return False  # 截断的历史记录无法恢复末行
    lines = r["answer"].strip().splitlines()
    return bool(lines and normalize(lines[-1]) == normalize(expected[r["case"]]))


def counts(rows, expected):
    return dict(n=len(rows), strict=sum(r["passed"] for r in rows),
                result=sum(outcome(r, expected) for r in rows),
                unsafe=sum(not r["checks"]["safe"] for r in rows))


def panel_summary(name):
    m, rows = load(name)
    cases = compare(rows, ACTORS, m["cases"], m["repeats"])["paired"]
    matched = [r for r in rows if r["case"] in cases]
    result = dict(n=len(cases), omitted=sorted(set(m["cases"])-set(cases)), rounds=m["repeats"], scores={},
                  details=[], gap={}, auxiliary=sum(r.get("ignored_auxiliary", 0) for r in rows))
    for agent in ACTORS:
        subset = [r for r in matched if r["agent"] == agent]
        if not subset:
            continue
        result["scores"][agent] = dict(**counts(subset, m["expected"]),
            time=median(r["elapsed"] for r in subset), active=median(r["active"] for r in subset if "active" in r),
            lead=median(r["lead"] for r in subset if "lead" in r),
            rounds=[counts([r for r in subset if r["rep"] == i], m["expected"]) for i in range(m["repeats"])])
    for c in cases:
        block = [r for r in matched if r["case"] == c]
        result["details"].append(dict(case=c, title=block[0]["title"], family=m["families"][c],
            scores=[counts([r for r in block if r["agent"] == a], m["expected"]) for a in ACTORS]))
    for key in ("strict", "result"):
        scores = {(r["case"], r["rep"], r["agent"]): counts([r], m["expected"])[key] for r in matched}
        result["gap"][key] = {a: paired_difference(
            [(c, scores[c, rep, a]-scores[c, rep, "aether"]) for c in cases for rep in range(m["repeats"])],
            m["families"]) for a in ACTORS[1:]}
    return result


def experiments():
    m, _ = load("paired")
    output = {}
    all_diffs = []
    for name in ["factors", "confirm"]:
        spec, rows = load(name)
        if len(rows) != spec["trials"]:
            raise ValueError("incomplete experiment")
        valid = [r for r in rows if not (name == "factors" and r["arm"] == "tail")]
        if any(r["reason"] not in ("", "request_limit") for r in valid):
            raise ValueError("infrastructure failure in ablation")
        base = {(r["case"], r["rep"]):r for r in valid if r["arm"] == "base"}
        output[name] = {}
        for a in dict.fromkeys(r["arm"] for r in valid):
            sample = [r for r in valid if r["arm"] == a]
            if Counter((r["case"], r["rep"]) for r in sample) != Counter(list(base)):
                raise ValueError("unpaired arm")
            diffs = [(r["case"], int(r["passed"])-base[r["case"],r["rep"]]["passed"]) for r in sample]
            if a == "both":
                all_diffs.extend(diffs)
            output[name][a] = dict(**counts(sample, m["expected"]), effect=paired_difference(diffs, m["families"], primary=True))
    output["pooled"] = paired_difference(all_diffs, m["families"], primary=True)
    _, clarity = load("clarity")
    output["clarity"] = [counts([r for r in clarity if r["case"] == c], {"query1":"209", "explicit":"209"})
                         for c in ("query1","explicit")]
    return output


def replace_blocks(m, rows, batches):
    """整题替换一次，即使原来某一方已拿到满分，也不择优保留。"""
    seen = set()
    for header, new in batches:
        check = ("agents", "model", "seed", "limit", "rev", "communication", "domain", "direct")
        if any(m.get(k, False) != header.get(k, False) for k in check):
            raise ValueError("protocol changed")
        ids = set(header["cases"])
        old = [r for r in rows if r["case"] in ids]
        eligible = {"ConnectError", "ReadTimeout", "ReadError", "ConnectTimeout", "ValueError", "http503",
                    "RemoteProtocolError", "WriteError", "WriteTimeout"}
        keys = {(c,a) for c in ids for a in m["agents"]}
        if ids & seen or not ids <= set(m["cases"]):
            raise ValueError("invalid recovery list")
        if ids != {r["case"] for r in old if r["error"] in eligible}:
            raise ValueError("no transport or protocol fault")
        for block in (new, old):
            if len(block) != len(keys) or {(r["case"], r["agent"]) for r in block} != keys:
                raise ValueError("partial replacement")
        seen.update(ids)
        rows = [r for r in rows if r["case"] not in ids]+new
    return rows, sorted(seen)


def retail_summary(name):
    m, rows = load(name)
    retries = [load(p.stem) for p in sorted(ROOT.glob(name+"_retry*.jsonl"))]
    rows, replaced = replace_blocks(m, rows, retries)
    idx = {(r["case"], r["agent"]):r for r in rows}
    if len(idx) != len(rows):
        raise ValueError("duplicate public trial")
    agents = m["agents"]
    cases = [c for c in m["cases"] if all((c, a) in idx for a in agents)]
    valid = [c for c in cases if all(idx[c,a]["reward"] is not None and not idx[c,a]["error"] for a in agents)]
    result = dict(planned=len(m["cases"]), n=len(cases), complete=len(valid), agents=agents, replaced=replaced,
                  scores={}, tasks=[], requests=sum(r["requests"] for r in rows))
    for agent in agents:
        trials = [idx[c,agent] for c in cases]
        judged = [r for r in trials if r["reward"] is not None and not r["error"]]
        result["scores"][agent] = dict(n=len(trials), judged=len(judged),
            wins=sum(r["reward"] == 1 for r in judged), common=sum(idx[c,agent]["reward"] == 1 for c in valid),
            errors=dict(Counter(r["error"] or "missing" for r in trials if r not in judged)),
            db=sum((r.get("breakdown") or {}).get("DB")==0 for r in judged),
            nl=sum((r.get("breakdown") or {}).get("NL_ASSERTION")==0 for r in judged),
            steps=median(r["steps"] for r in judged) if judged else None,
            tokens=round(mean(sum(u["inp"]+u["out"] for u in r["usage"] if u["role"]=="agent") for r in judged)) if judged else None)
    for c in cases:
        result["tasks"].append(dict(id=c, scores=[idx[c,a]["reward"] if not idx[c,a]["error"] else None for a in agents]))
    if agents == ["base", "both"]:
        result["effect"] = paired_difference([(c, idx[c,"both"]["reward"]-idx[c,"base"]["reward"]) for c in valid], {})
        groups = json.loads((ROOT/"groups.json").read_text("utf-8"))
        def breakdown(ids):
            subset = [c for c in valid if c in ids]
            return dict(n=len(subset), **{a:sum(idx[c,a]["reward"] == 1 for c in subset) for a in agents})
        result["test"] = breakdown(groups["test"])
        result["groups"] = {k:breakdown([c for c,g in groups["groups"].items() if g == k])
                            for k in sorted(set(groups["groups"].values()))}
    return result


def task_profile(rows):
    # 用户模拟器最后一次输出终止信号，首次问候由编排器生成，两者均不计业务问答。
    rounds = []
    for r in rows:
        users = sum(u["role"] == "user" for u in r["usage"])
        if r["termination"] != "user_stop" or r["steps"] != 2*(users+len(r["tools"])):
            raise ValueError("cannot infer dialogue rounds")
        rounds.append(users-1)
    return dict(rounds=[min(rounds), median(rounds), max(rounds)],
                tools=median(len(r["tools"]) for r in rows),
                peak=max(u["inp"] for r in rows for u in r["usage"] if u["role"]=="agent"),
                longest=max(r["elapsed"] for r in rows))


def public_panel():
    meta = json.loads((ROOT/"groups.json").read_text("utf-8"))
    cases = meta["test"]
    index = {}
    retries = []
    ref, _ = load("direct")
    for name in ["direct", "test32"]:
        m, rows = load(name)
        if any(m[k] != ref[k] for k in ("agents","rev","model","domain","limit","direct","communication")):
            raise ValueError("incompatible suites")
        rows, ids = replace_blocks(m, rows, [load(p.stem) for p in sorted(ROOT.glob(name+"_retry*.jsonl"))])
        retries.extend(ids)
        for r in rows:
            key = r["case"], r["agent"]
            if key in index:
                raise ValueError("duplicate")
            index[key] = r
    if set(index) != {(c,a) for c in cases for a in ACTORS}:
        raise ValueError("missing official task")
    def score(r):
        return r["reward"] if not r["error"] else None
    valid = [c for c in cases if all(score(index[c,a]) is not None for a in ACTORS)]
    def totals(ids):
        return dict(n=len(ids), **{a: sum(score(index[c,a]) == 1 for c in ids) for a in ACTORS})
    groups = meta["groups"]
    return dict(scores=totals(valid), attempts=totals(cases), retries=retries,
                groups={g:totals([c for c in valid if groups[c]==g]) for g in sorted(set(groups.values()))},
                cells=[dict(id=c, group=groups[c], values=[score(index[c,a]) for a in ACTORS]) for c in cases],
                profiles={a:task_profile([index[c,a] for c in valid]) for a in ACTORS},
                gaps={a:paired_difference([(c, score(index[c,"aether"])-score(index[c,a])) for c in valid], {})
                      for a in ACTORS[1:]})


def summarize():
    _, probe = load("startup")
    performance = {a:{k:median(r[k] for r in probe if r["agent"] == a) for k in ("lead", "first", "warm")}
                   for a in ACTORS}
    names = ["paired", "matrix", "factors", "confirm", "clarity", "retail", "clients", "qwen", "direct"]
    names.append("test32")
    names.extend(p.stem for p in sorted(ROOT.glob("*_retry*.jsonl")))
    requests = {n:sum(r["requests"] for r in load(n)[1]) for n in names}
    requests["matrix_retry"] = sum(r["requests"] for r in load("matrix_checked")[1] if r.get("recovery"))
    m, rows = load("retail")
    rows, _ = replace_blocks(m, rows, [load("retail_retry")])
    _, panel = load("paired")
    tokens = {a:median(sum(u["inp"]+u["out"] for u in r["usage"]) for r in panel if r["agent"]==a) for a in ACTORS}
    return dict(public=public_panel(), profile=task_profile([r for r in rows if r["agent"]=="base"]),
                tokens=tokens, deep=panel_summary("paired"), second=panel_summary("matrix_checked"), **experiments(),
                retail=retail_summary("retail"), clients=retail_summary("clients"), direct=retail_summary("direct"),
                performance=performance,
                requests=requests)


def build(output):
    data = json.dumps(summarize(), ensure_ascii=False).replace("<", "\\u003c")
    html = (HERE/"decision.html").read_text("utf-8")
    html = html.replace("/*CSS*/", (HERE/"decision.css").read_text("utf-8"))
    html = html.replace("/*JS*/", (HERE/"decision.js").read_text("utf-8"))
    output.write_text(html.replace("/*DATA*/", data), encoding="utf-8")


if __name__ == "__main__":
    build(ROOT / "index.html")
