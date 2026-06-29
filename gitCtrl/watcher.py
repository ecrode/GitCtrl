"""Filesystem watching via watchdog with per-repo debouncing.

watchdog callbacks run on the observer's own thread; we never touch the asyncio
loop or git from there. Instead each event posts "repo X dirtied" onto the loop
via ``call_soon_threadsafe``; a per-repo timer on the loop coalesces a burst and
fires the refresh callback once the directory goes quiet.
"""
from __future__ import annotations

import asyncio
import os
from typing import Callable

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import config

# Paths under .git/ we DO care about (commit / checkout / branch changes).
_GIT_ALLOW = ("HEAD", "ORIG_HEAD", "index", "packed-refs")


def _is_relevant(path: str) -> bool:
    """Filter out .git/ churn except the few refs that reflect repo state."""
    norm = path.replace(os.sep, "/")
    if "/.git/" not in norm and not norm.endswith("/.git"):
        return True
    after = norm.split("/.git/", 1)[-1]
    if after.startswith("refs/"):
        return True
    head = after.split("/", 1)[0]
    return head in _GIT_ALLOW


class _Handler(FileSystemEventHandler):
    def __init__(self, repo_id: int, on_event: Callable[[int], None]) -> None:
        self.repo_id = repo_id
        self._on_event = on_event

    def on_any_event(self, event) -> None:
        if getattr(event, "is_directory", False) and event.event_type == "modified":
            return
        path = getattr(event, "dest_path", "") or getattr(event, "src_path", "")
        if path and _is_relevant(path):
            self._on_event(self.repo_id)


class Watcher:
    def __init__(self, refresh_cb: Callable[[int], None],
                 loop: asyncio.AbstractEventLoop) -> None:
        self._refresh_cb = refresh_cb
        self._loop = loop
        self._observer = Observer()
        self._watches: dict[int, object] = {}
        self._timers: dict[int, asyncio.TimerHandle] = {}

    def start(self) -> None:
        self._observer.start()

    def stop(self) -> None:
        try:
            self._observer.stop()
            self._observer.join(timeout=2)
        except Exception:
            pass

    def watch(self, repo_id: int, path: str) -> None:
        if repo_id in self._watches:
            return
        try:
            handle = self._observer.schedule(
                _Handler(repo_id, self._on_event_threadsafe), path, recursive=True
            )
            self._watches[repo_id] = handle
        except Exception:
            # Path may be missing/unreadable; status refresh will flag it.
            pass

    def unwatch(self, repo_id: int) -> None:
        handle = self._watches.pop(repo_id, None)
        if handle is not None:
            try:
                self._observer.unschedule(handle)
            except Exception:
                pass

    # --- thread bridge ----------------------------------------------------

    def _on_event_threadsafe(self, repo_id: int) -> None:
        # Called on the watchdog thread.
        self._loop.call_soon_threadsafe(self._schedule_debounced, repo_id)

    def _schedule_debounced(self, repo_id: int) -> None:
        # On the loop thread: reset the per-repo trailing-edge timer.
        existing = self._timers.get(repo_id)
        if existing is not None:
            existing.cancel()
        self._timers[repo_id] = self._loop.call_later(
            config.DEBOUNCE_SECONDS, self._fire, repo_id
        )

    def _fire(self, repo_id: int) -> None:
        self._timers.pop(repo_id, None)
        self._refresh_cb(repo_id)
