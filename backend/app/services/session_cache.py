"""只限制空闲强引用。持有外部引用的请求和运行仍共享同一会话实例。"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import MutableMapping
from threading import RLock
from time import monotonic
from weakref import WeakValueDictionary

from app.core.config import settings
from app.services.runtime_metrics import metrics


class SessionCache(MutableMapping):
    def __init__(self):
        self._live = WeakValueDictionary()
        self._recent = OrderedDict()
        self._bytes = 0
        self._lock = RLock()

    def _forget(self, key):
        old = self._recent.pop(key, None)
        if old:
            self._bytes -= old[2]
        return old

    def _remember(self, key, value, size):
        self._recent[key] = (monotonic(), value, size)
        self._bytes += size
        self.trim()

    def trim(self):
        with self._lock:
            cutoff = monotonic() - settings.session_cache_ttl_seconds
            while self._recent:
                key = next(iter(self._recent))
                if (self._recent[key][0] > cutoff and len(self._recent) <= settings.session_cache_entries
                        and self._bytes <= settings.session_cache_bytes):
                    break
                self._forget(key)
                metrics.count("cache_evictions")

    def resize(self, key, value, size):
        with self._lock:
            if self._live.get(key) is value:
                self._forget(key)
                self._remember(key, value, size)

    def __getitem__(self, key):
        with self._lock:
            self.trim()
            value = self._live[key]
            old = self._forget(key)
            if old:
                self._remember(key, value, old[2])
            return value

    def __setitem__(self, key, value):
        with self._lock:
            self._forget(key)
            self._live[key] = value
            self._remember(key, value, 0)

    def __delitem__(self, key):
        with self._lock:
            del self._live[key]
            self._forget(key)

    def __iter__(self):
        with self._lock:
            return iter(list(self._live))

    def __len__(self):
        with self._lock:
            return len(self._live)

    def clear(self):
        with self._lock:
            self._recent.clear()
            self._live.clear()
            self._bytes = 0

    def snapshot(self):
        with self._lock:
            return {"live": len(self._live), "retained": len(self._recent), "serialized_bytes": self._bytes}
