"""Export reference-operation categories only. No customer data or solutions."""
import hashlib
import json
from pathlib import Path


def category(actions):
    groups = set()
    for action in actions or []:
        name = action["name"]
        for prefix, group in [("modify_", "修改订单或地址"), ("cancel_", "取消订单"),
                              ("exchange_", "换货"), ("return_", "退货")]:
            if name.startswith(prefix):
                groups.add(group)
    if not groups:
        return "查询、转人工等"
    return "多类变更" if len(groups) > 1 else groups.pop()


def export(root):
    src = root/".runtime/bench-tau2/data/tau2/domains/retail"
    tasks = (src/"tasks.json").read_bytes()
    split = json.loads((src/"split_tasks.json").read_bytes())
    data = dict(sha256=hashlib.sha256(tasks).hexdigest(), test=split["test"],
                groups={r["id"]:category(r["evaluation_criteria"]["actions"]) for r in json.loads(tasks)})
    (root/"benchmarks/results/groups.json").write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")


if __name__ == "__main__":
    export(Path(__file__).resolve().parents[1])
