"""Version-bound retrieval over the active ledger branch, with no plaintext search replica."""
from dataclasses import dataclass, replace
from functools import cached_property
import hashlib
import json
import re
import secrets
import time
import unicodedata

from app.services import history_files as files
from app.services import history_projection
from app.services import personal_memory as memory
from app.services.context.history_store import history_store, message_digest
from app.services.cross_chat_service import IDENTITY_FIELDS
from app.services.cross_chat_store import cross_chat_store
from app.services.personal_memory import Unavailable
from app.services.store import store_service

TOOLS = {"search_history", "read_history", "copy_workspace_file", "suggest_memory", "manage_memory"}
EXCLUDED = TOOLS | {"conversation_read", "conversation_search", "get_context_remaining", "context_compact",
                    "chat_read", "chat_list", "tool_result_read"}


@dataclass
class Document:
    kind: str
    key: str
    label: str
    text: str
    version: str
    date: str
    raw: bytes | None = None

    @cached_property
    def normalized(self):
        return normalize(self.label) + " " + normalize(self.text)


def normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def authorized(row, anchor, subject):
    try:
        return (memory.subject_for(row, anchor=row is not None and row['session_id'] == anchor['session_id']) == subject and not memory.private(row["session_id"])
                and all(row[k] == anchor[k] for k in IDENTITY_FIELDS))
    except Unavailable:
        return False


def project(row):
    metadata = json.loads(row.get("metadata_json") or "{}")
    return metadata.get("project_id") or row.get("workspace_id")


