"""Read-through cache of public, reachable text. No permissions are cached."""
from collections import OrderedDict
import json
import sys
import threading
from time import monotonic

from app.core.config import settings
from app.services.context.history_store import history_store
from app.services.personal_memory import Unavailable
from app.services.store import store_service


def version(sid):
    with store_service._connect(independent=True) as db:
        row = db.execute("""SELECT s.revision, s.digest, coalesce(t.version,0) FROM context_snapshots s
            LEFT JOIN history_receipt_versions t USING(session_id) WHERE s.session_id=?""", (sid,)).fetchone()
    if row is None:
        return None
    return (*row, frozenset(store_service.list_destroyed_subagent_ids_for_session(sid)))


def public_receipts(sid, pairs):
    if not pairs:
        return {}
    result = {}
    with store_service._connect(independent=True) as db:
        for row in db.execute("""SELECT run_id, call_id, payload FROM json_each(?) j
            JOIN context_tool_executions t ON t.session_id=?
            AND t.run_id=json_extract(j.value,'$[0]') AND t.call_id=json_extract(j.value,'$[1]')
            WHERE t.status='completed' AND t.payload IS NOT NULL""", (json.dumps(list(pairs)), sid)):
            payload = history_store._decode(row["payload"]).get("data") or {}
            if not isinstance(payload, dict):
                continue
            if payload.get("output_format") == "json" and "data" in payload:
                text = json.dumps(payload["data"], ensure_ascii=False)
            elif isinstance(payload.get("public_output"), str):
                text = payload["public_output"]
            else:
                continue
            result[row["run_id"], row["call_id"]] = text
    return result


class Projections:
    """Bounded process-local cache. DB and policy versions participate in every lookup."""
    capacity = 32 * 1024 * 1024

    def __init__(self):
        self.lock = threading.Lock()
        self.items = OrderedDict()
        self.used = 0

    def get(self, sid, subject, stamp, loader):
        key = (store_service._db_path, subject, sid)
        if settings.capability_secret_encryption_key:
            return tuple(loader())
        with self.lock:
            now = monotonic()
            while self.items and next(iter(self.items.values()))[0] <= now:
                self.used -= self.items.popitem(last=False)[1][2]
            cached = self.items.get(key)
            if cached and cached[1] == stamp:
                return cached[3]
        docs = tuple(loader())
        if version(sid) != stamp:
            raise Unavailable("SOURCE_CHANGED")
        size = 512 + sum(768 + sum(sys.getsizeof(v) for v in vars(d).values()) for d in docs)
        if size <= self.capacity:
            with self.lock:
                old = self.items.pop(key, None)
                if old:
                    self.used -= old[2]
                while self.used + size > self.capacity:
                    self.used -= self.items.popitem(last=False)[1][2]
                self.items[key] = (monotonic() + 60, stamp, size, docs)
                self.used += size
        return docs


projections = Projections()
