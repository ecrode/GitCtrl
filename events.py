"""Live status fan-out to WebSocket clients.

Adapted from virtualRacks/log_ring.py: each subscriber gets an asyncio.Queue;
publish() does a non-blocking put to every subscriber. The latest payload per
repo is retained so a newly connected client gets an immediate snapshot.
"""
from __future__ import annotations

import asyncio


class StatusRing:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._latest: dict[int, dict] = {}

    def snapshot(self) -> list[dict]:
        return list(self._latest.values())

    def publish(self, payload: dict) -> None:
        repo_id = payload.get("id")
        if repo_id is not None:
            self._latest[repo_id] = payload
        msg = {"type": "repo", "repo": payload}
        for q in list(self._subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def drop(self, repo_id: int) -> None:
        self._latest.pop(repo_id, None)
        msg = {"type": "removed", "id": repo_id}
        for q in list(self._subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
