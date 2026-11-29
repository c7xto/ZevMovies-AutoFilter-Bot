"""Process-local short-lived state (sessions, prompts, cooldowns, dedupe).

Only ephemeral coordination lives here. MongoDB remains authoritative for
movie rows, configuration, checkpoints, and durable jobs.
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any

from bson import json_util


def stable_cache_key(*parts: Any) -> str:
    payload = "\x1f".join(str(part) for part in parts).encode("utf-8", "surrogatepass")
    return hashlib.sha256(payload).hexdigest()


class LocalState:
    """TTL key/value store held in this process's memory."""

    def __init__(self):
        self._memory: dict[str, tuple[float, Any]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def key(namespace: str, key: Any) -> str:
        return f"{str(namespace).strip(':')}:{key}"

    def _live(self, full_key: str):
        entry = self._memory.get(full_key)
        if entry and entry[0] <= time.time():
            self._memory.pop(full_key, None)
            return None
        return entry

    def sweep(self, max_entries: int = 50000) -> int:
        """Drop expired entries; if still over ``max_entries``, drop the soonest-expiring."""
        now = time.time()
        with self._lock:
            before = len(self._memory)
            for key in [k for k, (expires, _) in self._memory.items() if expires <= now]:
                del self._memory[key]
            excess = len(self._memory) - max_entries
            if excess > 0:
                for key in sorted(self._memory, key=lambda k: self._memory[k][0])[:excess]:
                    del self._memory[key]
            return before - len(self._memory)

    async def set_json(self, namespace: str, key: Any, value: Any, ttl: int):
        payload = json_util.dumps(value, separators=(",", ":"))
        with self._lock:
            self._memory[self.key(namespace, key)] = (time.time() + max(1, int(ttl)), payload)

    async def get_json(self, namespace: str, key: Any, default=None):
        with self._lock:
            entry = self._live(self.key(namespace, key))
        return default if entry is None else json_util.loads(entry[1])

    async def delete(self, namespace: str, key: Any) -> bool:
        with self._lock:
            return self._memory.pop(self.key(namespace, key), None) is not None

    async def claim_once(self, namespace: str, key: Any, ttl: int) -> bool:
        full_key = self.key(namespace, key)
        with self._lock:
            if self._live(full_key):
                return False
            self._memory[full_key] = (time.time() + max(1, int(ttl)), "1")
            return True

    async def cooldown(self, namespace: str, key: Any, ttl: int) -> int:
        full_key = self.key(namespace, key)
        with self._lock:
            entry = self._live(full_key)
            if entry is None:
                self._memory[full_key] = (time.time() + max(1, int(ttl)), "1")
                return 0
            return max(1, int(entry[0] - time.time()))


local_state = LocalState()
