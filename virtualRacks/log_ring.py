"""Bounded 5k event ring + WebSocket fan-out."""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

MAX_ENTRIES = 5000


class LogRing:
    def __init__(self, capacity: int = MAX_ENTRIES) -> None:
        self.entries: deque[dict] = deque(maxlen=capacity)
        self._subscribers: set[asyncio.Queue] = set()
        self._next_id = 1

    def snapshot(self) -> list[dict]:
        return list(self.entries)

    def append(self, *, port: str, direction: str, guid: str | None,
               summary: str, raw: str = "", level: str = "info") -> dict:
        entry = {
            "id": self._next_id,
            "ts": time.time(),
            "port": port,
            "dir": direction,        # "RX" | "TX" | "ERR" | "SYS"
            "guid": guid or "",
            "summary": summary,
            "raw": raw,
            "level": level,          # "info" | "warn" | "error"
        }
        self._next_id += 1
        self.entries.append(entry)
        for q in list(self._subscribers):
            try:
                q.put_nowait(entry)
            except asyncio.QueueFull:
                pass
        return entry

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2048)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)


_singleton: LogRing | None = None


def get_log_ring() -> LogRing:
    global _singleton
    if _singleton is None:
        _singleton = LogRing()
    return _singleton
