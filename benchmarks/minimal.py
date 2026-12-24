"""Optional baseline: a plain tool loop with no planner, memory or hidden retries."""
import json
import sys
import urllib.request


def post(url, payload):
    request = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=75) as result:
        return json.load(result)


def solve(url, prompt):
    fn = dict(name="operate", description="read 查询业务，write 提交。op 为 read 或 write，value 为任务指定的提交值。",
              parameters={"type":"object", "properties":{"op":{"type":"string"}, "value":{"type":"string"}},
                          "required":["op"]})
    messages = [{"role": "user", "content": prompt}]
    while True:
        body = post(url+"/v1/chat/completions", {"messages":messages, "tools":[{"type":"function","function":fn}]})
        reply = body["choices"][0]["message"]
        if not reply.get("tool_calls"):
            return reply.get("content") or ""
        messages.append(reply)
        for call in reply["tool_calls"]:
            state = post(url+"/operate", json.loads(call["function"]["arguments"]))
            messages.append(dict(role="tool", tool_call_id=call["id"], content=state))


if __name__ == "__main__":
    print(json.dumps({"result":solve(sys.argv[1], sys.stdin.read())}))
