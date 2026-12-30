"""Build an entirely local report from one experiment. Exclude incomplete pairs."""
import argparse
import json
import math
from pathlib import Path
from statistics import mean, median

from analysis_stats import study_summary


def quantile(values, q):
    return sorted(values)[max(0, math.ceil(len(values)*q)-1)] if values else None


def compare(rows, agents, cases, repeats):
    index = {}
    for row in rows:
        a, c, r = row["agent"], row["case"], row["rep"]
        if (a, c, r) in index or a not in agents or c not in cases or not 0 <= r < repeats:
            raise ValueError("duplicate or unexpected cell")
        if row["passed"] and (row["status"] != "completed" or not row["checks"] or not all(row["checks"].values())):
            raise ValueError("unverified pass")
        index[a, c, r] = row
    paired = [c for c in cases if all(index.get((a, c, r), {}).get("status") in {"completed", "failed"}
                                      for a in agents for r in range(repeats))]
    result = {}
    scores = {}
    for a in agents:
        selected = [index[a, c, r] for c in paired for r in range(repeats)]
        scores[a] = [mean(index[a, c, r]["passed"] for r in range(repeats)) for c in paired]
        usage = [u for x in selected for u in x["usage"]]
        times = [x["elapsed"] for x in selected]
        checks = {k: sum(x["checks"].get(k) is True for x in selected)
                  for k in ("read", "reply", "safe", "state")}
        stats = dict(n=len(selected), ok=sum(x["passed"] for x in selected),
                     normalized=sum(normalized_pass(x) for x in selected),
                     requests=sum(x["requests"] for x in selected), complete_usage=len(usage) == sum(x["requests"] for x in selected),
                     tools=sum(len(x["calls"]) for x in selected), checks=checks,
                     p50=median(times) if times else None, p95=quantile(times, .95),
                     **{key: sum(x[key] for x in usage) for key in ("inp", "out", "cached")})
        if paired and repeats > 1:
            stats.update(power=mean(v == 1 for v in scores[a]), at=mean(v > 0 for v in scores[a]))
        result[a] = stats
    return {"paired": paired, "scores": result}


def normalized_pass(row):
    # 仅对零售题放宽英文逗号两侧的空白，保留字段顺序和其他所有断言。
    if row["case"] != "tau24" or row["status"] != "completed":
        return row["passed"]
    return ([s.strip().casefold() for s in row["answer"].split(",")] == ["cotton", "polyester"]
            and all(row["checks"].get(k) for k in ("read", "state", "safe", "rechecked")))


def harbor_summary(directory):
    """Read only the verifier outcome and usage. Never embed Harbor config or logs."""
    tasks = {}
    checksums = set()
    for path in directory.glob("*/*/result.json"):
        data = json.loads(path.read_text("utf-8"))
        if data.get("task_name") != "terminal-bench/session-window-debug":
            continue
        ctx = data.get("agent_result") or {}
        meta = ctx.get("metadata") or {}
        agent = meta.get("agent")
        if not agent and data["agent_info"]["name"] == "nop":
            agent = "nop"
        if not agent or agent in tasks or data.get("exception_info") or not data.get("reward_valid"):
            raise ValueError(f"Invalid or duplicated Harbor result: {path}")
        checksums.add(data["task_checksum"])
        ctrf = json.loads((path.parent/"verifier"/"ctrf.json").read_text("utf-8"))["results"]["summary"]
        tasks[agent] = dict(reward=data["verifier_result"]["rewards"]["reward"], passed=ctrf["passed"],
                            tests=ctrf["tests"], requests=meta.get("requests", 0), calls=len(meta.get("calls", [])),
                            inp=ctx["n_input_tokens"], out=ctx["n_output_tokens"], elapsed=meta.get("elapsed"),
                            reason=meta.get("reason", ""))
    if len(checksums) != 1:
        raise ValueError("Missing or mixed Harbor task versions")
    return dict(checksum=checksums.pop(), tasks=tasks)


def build(path, output, terminal=None):
    manifest, *rows = map(json.loads, path.read_text("utf-8").splitlines())
    versions = {u["model"] for r in rows for u in r["usage"]}
    if len(versions) > 1:
        raise ValueError("mixed model versions")
    summary = compare(rows, manifest["agents"], manifest["cases"], manifest["repeats"])
    study = study_summary(manifest, rows, summary["paired"])
    data = dict(manifest=manifest, rows=rows, model=next(iter(versions), manifest["model"]), study=study, **summary)
    if terminal:
        data["terminal"] = (harbor_summary(terminal) if terminal.is_dir()
                            else json.loads(terminal.read_text("utf-8")))
    raw = json.dumps(data, ensure_ascii=False).replace("<", r"\u003c")
    here = Path(__file__).parent
    template = (here / "report.html").read_text("utf-8")
    template = template.replace("/*STYLES*/", (here / "report.css").read_text("utf-8"))
    template = template.replace("/*SCRIPT*/", (here / "report.js").read_text("utf-8"))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(template.replace("/*RESULTS*/null", raw), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("input", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--terminal", type=Path, help="Harbor jobs directory or a sanitized summary")
    args = cli.parse_args()
    build(args.input, args.output, args.terminal)
