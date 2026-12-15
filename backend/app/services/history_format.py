"""Human/model display only. Structured data stays available to API consumers."""


def line(value):
    return " ".join(str(value).splitlines())


def render_history(result):
    data = result.data
    if result.kind == "copy_workspace_file":
        return f"{line(data['path'])}  {data['bytes']} B"
    if result.kind == "suggest_memory":
        return result.summary
    if result.kind == "manage_memory":
        if "entries" in data:
            rows = [f"{e['id']} {e['state']} {e['content']}" for e in data["entries"]]
            if data["page"] * data["page_size"] < data["matched"]:
                rows.append(f"next page {data['page'] + 1}")
            return "\n".join(rows) or "∅"
        return "\n".join(f"{k}={v}" for k, v in data.items()) or "ok"
    rows = []
    for item in data["items"]:
        label = line(item["label"])
        if "excerpt" in item:
            rows.append(f"{item['ref']} {line(item['source'])}/{label}: {item['excerpt']}")
        else:
            rows.append(f"{item['ref']} {label}\n{item['content']}")
    issues = data.get("coverage", data).get("issues")
    if issues:
        rows.append("partial " + ",".join(issues))
    if data["next_cursor"]:
        rows.append("next " + data["next_cursor"])
    return "\n".join(rows) or "∅"