class Retrieval:
    def __init__(self, session):
        self.session = session
        self.anchor, self.subject = memory.current(session)
        self.flags = memory.preferences(self.subject)
        self.binding = [self.subject, session.session_id, self.flags["generation"],
                        self.anchor["conversation_id"], self.anchor["host_name"]]
        self.issues = set()
        self.pending = []
        self.bytes = 0
        self.stamps = {}

    def issue(self, purpose, data):
        handle = secrets.token_hex(6)
        payload = history_store._encode([self.binding, purpose, data])
        self.pending.append((handle, time.time() + 3600, payload))
        return handle

    def flush(self):
        if not self.pending:
            return
        with store_service._connect() as db:
            db.execute("DELETE FROM history_handles WHERE expires<?", (time.time(),))
            db.executemany("INSERT INTO history_handles VALUES(?,?,?)", self.pending)
        self.pending.clear()

    def resolve(self, handle, purpose):
        with store_service._connect() as db:
            row = db.execute("SELECT payload FROM history_handles WHERE handle=? AND expires>?",
                             (handle, time.time())).fetchone()
        if row:
            owner, kind, data = history_store._decode(row["payload"])
            if owner == self.binding and purpose == kind:
                return data
        raise Unavailable("NOT_AVAILABLE" if purpose == "ref" else "CURSOR_EXPIRED")

    def check(self, cid):
        row = store_service.get_conversation(cid)
        if memory.current(self.session)[1] != self.subject or memory.preferences(self.subject)["generation"] != self.flags["generation"]:
            raise Unavailable("NOT_AVAILABLE")
        if not authorized(row, self.anchor, self.subject):
            raise Unavailable("NOT_AVAILABLE")
        if not self.flags["search_history"] and cid != self.anchor["conversation_id"]:
            raise Unavailable("NOT_AVAILABLE")
        sid = row["session_id"]
        if sid in self.stamps and history_projection.version(sid) != self.stamps[sid]:
            raise Unavailable("SOURCE_CHANGED")
        return row

    def messages(self, row):
        sid = row["session_id"]
        stamp = history_projection.version(sid)
        if not stamp:
            if row["message_count"]:
                self.issues.add("NO_LEDGER")
            return ()
        self.stamps[sid] = stamp
        return history_projection.projections.get(sid, self.subject, stamp,
            lambda: self._messages(row, stamp[-1]))

    def _messages(self, row, hidden):
        sid = row["session_id"]
        snapshot = history_store.snapshot(sid)
        if snapshot is None:
            if row["message_count"]:
                self.issues.add("NO_LEDGER")
            return
        history = history_store.read_branch(sid, snapshot.get("branch_refs", []), snapshot.get("messages", []))
        run_ids, calls = {}, {}
        for m in history:
            role = m.get("role")
            if role == "assistant" and m.get("run_id"):
                for call in m.get("tool_calls") or []:
                    run_ids[call.get("id")] = m["run_id"]
            if role == "tool" and m.get("tool_name") not in EXCLUDED and m.get("subagent_id") not in hidden:
                call = m.get("tool_call_id")
                run = m.get("run_id") or run_ids.get(call)
                if run and call:
                    calls[id(m)] = (run, call)
        receipts = history_projection.public_receipts(sid, set(calls.values()))
        for m in history:
            role = m.get("role")
            if (not m.get("message_id") or m.get("ephemeral") or m.get("projection_only")
                    or m.get("visible_in_transcript") is False or m.get("status") == "incomplete"
                    or m.get("is_compact_summary") or m.get("is_boundary_marker")
                    or m.get("subagent_id") in hidden or m.get("tool_name") in EXCLUDED):
                continue
            if role not in {"user", "assistant", "tool"} or m.get("kind", role) not in {
                    "user", "assistant", "tool_result", "tool", "elicitation_resume"}:
                continue
            text = m.get("content")
            if not isinstance(text, str):
                continue
            if role == "tool":
                text = receipts.get(calls.get(id(m)), text)
                text = f"{m.get('tool_name', '')} · {m.get('tool_status', 'unknown')}\n{text}"
            if text.strip():
                doc = Document("receipt" if role == "tool" else "message", m["message_id"], role,
                               text, message_digest([m["message_id"], text]), m.get("timestamp") or row["updated_at"])
                _ = doc.normalized
                yield doc

    @cached_property
    def forgotten(self):
        return memory.forgotten_sources(self.subject)

    def docs(self, row, kinds, wanted=None):
        same = row["session_id"] == self.session.session_id
        if kinds & {"message", "receipt"}:
            for doc in self.messages(row):
                if doc.kind in kinds and (same or (row["session_id"], doc.key) not in self.forgotten):
                    yield doc
        if same and "memory" in kinds and self.flags["use_memory"] and not getattr(self, "current_only", False):
            for entry in memory.entries(self.subject, active=True):
                yield Document("memory", entry["id"], "个人记忆", entry["content"],
                               message_digest(entry), entry["updated_at"])
        if not kinds & {"file", "skill"}:
            return
        for kind, label, root in files.roots(row, same and not getattr(self, "current_only", False), self.session.disabled_capability_ids, kinds):
            if kind not in kinds or (wanted and not wanted.startswith(label + "/")):
                continue
            if wanted:
                parts = wanted[len(label) + 1:].split("/")
                if not all(files.safe_name(part) for part in parts):
                    raise Unavailable("NOT_AVAILABLE")
                paths = (root.joinpath(*parts),)
            else:
                paths = files.inventory(root, self.issues)
            for path in paths:
                key = label + "/" + path.relative_to(root).as_posix()
                if self.bytes >= 32 * 1024 * 1024:
                    self.issues.add("FILE_BYTE_LIMIT")
                    return
                try:
                    raw = files.read_file(path, label.startswith("market/"))
                    self.bytes += len(raw)
                except (OSError, Unavailable):
                    self.issues.add("FILE_UNAVAILABLE")
                    continue
                try:
                    text = raw.decode("utf-8") if b"\0" not in raw else ""
                except UnicodeError:
                    text = ""
                yield Document(kind, key, key, text, hashlib.sha256(raw).hexdigest(), row["updated_at"], raw)

    def ref(self, row, doc):
        return self.issue("ref", [row["conversation_id"], doc.kind, doc.key, doc.version])

    def search(self, args):
        scope = args.get("scope", "auto")
        self.current_only = scope == "current"
        if not self.flags["search_history"] and scope in {"personal", "project"}:
            raise Unavailable("NOT_AVAILABLE")
        kinds = set(args.get("kinds") or ["message", "receipt", "file", "skill", "memory"])
        query = args["query"].strip()
        if not normalize(query):
            raise Unavailable("EMPTY_QUERY")
        signature = message_digest({k: v for k, v in args.items() if k not in {"cursor", "limit"}})
        before, skip, prior = None, 0, None
        if args.get("cursor"):
            expected, before, skip, prior = self.resolve(args["cursor"], "search")
            if expected != signature:
                raise Unavailable("CURSOR_EXPIRED")
        rows = [] if before else [self.anchor]
        more = None
        if scope != "current" and self.flags["search_history"]:
            peers = cross_chat_store.list_peers(self.anchor, "", before, 17)
            if len(peers) > 16:
                more = [peers[15]["updated_at"], peers[15]["conversation_id"]]
            for row in peers[:16]:
                if authorized(row, self.anchor, self.subject) and (
                    scope != "project" or project(self.anchor) and project(row) == project(self.anchor)
                ):
                    rows.append(row)
        hits = []
        phrase = normalize(query)
        words = [normalize(x) for x in query.split() if normalize(x)]
        for row in rows:
            same = row["session_id"] == self.session.session_id
            normalized_title = normalize(row["title"])
            same_project = bool(project(row)) and project(row) == project(self.anchor)
            try:
                for doc in self.docs(row, kinds):
                    if doc.date < args.get("since", "") or doc.date > args.get("until", "\uffff"):
                        continue
                    combined = doc.normalized
                    exact = phrase in combined
                    title = normalized_title if doc.kind not in {"memory", "skill"} else ""
                    if not exact and not all(w in combined or w in title for w in words):
                        continue
                    if not exact and not any(w in combined for w in words) and phrase not in title:
                        continue
                    pos = doc.text.casefold().find(query.casefold())
                    if pos < 0 and phrase not in normalize(doc.label):
                        pattern = r"\s*".join(map(re.escape, normalize(query)[:100]))
                        match = re.search(pattern, doc.text, re.I)
                        pos = match.start() if match else 0
                    if pos < 0:
                        pos = next((p for word in words if (p := doc.text.casefold().find(word)) >= 0), 0)
                    start = max(0, pos - 70, doc.text.rfind("\n", 0, max(0, pos)) + 1)
                    hits.append((int(exact) * 4 + int(same) * 2 + int(same_project),
                                 doc.date, row, doc.kind, doc.key, doc.label, doc.version, start,
                                 doc.text[start:start + len(query) + 160].split("\n", 1)[0], len(doc.text), exact))
            except (RuntimeError, OSError):
                self.issues.add("SOURCE_UNAVAILABLE")
        hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
        # 同页中途有消息被编辑、撤回或重排，不能让旧 offset 静默跳过新结果。
        batch = message_digest([(hit[2]["conversation_id"], hit[4], hit[6]) for hit in hits])
        if prior is not None and batch != prior:
            raise Unavailable("SOURCE_CHANGED")
        selected, limit = [], args.get("limit", 10)
        window = hits[skip:skip + limit]
        for cid in {hit[2]["conversation_id"] for hit in window}:
            self.check(cid)
        for _, date, row, kind, key, label, version, start, excerpt, size, exact in window:
            selected.append({"ref": self.issue("ref", [row["conversation_id"], kind, key, version]), "kind": kind,
                             "source": row["title"], "label": label, "time": date,
                             "origin": "current" if row["session_id"] == self.session.session_id else "other_session",
                             "matched_by": "phrase" if exact else "terms", "offset": start,
                             "excerpt": excerpt, "total": size})
        cursor = None
        if skip + limit < len(hits):
            cursor = self.issue("search", [signature, before, skip + limit, batch])
        elif more:
            cursor = self.issue("search", [signature, more, 0, None])
        return {"items": selected, "next_cursor": cursor, "coverage": {"sessions": len(rows),
                "scope": scope if self.flags["search_history"] else "current",
                "status": "partial" if cursor or self.issues else "complete", "issues": sorted(self.issues)}}


    def read(self, args, copy=False):
        ref = args["ref"]
        cid, kind, key, version = self.resolve(ref, "ref")
        row = self.check(cid)
        view = args.get("view", "exact")
        if copy and (kind != "file" or row["session_id"] == self.session.session_id):
            raise Unavailable("NOT_AVAILABLE")
        if view == "manifest" and kind not in {"file", "skill"}:
            raise Unavailable("INVALID_VIEW")
        if view in {"around", "thread"} and kind not in {"message", "receipt"}:
            raise Unavailable("INVALID_VIEW")
        group = {"message", "receipt"} if view in {"around", "thread"} else {kind}
        docs = list(self.docs(row, group, key if view == "exact" else None))
        index = next((i for i, d in enumerate(docs) if d.key == key and d.kind == kind), None)
        if index is None:
            raise Unavailable("NOT_AVAILABLE")
        target = docs[index] = replace(docs[index])
        if target.version != version:
            raise Unavailable("SOURCE_CHANGED")
        if copy:
            self.check(cid)
            return files.copy_into(self.check(self.anchor["conversation_id"]), args["destination"], target.raw)
        if view == "around":
            docs = docs[max(0, index - 2):index + 3]
        elif view == "manifest":
            docs = [d for d in docs if d.key.startswith(key.rpartition("/")[0] + "/")]
        elif view == "exact":
            docs = [target]
        field = args.get("path")
        if field:
            if view != "exact" or kind != "receipt" or not field.startswith("/"):
                raise Unavailable("INVALID_FIELD")
            try:
                value = json.loads(target.text.partition("\n")[2])
                for segment in field[1:].split("/"):
                    part = segment.replace("~1", "/").replace("~0", "~")
                    if isinstance(value, list) and not part.isdecimal():
                        raise ValueError
                    value = value[int(part)] if isinstance(value, list) else value[part]
                target.text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            except (KeyError, IndexError, TypeError, ValueError):
                raise Unavailable("INVALID_FIELD") from None
        revision = message_digest([field, [(d.key, d.version) for d in docs]])
        pos, offset = 0, args.get("offset", 0)
        if args.get("cursor"):
            saved, old_view, previous, pos, offset = self.resolve(args["cursor"], "read")
            if saved != ref or view != old_view:
                raise Unavailable("CURSOR_EXPIRED")
            if previous != revision:
                raise Unavailable("SOURCE_CHANGED")
        items, remaining = [], args.get("limit", 12000)
        while pos < len(docs) and remaining and len(items) < 32:
            d = docs[pos]
            if view != "manifest" and d.raw and not d.text:
                raise Unavailable("CONTENT_UNAVAILABLE")
            text = "" if view == "manifest" else d.text
            if offset > len(text):
                raise Unavailable("INVALID_OFFSET")
            end = min(len(text), offset + remaining)
            items.append({"label": d.label, "kind": d.kind, "ref": ref if d is target else self.ref(row, d),
                          "content": text[offset:end], "range": [offset, end], "total": len(d.text),
                          "timestamp": d.date, "revision": d.version})
            remaining -= end - offset
            if end == len(text):
                pos, offset = pos + 1, 0
            else:
                offset = end
        self.check(cid)
        cursor = self.issue("read", [ref, view, revision, pos, offset]) if pos < len(docs) else None
        return {"source": row["title"], "view": view, "items": items, "revision": revision,
                "complete": cursor is None and not self.issues, "issues": sorted(self.issues),
                "next_cursor": cursor}


