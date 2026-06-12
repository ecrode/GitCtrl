"""Telemetry — log ring + stats + memory series, with WebSocket fan-out.

``LogRing`` is copied from ../virtualRacks/log_ring.py (bounded event ring +
asyncio.Queue fan-out). ``TelemetryHub`` adds the stress-test-specific signals:
a live ``Stats`` counter block and a rolling deque of ``free?`` memory samples,
both fanned out to ``/ws/telemetry`` subscribers.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field, asdict

MAX_ENTRIES = 5000
# ~30 minutes of 1 Hz ram.debug samples.
MAX_MEM_POINTS = 1800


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


@dataclass
class Stats:
    requests_sent: int = 0
    responses_ok: int = 0          # replies the hub relayed back to uplink
    routing_ok: int = 0            # addressed frame landed on the expected port
    routing_mismatch: int = 0      # landed on the wrong sim port
    routing_unrouted: int = 0      # never observed on either port before deadline
    bad_crc: int = 0               # summed across all decoders
    # 0x15 pass-through integrity: test code emits 0x15 on aux/downlink, the hub
    # under test forwards it to uplink, where the master matches it by index.
    passthru_sent: int = 0
    passthru_ok: int = 0           # arrived on uplink with matching payload
    passthru_corrupt: int = 0      # arrived but payload/index did not match
    passthru_lost: int = 0         # never arrived (CRC-dropped or not forwarded)
    # Detailed RAM from the firmware `ram.debug` 1 Hz telemetry (0 until seen).
    ram_int_free: int = 0          # internal heap total free
    ram_int_max: int = 0           # internal heap largest free block (fragmentation)
    ram_ext_free: int = 0          # PSRAM total free
    ram_ext_max: int = 0           # PSRAM largest free block
    # Crash counters reported by the hub's `crash` status (cumulative), plus the
    # full last-crash object for clipboard copy.
    oom_count: int = 0
    panic_count: int = 0
    crash_last: dict = field(default_factory=dict)
    free_last: int = 0
    free_min: int = 0
    started_at: float = 0.0
    running: bool = False

    # Per-kind request tallies (ver/record-save/record-load/...).
    by_kind: dict = field(default_factory=dict)
    # Per-port baud-utilization estimate: {role: {"tx": pct, "rx": pct}}.
    port_util: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        d = asdict(self)
        elapsed = max(1e-6, time.time() - self.started_at) if self.started_at else 0.0
        d["elapsed_s"] = round(elapsed, 1)
        d["req_per_sec"] = round(self.requests_sent / elapsed, 1) if elapsed else 0.0
        resolved = self.routing_ok + self.routing_mismatch + self.routing_unrouted
        d["routing_pass_rate"] = round(100.0 * self.routing_ok / resolved, 1) if resolved else 100.0
        return d


class TelemetryHub:
    def __init__(self) -> None:
        self.stats = Stats()
        self.mem: deque[dict] = deque(maxlen=MAX_MEM_POINTS)
        self._subscribers: set[asyncio.Queue] = set()

    # ----- mutation -------------------------------------------------------

    def reset(self) -> None:
        self.stats = Stats(started_at=time.time(), running=True)
        self.mem.clear()
        self._broadcast({"type": "stats", "stats": self.stats.as_dict()})

    def stop(self) -> None:
        self.stats.running = False
        self._broadcast({"type": "stats", "stats": self.stats.as_dict()})

    def add_memory(self, free: int) -> None:
        ts = time.time()
        point = {"ts": ts, "free": free}
        self.mem.append(point)
        self.stats.free_last = free
        self.stats.free_min = free if self.stats.free_min == 0 else min(self.stats.free_min, free)
        self._broadcast({"type": "mem", **point})

    def push_stats(self) -> None:
        self._broadcast({"type": "stats", "stats": self.stats.as_dict()})

    # ----- fan-out --------------------------------------------------------

    def snapshot(self) -> dict:
        return {
            "type": "snapshot",
            "stats": self.stats.as_dict(),
            "mem": list(self.mem),
        }

    def _broadcast(self, msg: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2048)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
