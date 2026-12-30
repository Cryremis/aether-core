"""跨进程 SSE。每个 API 批读活跃游标，同一 Run 的所有连接共享一次尾读。"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from app.cluster.database import transaction
from app.services.event_queue import EventQueue, disconnect
from app.services.runtime_metrics import metrics
from app.services.store import store_service

logger = logging.getLogger(__name__)


@dataclass
class Tail:
    cursor: int
    queues: set = field(default_factory=set)


def read_tail(cursors):
    # 每个批次只取少量增量，避免一次重连把整个历史读入内存。
    with transaction(single_statement=True) as tx:
        return tx.execute("""
            SELECT a.run_id,a.session_id,a.event_cursor,a.status,e.seq,e.type,e.payload_json,e.created_at
            FROM unnest(?::text[],?::bigint[]) AS p(id,seen)
            JOIN agent_runs a ON a.run_id=p.id
            LEFT JOIN LATERAL (
                SELECT seq,type,payload_json,created_at FROM run_events
                WHERE run_id=p.id AND seq>p.seen ORDER BY seq LIMIT 64
            ) e ON true
            WHERE a.event_cursor>p.seen OR a.status NOT IN ('queued','running')
            ORDER BY a.run_id,e.seq
        """, (list(cursors), list(cursors.values()))).fetchall()


class EventStreams:
    def __init__(self):
        self._tails = {}
        self._task = None
        self._decode = None

    async def subscribe(self, run_id, after_seq, decode):
        run = await asyncio.to_thread(store_service.get_agent_run, run_id)
        if not run:
            raise RuntimeError("目标运行不存在")
        queue = EventQueue(maxsize=256)
        if run["status"] not in {"queued", "running"}:
            return queue, False
        # 路由在注册后从调用方游标重放，重叠帧由 seq 去重。
        tail = self._tails.setdefault(run_id, Tail(int(run["event_cursor"])))
        tail.queues.add(queue)
        self._decode = decode
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._poll(), name="cluster-streams")
        return queue, True

    @property
    def subscribers(self):
        return sum(len(tail.queues) for tail in self._tails.values())

    def unsubscribe(self, run_id, queue):
        tail = self._tails.get(run_id)
        if tail:
            tail.queues.discard(queue)
            if not tail.queues:
                self._tails.pop(run_id, None)

    def _send(self, run_id, tail, event):
        for queue in tuple(tail.queues):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self.unsubscribe(run_id, queue)
                disconnect(queue)
                metrics.count("slow_subscriber_disconnects")

    async def _poll(self):
        import json

        try:
            while self._tails:
                tails = list(self._tails.items())
                for start in range(0, len(tails), 128):
                    group = dict(tails[start:start+128])
                    rows = await asyncio.to_thread(read_tail, {k: v.cursor for k, v in group.items()})
                    for row in rows:
                        rid = row["run_id"]
                        tail = group[rid]
                        if self._tails.get(rid) is not tail:
                            continue
                        if row["seq"] is not None:
                            if row["seq"] != tail.cursor + 1:
                                self._send(rid, tail, None)
                                self._tails.pop(rid, None)
                                continue
                            event = self._decode(rid, row["session_id"],
                                                 {**dict(row), "payload": json.loads(row["payload_json"])})
                            tail.cursor = event.seq
                            self._send(rid, tail, event)
                        if row["status"] not in {"queued", "running"} and tail.cursor >= row["event_cursor"]:
                            self._send(rid, tail, None)
                            self._tails.pop(rid, None)
                await asyncio.sleep(.05)
        except Exception:
            logger.exception("Cluster stream read failed, reconnect from last confirmed cursor")
        finally:
            for rid, tail in list(self._tails.items()):
                self._send(rid, tail, None)
            self._tails.clear()

    async def close(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


streams = EventStreams()
