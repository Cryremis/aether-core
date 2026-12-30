"""在线订阅按条数和序列化字节双重限流。历史从最后收到的 seq 重新读取。"""
import asyncio
from collections import deque

from app.core.config import settings
from app.schemas.agent import AgentEvent


class EventQueue(asyncio.Queue[AgentEvent | None]):
    def __init__(self, maxsize: int):
        super().__init__(maxsize=maxsize)
        self._sizes = deque()
        self._bytes = 0

    def put_nowait(self, item):
        size = len(item.model_dump_json().encode("utf-8")) if item is not None else 0
        if self._bytes + size > settings.agent_subscriber_queue_bytes:
            raise asyncio.QueueFull
        super().put_nowait(item)
        self._sizes.append(size)
        self._bytes += size

    def get_nowait(self):
        item = super().get_nowait()
        self._bytes -= self._sizes.popleft()
        return item


def disconnect(queue):
    # 不能只丢弃最早的一条，后面的 seq 会让客户端跳过丢失的帧。
    while not queue.empty():
        queue.get_nowait()
    queue.put_nowait(None)
