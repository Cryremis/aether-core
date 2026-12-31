from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from app.services.tool_display_service import tool_display_service


class TranscriptService:
    """Manage persisted UI transcript projections."""

    _WORKBENCH_PAGE_BYTES = 512 * 1024
    _TOOL_PREVIEW_CHARS = 2_048
    _TOOL_DETAIL_CHARS = 32_768

    def notice_text(self, session, event_id: str, active=None) -> str | None:
        from app.services.context.history_store import history_store

        rows = self.current_transcript(session)
        for row in [*rows, active or {}]:
            for item in (row, *row.get("blocks", [])):
                if item.get("id") != event_id:
                    continue
                if item.get("eventType") == "context_compacted":
                    return next((r["summary"] for r in session.compaction_audit if r["id"] == event_id), None)
                if item.get("eventType") == "skill_injected":
                    return "\n\n".join(m["content"] for m in history_store.branch(session)
                        if m.get("kind") == "skill_context" and m.get("injection_id") == event_id
                        and isinstance(m.get("content"), str)) or None
        return None

    def current_transcript(self, session):
        # 运行中由增量事件更新。空闲时直接写入账本的消息也必须使热读投影失效。
        revision = session.ledger_revision
        if session.transcript_revision == revision or session.active_run or session.active_run_view:
            return session.transcript
        rows = self.build_session_transcript(session)
        if session.ledger_revision == revision and not (session.active_run or session.active_run_view):
            session.transcript = rows
            session.transcript_revision = revision
        return session.transcript

    def cursor_index(self, session, before: str) -> int:
        try:
            cursor_revision, index, anchor_id = json.loads(base64.urlsafe_b64decode(before))
            if type(index) is not int or index < 1 or not isinstance(anchor_id, str):
                raise ValueError("invalid history cursor")
        except (TypeError, ValueError, binascii.Error) as exc:
            raise ValueError("invalid history cursor") from exc
        revision = (session.context_state.get("timeline") or {}).get("revision", 0)
        transcript = self.current_transcript(session)
        if cursor_revision != revision or index >= len(transcript) or transcript[index]["id"] != anchor_id:
            raise LookupError("stale history cursor")
        return index

    def page_info(self, session, start: int, end: int | None = None):
        revision = (session.context_state.get("timeline") or {}).get("revision", 0)
        transcript = self.current_transcript(session)
        cursor = [revision, start, transcript[start]["id"]] if start else None
        return {
            "total": len(transcript), "start": start, "end": len(transcript) if end is None else end,
            "has_more": start > 0, "revision": revision,
            "next_cursor": base64.urlsafe_b64encode(json.dumps(cursor).encode()).decode() if cursor else None,
        }

    def _checked_end(self, session, end: int, revision: int):
        rows = self.current_transcript(session)
        if revision != (session.context_state.get("timeline") or {}).get("revision", 0) or end > len(rows):
            raise LookupError("stale history range")
        return rows

    def prompt_id(self, session, index: int, revision: int) -> str:
        row = self._checked_end(session, index + 1, revision)[index]
        if row["role"] != "user" or not row.get("id"):
            raise LookupError("invalid prompt")
        return row["id"]

    def prompt_index(self, session, *, end: int, revision: int, previews: bool = False):
        rows = self._checked_end(session, end, revision)
        # 首次只传行号。悬停时再取附近一小组预览，不传工具回执和隐藏的模型输入。
        if not previews:
            return [i for i in range(end) if rows[i]["role"] == "user"]
        return [{"index": i, "preview": rows[i]["content"][:200]}
                for i in range(max(0, end - 64), end) if rows[i]["role"] == "user"]

    def workbench_page(self, session, *, limit: int, before: str | None = None,
                       end: int | None = None, revision: int | None = None) -> dict[str, Any]:
        if end is not None:
            if before or revision is None:
                raise ValueError("invalid history range")
            transcript = self._checked_end(session, end, revision)
        else:
            transcript = self.current_transcript(session)
            end = self.cursor_index(session, before) if before else len(transcript)
        rows, size = [], 0
        for item in reversed(transcript[max(0, end - limit):end]):
            row = self._workbench_preview(item)
            size += len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if rows and size > self._WORKBENCH_PAGE_BYTES:
                break
            rows.append(row)
        return {"transcript": list(reversed(rows)), "transcript_page": self.page_info(session, end - len(rows), end)}

    def _workbench_preview(self, item: dict[str, Any]) -> dict[str, Any]:
        if item.get("role") != "assistant":
            return item
        blocks = []
        for block in item.get("blocks") or []:
            if block.get("kind") == "tool" and block.get("toolName") not in {"subagent_create", "subagent_send_message"}:
                output = str(block.get("outputText") or "")
                live_output = str(block.get("liveOutputText") or "")
                if len(output or live_output) > self._TOOL_PREVIEW_CHARS:
                    block = {**block, "outputText": (output or live_output)[:self._TOOL_PREVIEW_CHARS],
                             "liveOutputText": "", "detailAvailable": True}
            blocks.append(block)
        return {**item, "blocks": blocks}

    def workbench_tool_detail(self, session, message_id: str, block_id: str, offset: int) -> dict[str, Any] | None:
        for item in reversed(self.current_transcript(session)):
            if item.get("id") != message_id or item.get("role") != "assistant":
                continue
            for block in item.get("blocks") or []:
                if block.get("id") == block_id and block.get("kind") == "tool":
                    output = str(block.get("outputText") or block.get("liveOutputText") or "")
                    end = min(len(output), offset + self._TOOL_DETAIL_CHARS)
                    return {"text": output[offset:end], "next_offset": end if end < len(output) else None}
            break
        return None

    def build_session_transcript(self, session) -> list[dict[str, Any]]:
        return self._build_transcript_with_compactions(session, audit=False)

    def visible_session_messages(self, session) -> list[dict[str, Any]]:
        from app.services.context.history_store import history_store
        return [message for message in history_store.branch(session)
                if self._is_visible(message)]

    def build_audit_transcript(self, session) -> list[dict[str, Any]]:
        return self._build_transcript_with_compactions(session, audit=True)

    def _build_transcript_with_compactions(self, session, *, audit: bool) -> list[dict[str, Any]]:
        from app.services.context.history_store import history_store
        expanded = history_store.branch(session)
        return self.build_persisted_transcript(expanded, notices=session.compaction_audit, audit=audit)

    def build_persisted_transcript(self, messages, *, notices=(), audit=False):
        # An inline notice has its position from the stream. A standalone checkpoint
        # (no running turn) belongs immediately after its committed source message.
        reachable = {m["message_id"] for m in messages if m.get("message_id")}
        inline = set()
        receipts = {}
        last = {}
        for index, message in enumerate(messages):
            role = message.get("role")
            run = None if message.get("sealed_segment") else message.get("run_id")
            if role == "assistant" and self._is_visible(message):
                if run:
                    last[run] = index
                for block in message.get("blocks") or []:
                    if block.get("kind") == "runtime_notice":
                        inline.add(block["id"])
            if role == "tool" and message.get("tool_call_id"):
                receipts[run, message["tool_call_id"]] = message

        after = {}
        summaries = {}
        for record in notices:
            if record["id"] in inline:
                if audit:
                    summaries[record["id"]] = record["summary"]
                continue
            if record.get("after_message_id") not in reachable:
                continue
            from app.runtime.timeline import notice
            item = notice("context_compacted", record["id"], record)
            item.pop("kind")
            item.update(role="system_event", timestamp=record["timestamp"])
            if audit:
                item.update(summary=record["summary"],
                            detail=f"策略：{record['strategy']}；原因：{record['cause']}；{item['detail']}")
            after.setdefault(record.get("after_message_id"), []).append(item)

        rows = []
        for index, message in enumerate(messages):
            run = None if message.get("sealed_segment") else message.get("run_id")
            if self._is_visible(message):
                role = message.get("role")
                if role in {"user", "elicitation_response"}:
                    rows.append(self.transcript_item_from_committed_message(message, index=index))
                elif role == "assistant" and (not run or last[run] == index):
                    row = self._assistant_from_message(message, index=index)
                    if row:
                        for block in row["blocks"]:
                            if block["kind"] == "runtime_notice" and block["id"] in summaries:
                                block["summary"] = summaries[block["id"]]
                            if block["kind"] == "tool" and block["status"] == "running":
                                receipt = receipts.get((run, block["id"]))
                                if receipt:
                                    block["outputText"] = self._format_tool_output(receipt.get("content"))
                                    block["status"] = self._infer_tool_status(receipt.get("content"))
                        rows.append(row)
            rows.extend(after.pop(message.get("message_id"), []))
        return rows

    def transcript_item_from_committed_message(self, message: dict[str, Any], *, index: int = 0) -> dict[str, Any]:
        role = str(message.get("role") or "")
        if role == "elicitation_response":
            answers = message.get("answers")
            answers_list = answers if isinstance(answers, list) else []
            return {
                "id": str(message.get("message_id") or f"elicitation-response-{index}"),
                "role": "elicitation_response",
                "request_id": str(message.get("request_id") or ""),
                "title": str(message.get("title") or "问题已回复"),
                "summary": str(message.get("summary") or ""),
                "answers": [
                    {
                        "id": str(item.get("id") or f"answer-{index}-{answer_index}"),
                        "header": str(item.get("header") or "问题"),
                        "value": str(item.get("value") or "未填写"),
                    }
                    for answer_index, item in enumerate(answers_list)
                    if isinstance(item, dict)
                ],
                "timestamp": self._message_timestamp(message),
            }

        return {
            "id": str(message.get("message_id") or f"user-{index}"),
            "role": "user",
            "content": str(message.get("content") or ""),
            **({"attached_files": message["attached_files"]} if message.get("attached_files") else {}),
            "timestamp": self._message_timestamp(message),
        }

    def assistant_item_from_blocks(
        self,
        *,
        message_id: str,
        blocks: list[dict[str, Any]],
        elapsed_ms: int | None,
        streaming: bool = False,
        response_started_at: str | None = None,
        timestamp: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        normalized_blocks: list[dict[str, Any]] = []
        normalized_elapsed = elapsed_ms
        normalized_started_at: str | None = None

        for raw_block in blocks:
            if not isinstance(raw_block, dict):
                continue
            kind = str(raw_block.get("kind") or "")
            if kind == "elapsed":
                elapsed_value = raw_block.get("elapsed_ms")
                if isinstance(elapsed_value, int):
                    normalized_elapsed = elapsed_value
                elif isinstance(elapsed_value, float):
                    normalized_elapsed = int(elapsed_value)
                started_at_value = raw_block.get("started_at")
                if isinstance(started_at_value, str):
                    normalized_started_at = started_at_value
                continue
            if kind == "content":
                normalized_blocks.append(
                    {
                        "id": str(raw_block.get("id") or f"{message_id}-content-{len(normalized_blocks)}"),
                        "kind": "content",
                        "content": str(raw_block.get("content") or ""),
                        **({"finalAnswerId": raw_block["finalAnswerId"]} if raw_block.get("finalAnswerId") else {}),
                        "status": str(raw_block["status"])
                        if str(raw_block.get("status") or "") in {"aborted", "incomplete"}
                        else ("streaming" if streaming and str(raw_block.get("status") or "") == "streaming" else "done"),
                    }
                )
                continue
            if kind == "reasoning":
                block = {
                    "id": str(raw_block.get("id") or f"{message_id}-reasoning-{len(normalized_blocks)}"),
                    "kind": "reasoning",
                    "content": str(raw_block.get("content") or ""),
                }
                if isinstance(raw_block.get("started_at"), str):
                    block["started_at"] = raw_block["started_at"]
                if isinstance(raw_block.get("ended_at"), str):
                    block["ended_at"] = raw_block["ended_at"]
                if isinstance(raw_block.get("status"), str):
                    block["status"] = raw_block["status"]
                normalized_blocks.append(block)
                continue
            if kind == "runtime_notice":
                normalized_blocks.append(
                    {
                        "id": str(raw_block.get("id") or f"{message_id}-runtime-{len(normalized_blocks)}"),
                        "kind": "runtime_notice",
                        "eventType": str(raw_block.get("eventType") or "runtime_recreated"),
                        "title": str(raw_block.get("title") or "沙箱已重建"),
                        "detail": str(raw_block.get("detail") or ""),
                    }
                )
                continue
            if kind == "tool":
                normalized_blocks.append(
                    {
                        "id": str(raw_block.get("id") or f"{message_id}-tool-{len(normalized_blocks)}"),
                        "kind": "tool",
                        "title": str(raw_block.get("title") or "tool"),
                        "toolName": str(raw_block.get("toolName") or raw_block.get("title") or "tool"),
                        "meta": str(raw_block.get("meta") or "tool"),
                        "argumentsText": str(raw_block.get("argumentsText") or ""),
                        "outputText": str(raw_block.get("outputText") or ""),
                        **({"liveOutputText": raw_block["liveOutputText"]} if raw_block.get("liveOutputText") else {}),
                        "status": self._normalize_tool_status(raw_block.get("status")),
                    }
                )

        return {
            "id": message_id,
            "role": "assistant",
            "blocks": normalized_blocks,
            "elapsedMs": normalized_elapsed,
            "streaming": streaming,
            "responseStartedAt": response_started_at or normalized_started_at,
            "timestamp": timestamp,
            **({"runId": run_id} if run_id else {}),
        }

    def append_item(self, transcript: list[dict[str, Any]], item: dict[str, Any]) -> list[dict[str, Any]]:
        item_id = str(item.get("id") or "")
        if item_id:
            for index, current in enumerate(transcript):
                if str(current.get("id") or "") == item_id:
                    next_transcript = list(transcript)
                    next_transcript[index] = item
                    return next_transcript
        return [*transcript, item]

    def _assistant_from_message(self, message: dict[str, Any], *, index: int) -> dict[str, Any] | None:
        blocks = message.get("blocks")
        normalized_blocks: list[dict[str, Any]] = []
        if blocks:
            return self.assistant_item_from_blocks(
                message_id=str(message.get("message_id") or f"assistant-{index}"), blocks=blocks, elapsed_ms=None,
                timestamp=self._message_timestamp(message), run_id=None if message.get("sealed_segment") else message.get("run_id"),
            )

        if content := str(message.get("content") or ""):
            block = {"id": f"content-{index}", "kind": "content", "content": content, "status": "done"}
            if (message.get("message_id") and not message.get("tool_calls") and not message.get("projection_only")
                    and message.get("status") not in {"aborted", "incomplete"}):
                block["finalAnswerId"] = message["message_id"]
            normalized_blocks.append(block)

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for offset, tool_call in enumerate(tool_calls):
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                tool_id = str(tool_call.get("id") or f"call-{index}-{offset}")
                display = tool_display_service.resolve(
                    str(function.get("name") or "tool"),
                    self._parse_arguments(function.get("arguments")),
                )
                normalized_blocks.append(
                    {
                        "id": tool_id,
                        "kind": "tool",
                        "title": display.get("title", str(function.get("name") or "tool")),
                        "toolName": str(function.get("name") or "tool"),
                        "meta": display.get("meta", "tool"),
                        "argumentsText": self._pretty_arguments(function.get("arguments")),
                        "outputText": "",
                        "status": "running",
                    }
                )

        if not normalized_blocks:
            return None

        return self.assistant_item_from_blocks(
            message_id=str(message.get("message_id") or f"assistant-{index}"), blocks=normalized_blocks,
            elapsed_ms=None, timestamp=self._message_timestamp(message), run_id=message.get("run_id"),
        )

    def _message_timestamp(self, message: dict[str, Any]) -> str | None:
        timestamp = message.get("timestamp")
        return timestamp if isinstance(timestamp, str) else None

    def _is_visible(self, message: dict[str, Any]) -> bool:
        if message.get("kind") == "skill_context":
            return False
        if bool(message.get("ephemeral")):
            return False
        return message.get("visible_in_transcript") is not False

    def _normalize_tool_status(self, status: Any) -> str:
        value = str(status or "")
        if value in {"running", "done", "aborted"}:
            return value
        return "done"

    def _pretty_arguments(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, indent=2)
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ""
            try:
                parsed = json.loads(stripped)
            except Exception:
                return stripped
            return json.dumps(parsed, ensure_ascii=False, indent=2)
        return str(value)

    def _parse_arguments(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            try:
                parsed = json.loads(stripped)
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    def _format_tool_output(self, content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, (dict, list)):
            return json.dumps(content, ensure_ascii=False, indent=2)
        if not isinstance(content, str):
            return str(content)
        stripped = content.strip()
        if not stripped:
            return ""
        try:
            parsed = json.loads(stripped)
        except Exception:
            return content
        return json.dumps(parsed, ensure_ascii=False, indent=2)

    def _infer_tool_status(self, content: Any) -> str:
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except Exception:
                return "done"
        elif isinstance(content, dict):
            parsed = content
        else:
            return "done"
        if isinstance(parsed, dict) and parsed.get("aborted") is True:
            return "aborted"
        return "done"


transcript_service = TranscriptService()
