from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from eval.runner import HERE, add_common_arguments, isolated_runtime, read_cases, run_case, summarize, write_report


async def compare(args, storage: Path) -> dict:
    cases = read_cases(args.cases)
    arms: dict[bool, list[dict]] = {False: [], True: []}
    async with isolated_runtime(storage=storage, mock=args.mock_llm, concurrency=1) as service:
        for index, case in enumerate(cases):
            for sample in range(args.repeats):
                # 交替先后顺序，减少推理机的冷启动和跨会话缓存对某一组的偏差。
                first = (index + sample) % 2 == 1
                for friendly in (first, not first):
                    arms[friendly].append(await run_case(service, case, friendly, args.timeout))
    baseline, experiment = summarize(arms[False]), summarize(arms[True])
    metrics = ("cache_hit_rate", "ttft_p50_ms", "ttft_p95_ms", "pass_at_1", "pass_power_k", "average_steps")
    deltas = {key: experiment[key] - baseline[key] if experiment[key] is not None and baseline[key] is not None else None
              for key in metrics}
    return {"k": args.repeats, "mock_llm": args.mock_llm, "baseline": baseline, "cache_friendly": experiment,
            "delta": deltas, "runs": {"baseline": arms[False], "cache_friendly": arms[True]}}


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare identical golden cases with prefix mode A and B")
    parser.add_argument("--cases", type=Path, default=HERE / "examples.json")
    parser.add_argument("--repeats", type=int, default=1)
    add_common_arguments(parser)
    args = parser.parse_args()
    if args.repeats < 1 or args.timeout <= 0:
        parser.error("repeats and timeout must be positive")
    with TemporaryDirectory(prefix="aethercore-ab-") as directory:
        result = asyncio.run(compare(args, Path(directory)))

    def display(key, value, *, delta=False):
        if value is None:
            return "—"
        if key.startswith("pass_") or key == "cache_hit_rate":
            return f"{value * 100:+.1f} pp" if delta else f"{value:.1%}"
        return f"{value:+.2f}" if delta else f"{value:.2f}"

    markdown = "\n".join(["# Prefix cache A/B", "", "| Metric | A: baseline | B: cache-friendly | B - A |", "| --- | ---: | ---: | ---: |",
        *(f"| {key} | {display(key, result['baseline'][key])} | {display(key, result['cache_friendly'][key])} | {display(key, delta, delta=True)} |"
          for key, delta in result["delta"].items())])
    write_report(result, markdown, args.output)
    return 0 if result["baseline"]["pass_power_k"] == result["cache_friendly"]["pass_power_k"] == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