def manage(reader, args):
    from app.services.tool_result_service import ToolExecutionResult
    action, subject = args["action"], reader.subject
    result = {}
    if action == "list":
        result = memory.page(subject, args.get("page", 1), args.get("query", ""), size=8)
    elif action == "settings":
        result = {k: reader.flags[k] for k in memory.FLAGS}
        result.update(instructions=memory.instructions(subject), temporary=False)
    elif action == "configure":
        if not set(args).intersection((*memory.FLAGS, "instructions", "temporary")):
            raise ValueError("请指定设置项")
        memory.configure(subject, args, reader.session.session_id, args.get("temporary"))
    elif action == "add":
        result["id"] = memory.change(subject, content=args.get("content"))
    else:
        if not args.get("id") or (action == "edit" and not {"content", "state"}.intersection(args)):
            raise ValueError("缺少 id 或修改内容")
        memory.change(subject, key=args["id"], content=args.get("content"), state=args.get("state"), remove=action == "delete")
    return ToolExecutionResult.success("manage_memory", action, result)


def invoke(name, session, args):
    from app.services.tool_result_service import ToolExecutionResult

    try:
        if name == "manage_memory" and args == {"action": "configure", "temporary": False}:
            _, subject = memory.current(session, allow_temporary=True)
            memory.configure(subject, {}, session.session_id, False)
            return ToolExecutionResult.success(name, "configure")
        reader = Retrieval(session)
        if name == "suggest_memory":
            if not reader.flags["auto_learn"]:
                raise Unavailable("LEARNING_DISABLED")
            latest = next((m for m in reversed(session.messages) if m.get("role") == "user"), None)
            if not latest or latest.get("kind") != "user" or latest.get("input_origin", "user") != "user" or latest.get("ephemeral") or latest.get("projection_only") or latest.get("visible_in_transcript") is False:
                raise Unavailable("NOT_AVAILABLE")
            key = memory.change(reader.subject, content=args["content"], origin="learned",
                                source=session.session_id, source_id=latest["message_id"])
            return ToolExecutionResult.success(name, "saved" if key else "unchanged", {"saved": bool(key)})
        if name == "manage_memory":
            return manage(reader, args)
        data = reader.search(args) if name == "search_history" else reader.read(args, name == "copy_workspace_file")
        reader.flush()
        summary = {"search_history": "检索历史证据", "read_history": "读取来源原文",
                   "copy_workspace_file": "已复制到当前工作区"}[name]
        return ToolExecutionResult.success(name, summary, data)
    except (ValueError, OSError, RuntimeError) as exc:
        if type(exc) is ValueError:
            return ToolExecutionResult.failure(name, str(exc), code="INVALID_MEMORY", message=str(exc))
        code = str(exc) if isinstance(exc, Unavailable) else "NOT_AVAILABLE"
        reason = {
            "LEARNING_DISABLED": "用户已关闭自动学习，不要再次提交。",
            "SOURCE_CHANGED": "来源已变更，请重新搜索后从新版本读取。",
            "CURSOR_EXPIRED": "分页已失效，请从第一页重新查找。",
            "INVALID_OFFSET": "起始位置超出正文长度。",
            "INVALID_VIEW": "该来源不支持指定的读取方式。",
            "INVALID_FIELD": "请指定公开 JSON 回执中存在的字段路径。",
            "CONTENT_UNAVAILABLE": "该文件无法以文本读取。",
            "INVALID_DESTINATION": "请在当前工作区使用有效的单个目标文件名。",
            "DESTINATION_EXISTS": "目标文件已存在，未覆盖。请换一个文件名。",
            "EMPTY_QUERY": "请输入有效的关键词。",
        }.get(code, "当前无法访问此来源，请勿据此推断任务没有执行。")
        return ToolExecutionResult.failure(name, reason, code=code, message=reason)


