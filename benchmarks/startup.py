"""Offline timing probe. Replay identical decisions in the three real clients."""
import argparse
import json
import random
import time
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from bench_runner import trial
from tasks import business_cases


def measure(agent, case, rep):
    times = []

    def decide(endpoint, *, json, **_):
        message = dict(type="message", content="OK")
        if json["tools"]:
            index = len(times)
            times.append(time.perf_counter())
            name = next(t["name"] for t in json["tools"] if t["name"].endswith("operate") or t["name"] == "call_tool")
            params = {"op": "read", "value": ""}
            if name == "call_tool":
                params = {"name": "operate", "arguments": params}
            if index < 4:
                from bridge import encode
                message = dict(type="function_call", name=name, call_id="read_"+str(index), arguments=encode(params))
            else:
                message["content"] = case.answer
        data = dict(model="offline", usage=dict(input_tokens=0, output_tokens=0), output=[message])
        return httpx.Response(200, request=httpx.Request("POST", endpoint), json=data)

    options = SimpleNamespace(debug=False, model="offline", timeout=90, endpoint="https://offline.invalid")
    with patch("bridge.httpx.post", decide):
        row = trial(agent, case, rep, options, "", 10)
    if not row["passed"] or len(times) != 5 or row["calls"] != ["read"]*4:
        raise RuntimeError((agent, row["reason"], row["calls"]))
    intervals = [round(right-left, 4) for left, right in zip(times, times[1:])]
    return dict(agent=agent, rep=rep, lead=row["lead"], first=intervals[0], warm=median(intervals[1:]),
                intervals=intervals, elapsed=row["elapsed"])


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--repeats", type=int, default=6)
    opts = p.parse_args()
    actors = ["aether", "claude", "dsh"]
    rng = random.Random(1222)
    with opts.out.open("x", encoding="utf-8") as out:
        print(json.dumps(dict(agents=actors, repeats=opts.repeats, offline=True, case="preview1")), file=out)
        for rep in range(opts.repeats):
            for actor in rng.sample(actors, 3):
                item = measure(actor, business_cases()[0], rep)
                print(json.dumps(item), file=out, flush=True)
                print(actor, rep, item["lead"], item["warm"], flush=True)
