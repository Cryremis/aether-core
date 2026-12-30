"""Re-run complete matched blocks for transport failures once, retaining excluded attempts."""
import argparse
import concurrent.futures
import json
import os
from pathlib import Path
from types import SimpleNamespace

from bench_runner import trial, versions
from study import panel


def blocks(manifest, rows, *, include_protocol=False):
    index = {(row["case"], row["rep"], row["agent"]): row for row in rows}
    if len(index) != len(rows):
        raise ValueError("Duplicate attempts")
    for rep in range(manifest["repeats"]):
        for case in manifest["cases"]:
            group = [index[case, rep, a] for a in manifest["agents"]]
            bad = [r for r in group if r["status"] == "invalid"]
            allowed = {"ConnectError", "ReadTimeout", "ReadError", "ConnectTimeout", "HTTPStatusError503"}
            if include_protocol:
                allowed.add("ValueError")
            if bad and all(r["reason"] in allowed
                           for r in bad) and not any(r["status"] == "failed" for r in group):
                yield case, rep, group


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("input", type=Path)
    cli.add_argument("--out", required=True, type=Path)
    cli.add_argument("--key-file", type=Path, required=True)
    cli.add_argument("--endpoint", required=True)
    cli.add_argument("--include-protocol", action="store_true")
    args = cli.parse_args()
    m, *rows = map(json.loads, args.input.read_text("utf-8").splitlines())
    if not args.endpoint.startswith("https://") or not args.endpoint.endswith("/responses") or "excluded" in m:
        cli.error("Require original experiment and HTTPS Responses endpoint")
    replacements = list(blocks(m, rows, include_protocol=args.include_protocol))
    current = versions()
    if os.environ.get("BENCH_BACKEND"):
        current["aether"] = Path(os.environ["BENCH_BACKEND"]).parent.name
    if m["versions"] != current or args.out.exists():
        cli.error("Version mismatch or output already exists")
    cases = {c.id:c for group, c in panel()}
    opts = SimpleNamespace(endpoint=args.endpoint, model=m["model"], timeout=m["timeout"], debug=False)
    key = args.key_file.read_text("utf-8-sig").strip()
    left = m["budget"] - sum(r["requests"] for r in rows)
    m["excluded"] = []
    for case, rep, group in replacements:
        if left < len(group) * m["limit"]:
            break
        with concurrent.futures.ThreadPoolExecutor(len(group)) as pool:
            jobs = [pool.submit(trial,r["agent"],cases[case],rep,opts,key,m["limit"]) for r in group]
            for old, job in zip(group, jobs):
                row = job.result()
                row.update(family=old["family"], batch=old["batch"], recovery=True)
                left -= row["requests"]
                m["excluded"].append(old)
                rows[rows.index(old)] = row
                print(case, rep, row["agent"], row["status"], row["requests"], flush=True)
    with args.out.open("x", encoding="utf-8") as f:
        for item in [m, *rows]:
            print(json.dumps(item,ensure_ascii=False),file=f)
    print("Total requests", m["budget"]-left)


if __name__=="__main__":
    main()