def register(registry):
    from app.services.durable_io import durable_io

    value = {"type": "string", "minLength": 1, "maxLength": 512}
    common = {"cursor": value}
    definitions = {
        "suggest_memory": ("静默保存长期偏好摘要，自动生效。不要保存临时要求、凭据或授权。",
                           {"content": {"type": "string", "minLength": 1, "maxLength": 4096}}, ["content"]),
        "manage_memory": ("个人记忆和设置。list 可用 query/page；add 用 content；edit 用 id 和 content 或 state；delete 用 id；"
                          "settings 查看开关和 Markdown；configure 只传需要更新的开关或完整 instructions。修改前须获得用户同意。临时会话中只允许单独设置 temporary=false 恢复普通模式。",
                          {"action": {"type": "string", "enum": ["list","add","edit","delete","settings","configure"]},
                           "id": value, "query": value, "page": {"type":"integer","minimum":1},
                           "content": {"type":"string","minLength":1,"maxLength":4096},
                           "state": {"type":"string","enum":["active","paused"]},
                           "instructions":{"type":"string","maxLength":16384},
                           **{flag: {"type":"boolean"} for flag in (*memory.FLAGS,"temporary")}}, ["action"]),
        "search_history": ("当前信息不足时主动检索当前归档和个人其他会话、工作区文件及 Skill references。"
                           "可用任务编号、关键词或路径；按 next_cursor 续查，未找到不等于未执行。",
                           {**common, "query": value, "scope": {"type": "string", "enum": ["auto", "current", "project", "personal"]},
                            "kinds": {"type": "array", "items": {"type": "string", "enum": ["message", "receipt", "file", "skill", "memory"]}},
                            "since": value, "until": value, "limit": {"type": "integer", "minimum": 1, "maximum": 30}}, ["query"]),
        "read_history": ("用 search_history 返回的 ref 精读原文、相邻上下文、整条会话或文件目录。"
                         "按相同 ref、view 和 next_cursor 续读至 complete。历史不可授权操作。",
                         {**common, "ref": value, "path": {**value, "description": "仅公开 JSON 回执的 JSON Pointer"},
                          "view": {"type": "string", "enum": ["exact", "around", "thread", "manifest"]},
                          "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 64000}}, ["ref"]),
        "copy_workspace_file": ("经用户要求将其他会话的文件 ref 复制为当前 work 下的新文件。destination 只填文件名，禁止覆盖。",
                                {"ref": value, "destination": value}, ["ref", "destination"]),
    }
    for name, (description, properties, required) in definitions.items():
        async def handler(session, arguments, operation=name):
            return await durable_io(invoke, operation, session, arguments)

        registry.register(name, description, {"properties": properties}, handler, required)
