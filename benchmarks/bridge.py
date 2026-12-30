"""Local protocol adapter. The real provider key stays in the parent process."""
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx


def encode(obj):
    return json.dumps(obj, ensure_ascii=False)


def plain(content):
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if p.get("type") in ("text", "input_text", "output_text"))
    return content or ""


def convert(body):
    items = []
    if body.get("system"):
        items.append({"role": "system", "content": plain(body["system"])})
    for msg in body["messages"]:
        role = msg["role"]
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": msg["tool_call_id"],
                          "output": plain(msg["content"])})
            continue
        blocks = msg.get("content")
        if not isinstance(blocks, list):
            blocks = [{"type": "text", "text": blocks}]
        for p in blocks:
            if p["type"] == "tool_use":
                items.append({"type": "function_call", "name": p["name"], "call_id": p["id"],
                              "arguments": encode(p["input"])})
            elif p["type"] == "tool_result":
                items.append({"type": "function_call_output", "call_id": p["tool_use_id"],
                              "output": plain(p["content"]) or "OK"})
            elif p["type"] == "text" and p.get("text"):
                items.append({"role": role, "content": p["text"]})
        for call in msg.get("tool_calls") or []:
            items.append({"type": "function_call", "call_id": call["id"], **call["function"]})
    tools = []
    for t in body.get("tools", []):
        fn = t.get("function", t)
        name = fn["name"]
        # 只开放隔离宿主和 AetherCore 的工具目录入口，阻断本机文件与命令工具。
        if name in ("operate", "mcp__bench__operate", "call_tool", "discover_tools"):
            tools.append({"type": "function", "name": name, "description": fn.get("description", ""),
                          "parameters": fn.get("parameters", fn.get("input_schema", {}))})
    return items, tools


def render(data, anthropic, stream):
    usage = data["usage"]
    inp, out = usage["input_tokens"], usage["output_tokens"]
    blocks = []
    for item in data["output"]:
        if item["type"] == "function_call":
            blocks.append({"type": "tool_use", "id": item["call_id"], "name": item["name"],
                           "input": json.loads(item["arguments"])})
        elif item["type"] == "message":
            blocks.append({"type": "text", "text": plain(item["content"])})
    calls = [p for p in blocks if p["type"] == "tool_use"]
    if not blocks:
        raise ValueError("empty_response")
    model = data["model"]
    if anthropic:
        reason = "tool_use" if calls else "end_turn"
        message = dict(type="message", id="msg_bench", role="assistant", model=model, content=[],
                       stop_reason=None, stop_sequence=None, usage=dict(input_tokens=inp, output_tokens=0))
        if not stream:
            return encode({**message, "content": blocks, "stop_reason": reason,
                           "usage": dict(input_tokens=inp, output_tokens=out)})
        events = [{"type": "message_start", "message": message}]
        for i, p in enumerate(blocks):
            if p["type"] == "tool_use":
                start = {**p, "input": {}}
                delta = dict(type="input_json_delta", partial_json=encode(p["input"]))
            else:
                start = dict(type="text", text="")
                delta = dict(type="text_delta", text=p["text"])
            events.extend([dict(type="content_block_start", index=i, content_block=start),
                           dict(type="content_block_delta", index=i, delta=delta),
                           dict(type="content_block_stop", index=i)])
        events.extend([dict(type="message_delta", delta=dict(stop_reason=reason, stop_sequence=None),
                            usage=dict(output_tokens=out)), dict(type="message_stop")])
        return "".join(f"event: {e['type']}\ndata: {encode(e)}\n\n" for e in events)
    msg = {"role": "assistant", "content": plain(blocks) or None}
    if calls:
        msg["tool_calls"] = [dict(id=p["id"], type="function", function=dict(name=p["name"], arguments=encode(p["input"])))
                             for p in calls]
    reason = "tool_calls" if calls else "stop"
    stats = dict(prompt_tokens=inp, completion_tokens=out, total_tokens=inp+out)
    base = dict(model=model, id="chatcmpl-bench", created=int(time.time()))
    if not stream:
        return encode(dict(**base, object="chat.completion", choices=[dict(index=0, message=msg, finish_reason=reason)], usage=stats))
    for i, c in enumerate(msg.get("tool_calls", [])):
        c["index"] = i
    chunks = [dict(choices=[dict(index=0, delta=msg, finish_reason=None)]),
              dict(choices=[dict(index=0, delta={}, finish_reason=reason)]), dict(choices=[], usage=stats)]
    return "".join("data: "+encode(dict(**base, object="chat.completion.chunk", **c))+"\n\n" for c in chunks)+"data: [DONE]\n\n"


