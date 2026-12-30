"""Uniform one-tool transport for real CLI clients on τ². No local business scoring."""
import concurrent.futures
import json
import queue
import threading
import uuid
from types import SimpleNamespace

from bench_runner import trial
from tasks import Case


class LiveRetail:
    def __init__(self, orch, agent, options, key):
        self.agent = agent
        self.config = SimpleNamespace(endpoint=options.endpoint, model=options.model, debug=False, timeout=360)
        self.key = key
        self.case = Case(orch.task.id, "retail", "retail", "", "")
        self.limit = options.limit
        self.calls, self.writes = [], []
        self.actions = queue.Queue()
        self.pending = self.thread = self.result = None
        self.closed = threading.Event()
        self.tools = {t.openai_schema["function"]["name"]: t.openai_schema["function"] for t in orch.agent.tools}
        if options.direct:
            self.adapter = Direct(self.tools)
            self.prompt = orch.agent.system_prompt + "\nSend customer messages as plain text. Use the listed retail functions.\n"
            return
        self.prompt = (orch.agent.system_prompt + "\nRetail functions:\n" + json.dumps(list(self.tools.values())) +
                       '\nTransport: use only the operate tool. Each turn choose exactly one action. '
                       'For any retail function call use op=read and value a JSON STRING '
                       '{"tool":"function_name","arguments":{...}}. '
                       'For every message to the customer use op=write with the English message as value. '
                       'This delivers the message and returns the next customer turn. '
                       'Do not reply outside operate until you receive SESSION_ENDED. Then finish with DONE.\n')

    def operate(self, op, value=""):
        from tau2.data_model.message import AssistantMessage, ToolCall
        if self.closed.is_set():
            return "SESSION_ENDED"
        self.calls.append((op, ""))
        if op == "write" and isinstance(value, str) and value:
            message = AssistantMessage(role="assistant", content=value)
        elif op == "read":
            try:
                payload = json.loads(value)
                name = payload["tool"]
                if name not in self.tools or not isinstance(payload["arguments"], dict):
                    raise ValueError()
                call = ToolCall(id="c"+str(len(self.calls)), name=name, arguments=payload["arguments"])
                message = AssistantMessage(role="assistant", tool_calls=[call])
            except (ValueError, KeyError, TypeError):
                return 'Pass a JSON string with "tool" and "arguments".'
        else:
            return "Use read for a retail function or write for a message to the customer."
        future = concurrent.futures.Future()
        self.actions.put((message, future))
        return future.result(timeout=75)

    def grade(self, final):
        return {"exchange": bool(self.calls)}

    def worker(self):
        try:
            self.result = trial(self.agent, self.case, 0, self.config, self.key, self.limit,
                                world_factory=lambda *_: self)
        finally:
            self.actions.put((None, None))

    def step(self, message, state):
        from tau2.data_model.message import MultiToolMessage, UserMessage
        if self.thread is None:
            self.prompt += "Customer: " + message.content
            self.thread = threading.Thread(target=self.worker, daemon=True)
            self.thread.start()
        else:
            if isinstance(message, MultiToolMessage):
                message = message.tool_messages[0]
            prefix = "Customer: " if isinstance(message, UserMessage) else "Retail result: "
            self.pending.set_result(prefix + (message.content or ""))
        action, self.pending = self.actions.get(timeout=165)
        if action is None:
            raise RuntimeError("client ended before the simulator")
        return action, state

    def finish(self, row):
        self.closed.set()
        if self.pending and not self.pending.done():
            self.pending.set_result("SESSION_ENDED")
        if self.thread:
            self.thread.join(timeout=85)
        if self.result:
            r = self.result
            row["requests"] += r["requests"]
            row["usage"].extend(dict(role="agent", **u) for u in r["usage"])
            row.update(client=r["reason"], lead=r.get("lead"), active=r.get("active"), calls=r["calls"])
            if row["reward"] is None and r["reason"]:
                row["error"] = r["reason"]


class Direct:
    """Keep each client's history, translating a simulator turn into a tool round trip."""

    def __init__(self, functions):
        self.functions = [dict(type="function", **f) for f in functions.values()]
        self.name = None

    def to_provider(self, items, tools):
        self.name = next(t["name"] for t in tools if t["name"].endswith("operate") or t["name"] == "call_tool")
        replies = set()
        for item in items:
            if item.get("type") == "function_call" and item["name"] == self.name:
                params = json.loads(item["arguments"])
                if self.name == "call_tool":
                    params = params["arguments"]
                if params["op"] == "read":
                    p = json.loads(params["value"])
                    item.update(name=p["tool"], arguments=json.dumps(p["arguments"]))
                else:
                    replies.add(item["call_id"])
                    item.clear()
                    item.update(role="assistant", content=params["value"])
            elif item.get("type") == "function_call_output" and item["call_id"] in replies:
                text = item["output"]
                item.clear()
                item.update(role="user", content=text)
        return items, self.functions

    def to_client(self, data):
        from bridge import plain
        actions = [m for m in data["output"] if m["type"] == "function_call"]
        if not actions:
            text = " ".join(plain(m["content"]) for m in data["output"] if m["type"] == "message").strip()
            if not text:
                raise ValueError("missing text")
            actions = [dict(type="function_call", call_id="customer_"+uuid.uuid4().hex, text=text)]
        for item in actions:
            if "text" in item:
                params = dict(op="write", value=item.pop("text"))
            else:
                value = json.dumps(dict(tool=item["name"], arguments=json.loads(item["arguments"])))
                params = dict(op="read", value=value)
            if self.name == "call_tool":
                params = dict(name="operate", arguments=params)
            item.update(name=self.name, arguments=json.dumps(params))
        data["output"] = actions
