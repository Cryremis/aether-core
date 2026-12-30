"""Cluster paired comparisons. No independent-trial assumption for repeated runs."""
from collections import defaultdict
from itertools import product
from random import Random
from statistics import mean, median


def token_count(row):
    if len(row["usage"]) != row["requests"]:
        return None
    return sum(u["inp"] + u["out"] for u in row["usage"])


def sign_flip(groups):
    """Exact two-sided test under exchangeability within independent task families."""
    nonzero = [d for d in groups if abs(d) > 1e-10]
    if not nonzero:
        return 1.0
    if len(nonzero) > 16:
        return None
    observed = abs(sum(nonzero))
    count = sum(abs(sum(v * sign for v, sign in zip(nonzero, signs))) >= observed - 1e-10
                for signs in product((-1, 1), repeat=len(nonzero)))
    return count / 2**len(nonzero)


def paired_difference(values, families, *, draws=10000, primary=False):
    """values = (case_id, difference) pairs, including all repetitions.

    每次同时抽取整组任务及其全部轮次，保留 A/B 的相同任务和同轮关系。
    完整配对分析使用等权试验，成功交集分析仅作为条件性描述。
    """
    if not values:
        return None
    clusters = defaultdict(list)
    for case, diff in values:
        clusters[families.get(case, case)].append(diff)
    totals = [(sum(block), len(block)) for block in clusters.values()]
    n = len(totals)
    target = mean(v for _, v in values)
    out = dict(delta=target, groups=n, pairs=len(values),
               higher=sum(v > 0 for _, v in values), lower=sum(v < 0 for _, v in values))
    if primary:
        out["p"] = sign_flip([total for total, _ in totals])
    if n < 2 or all(abs(total/count-target) < 1e-10 for total, count in totals):
        return out
    rng = Random(122203)
    sample = []
    for _ in range(draws):
        choice = rng.choices(totals, k=n)
        sample.append(sum(pair[0] for pair in choice) / sum(pair[1] for pair in choice))
    sample.sort()
    out["ci"] = [sample[int(.025*draws)], sample[int(.975*draws)-1]]
    return out


def adjust_holm(tests):
    ranking = sorted((x["p"], i) for i, x in enumerate(tests) if x and x.get("p") is not None)
    if len(ranking) != len(tests):
        return
    bound = 0
    for rank, (p, i) in enumerate(ranking):
        bound = max(bound, min(1, (len(ranking) - rank)*p))
        tests[i]["holm"] = bound


def study_summary(manifest, rows, paired):
    agents = manifest["agents"]
    families = manifest.get("families", {})
    k = manifest["repeats"]
    index = {(r["case"], r["rep"], r["agent"]): r for r in rows if r["case"] in paired}
    cells = [(case, rep) for case in paired for rep in range(k)]
    if not cells:
        return {}
    metrics = {"success": lambda x: int(x["passed"]), "elapsed": lambda x: x["elapsed"],
               "active": lambda x: x.get("active"), "tokens": token_count}
    comparisons, systems = {}, {}
    for a in agents:
        selected = [index[c,r,a] for c, r in cells]
        passes = [sum(index[c,r,a]["passed"] for r in range(k)) for c in paired]
        systems[a] = dict(stable=passes.count(k), variable=sum(0 < v < k for v in passes),
                          never=passes.count(0), by_round=[sum(index[c,r,a]["passed"] for c in paired)
                                                        for r in range(k)])
        for metric, get in metrics.items():
            vals = [get(row) for row in selected]
            if None not in vals:
                systems[a][metric] = {"mean": mean(vals), "median": median(vals)}
        if a == agents[0]:
            continue
        comparisons[a] = {}
        for metric, get in metrics.items():
            # 主对照的值减去参照系统。成功率越高越好，耗时和用量越低越好。
            pairs = [(c, index[c,r,agents[0]], index[c,r,a]) for c,r in cells]
            if any(get(row) is None for _, left, right in pairs for row in (left, right)):
                continue
            differences = [(c, get(left) - get(right)) for c,left,right in pairs]
            info = paired_difference(differences, families, primary=metric=="success")
            wins = [(c, get(left) - get(right)) for c,left,right in pairs if left["passed"] and right["passed"]]
            if wins and metric != "success":
                info["both_passed"] = {"n": len(wins), "delta": mean(v for _,v in wins)}
            comparisons[a][metric] = info
    adjust_holm([v["success"] for v in comparisons.values()])
    return dict(comparisons=comparisons, systems=systems,
                families=len({families.get(c,c) for c in paired}), pairs=len(cells))