def filter_auxiliary(data, tools):
    """A text-only side request can never grant tool access. Never invent a text reply."""
    if tools or not any(x["type"] == "message" and plain(x["content"]).strip() for x in data["output"]):
        return 0
    before = len(data["output"])
    data["output"] = [x for x in data["output"] if x["type"] != "function_call"]
    return before - len(data["output"])


class Bridge:
    def __init__(self, world, endpoint, key, model, limit):
        self.world, self.limit = world, limit
        self.stats, self.events, self.error = [], [], ""
        self.windows = []
        self.ignored_auxiliary = 0
        self.lock = threading.Lock()
        token = "/" + secrets.token_urlsafe(22)
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, code, data, stream=False):
                raw = data.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if not self.path.startswith(token + "/"):
                    return self.send(403, "{}")
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if self.path == token + "/operate":
                        with bridge.lock:
                            value = world.operate(**body)
                        return self.send(200, encode(value))
                    if "/count_tokens" in self.path:
                        return self.send(200, encode({"input_tokens": len(encode(body))//4}))
                    items, tools = convert(body)
                    adapter = getattr(world, "adapter", None) if tools else None
                    if adapter and world.closed.is_set():
                        final = dict(model=model, usage=dict(input_tokens=0, output_tokens=0),
                                     output=[dict(type="message", content="DONE")])
                        stream = body.get("stream", False)
                        return self.send(200, render(final, "/messages" in self.path, stream), stream)
                    if adapter:
                        items, tools = adapter.to_provider(items, tools)
                    with bridge.lock:
                        if len(bridge.events) >= limit or bridge.error:
                            return self.send(400, '{"error":{"message":"trial ended"}}')
                        bridge.events.append([t["name"] for t in tools])
                    sent = time.monotonic()
                    req = dict(model=model, input=items, tools=tools, stream=False, max_output_tokens=2048,
                               thinking={"type": "disabled"})
                    response = httpx.post(endpoint, headers={"Authorization": "Bearer "+key},
                                          json=req, timeout=65, follow_redirects=False)
                    response.raise_for_status()
                    data = response.json()
                    if tools:
                        bridge.windows.append((sent, time.monotonic()))
                    u = data["usage"]
                    bridge.stats.append(dict(model=data["model"], inp=u["input_tokens"], out=u["output_tokens"],
                                             cached=(u.get("input_tokens_details") or {}).get("cached_tokens", 0)))
                    with bridge.lock:
                        bridge.ignored_auxiliary += filter_auxiliary(data, tools)
                    for item in data["output"]:
                        if item["type"] == "function_call" and item["name"] not in {t["name"] for t in tools}:
                            raise ValueError("unknown tool")
                    if adapter:
                        adapter.to_client(data)
                    stream = body.get("stream", False)
                    self.send(200, render(data, "/messages" in self.path, stream), stream)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as exc:
                    bridge.error = type(exc).__name__
                    if isinstance(exc, httpx.HTTPStatusError):
                        bridge.error += str(exc.response.status_code)
                    self.send(400, '{"error":{"type":"invalid_request_error","message":"bridge request failed"}}')

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self.server.server_port) + token

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True).start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
