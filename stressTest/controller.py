"""StressSession — manages the three InoHub-facing serial ports and the run.

The real InoHub is the device under test; this session connects to its three
UARTs. Ports are opened/closed **independently and by role** (so the operator can
bring up one cable at a time and identify it with a `free?`/inventory probe), and
the stress run (master driving traffic + routing verification + memory polling) is
a separate start/stop on top of the open ports.

GUID sets and the ``expected_port`` map are generated once at session creation
(they depend only on device counts + seed, not on open order), so routing scoring
is consistent however the ports are brought up.

Routing scoring: ``observe_routing`` (called by a SimPort when an addressed frame
arrives) is matched against the oldest pending expectation for that GUID →
ok / mismatch; expectations that time out unobserved → unrouted.
"""
from __future__ import annotations

import asyncio
import random
import string
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

import protocol as P
from telemetry import LogRing, TelemetryHub
from sim_port import SimPort
from uplink import UplinkMaster

REQUEST_KINDS = [
    "inventory",
    "passthrough",
    "ver", "record-save", "record-load", "record-delete",
    "read-status", "write-status",
]
RECORD_NAMES = [f"rec{i}" for i in range(8)]
ROLES = ("uplink", "aux", "downlink")
_PAYLOAD_ALPHABET = (string.ascii_letters + string.digits).encode("ascii")
BITS_PER_BYTE = 10  # 8N1 framing: 1 start + 8 data + 1 stop bit per byte
_UTIL_ALPHA = 0.4   # EMA smoothing for the running-average utilization


def util_pct(bytes_per_sec: float, baud: int, bits_per_byte: int = BITS_PER_BYTE) -> float:
    """Estimate % of a serial line's capacity used: bytes/s * bits/byte / baud."""
    if baud <= 0:
        return 0.0
    return round(bytes_per_sec * bits_per_byte / baud * 100.0, 1)


@dataclass
class StressConfig:
    baud: int = 230400
    aux_devices: int = 4
    downlink_devices: int = 4
    stations: int = 80
    rate_hz: float = 100.0
    reinventory_s: float = 5.0
    route_timeout_s: float = 2.0
    seed: int = 1
    # Which request kinds the stress loop fires. None/empty = all of REQUEST_KINDS.
    kinds: Optional[list] = None
    # A real reboot emits the startup handshake on all three ports at once; stop
    # the run only when this many startups land within the window (ignores a lone
    # stray startup, e.g. a DTR glitch on one cable).
    reboot_startup_count: int = 3
    reboot_window_s: float = 0.100


def resolve_kinds(kinds: Optional[list]) -> list:
    """Validate a requested command subset; empty/None means all kinds."""
    if not kinds:
        return list(REQUEST_KINDS)
    bad = [k for k in kinds if k not in REQUEST_KINDS]
    if bad:
        raise ValueError(f"unknown command(s) {bad}; valid: {REQUEST_KINDS}")
    # Preserve REQUEST_KINDS order, de-duplicated.
    return [k for k in REQUEST_KINDS if k in set(kinds)]


@dataclass
class _Pending:
    expected_role: str
    deadline: float


@dataclass
class _PassPending:
    role: str
    payload: bytes
    deadline: float


class StressSession:
    def __init__(self, cfg: StressConfig, log: LogRing, hub: TelemetryHub) -> None:
        self.cfg = cfg
        self.log = log
        self.hub = hub
        self.rng = random.Random(cfg.seed)

        # Generate GUIDs + expected-port map up front (independent of open order).
        self.aux_guids = [self._gen_guid() for _ in range(cfg.aux_devices)]
        self.dn_guids = [self._gen_guid() for _ in range(cfg.downlink_devices)]
        self.expected_port: dict[bytes, str] = {}
        for g in self.aux_guids:
            self.expected_port[g] = "aux"
        for g in self.dn_guids:
            self.expected_port[g] = "downlink"
        self.all_guids: list[bytes] = self.aux_guids + self.dn_guids
        self.active_kinds: list = resolve_kinds(cfg.kinds)

        # Role objects are created lazily on open (the device path is chosen then).
        self.objs: dict[str, object] = {r: None for r in ROLES}
        self.device_path: dict[str, Optional[str]] = {r: None for r in ROLES}
        self._open: dict[str, bool] = {r: False for r in ROLES}

        self._pending: dict[bytes, deque[_Pending]] = {}
        self._passthru: dict[int, _PassPending] = {}
        self._passthru_index = 0
        self._stress_tasks: list[asyncio.Task] = []
        self._stress_running = False
        # Startup-handshake debounce (real reboot = burst across all ports).
        self._startup_times: list[float] = []
        self._stopping = False
        # Port-utilization running-average state.
        self._util_last_t = 0.0
        self._util_last: dict[str, tuple] = {}
        self._util_ema: dict[str, dict] = {}

    def _gen_guid(self) -> bytes:
        return bytes(self.rng.randrange(256) for _ in range(16))

    # ----- convenience accessors -----------------------------------------

    @property
    def master(self) -> Optional[UplinkMaster]:
        return self.objs["uplink"]  # type: ignore[return-value]

    @property
    def aux(self) -> Optional[SimPort]:
        return self.objs["aux"]  # type: ignore[return-value]

    @property
    def downlink(self) -> Optional[SimPort]:
        return self.objs["downlink"]  # type: ignore[return-value]

    def any_open(self) -> bool:
        return any(self._open.values())

    # ----- per-role port lifecycle ---------------------------------------

    async def open_role(self, role: str, device: str) -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if self._open[role]:
            return
        if role == "uplink":
            obj: object = UplinkMaster(device, self.cfg.baud, self.log, self.hub)
            obj.on_passthrough = self.observe_passthrough
            obj.on_ram = self.observe_ram
            obj.on_crash = self.observe_crash
        elif role == "aux":
            obj = SimPort("aux", device, self.cfg.baud, self.aux_guids, self.log,
                          self.observe_routing, stations=self.cfg.stations)
        else:
            obj = SimPort("downlink", device, self.cfg.baud, self.dn_guids, self.log,
                          self.observe_routing, stations=self.cfg.stations)
        obj.on_startup = self.note_startup  # type: ignore[attr-defined]
        await obj.open()  # type: ignore[attr-defined]
        self.objs[role] = obj
        self.device_path[role] = device
        self._open[role] = True

    async def close_role(self, role: str) -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if role == "uplink" and self._stress_running:
            await self.stop_stress()
        if not self._open[role]:
            return
        obj = self.objs[role]
        if obj is not None:
            await obj.close()  # type: ignore[attr-defined]
        self.objs[role] = None
        self._open[role] = False

    async def close_all(self) -> None:
        await self.stop_stress()
        for role in ROLES:
            await self.close_role(role)

    async def probe(self, action: str) -> None:
        if not self._open["uplink"] or self.master is None:
            raise ValueError("uplink not open")
        if action == "free":
            await self.master.send_free_query()
        elif action == "inv":
            await self.master.send_inventory(0)
        else:
            raise ValueError(f"unknown probe {action!r}")

    def set_rate(self, rate_hz: float) -> None:
        """Live-update the messages/second rate (takes effect next loop iter)."""
        if rate_hz <= 0:
            raise ValueError("rate must be > 0")
        self.cfg.rate_hz = float(rate_hz)

    def set_kinds(self, kinds: Optional[list]) -> None:
        """Live-update which command kinds the stress loop fires."""
        self.active_kinds = resolve_kinds(kinds)
        self.cfg.kinds = list(self.active_kinds)
        self.log.append(port="ctrl", direction="SYS", guid=None,
                        summary=f"commands set to: {', '.join(self.active_kinds)}")

    # ----- stress run -----------------------------------------------------

    async def start_stress(self, rate_hz: Optional[float] = None,
                           kinds: Optional[list] = None) -> None:
        if not self._open["uplink"]:
            raise ValueError("open the uplink port before starting the stress test")
        if self._stress_running:
            return
        if rate_hz:
            self.cfg.rate_hz = rate_hz
        if kinds is not None:
            self.active_kinds = resolve_kinds(kinds)
            self.cfg.kinds = list(self.active_kinds)
        if not (self._open["aux"] and self._open["downlink"]):
            self.log.append(port="ctrl", direction="SYS", guid=None, level="warn",
                            summary="stress started without aux+downlink open — "
                                    "routing requests will count as unrouted")
        self._pending.clear()
        self._passthru.clear()
        self._startup_times.clear()
        self._stopping = False
        # Seed utilization baseline from current byte counters.
        self._util_last_t = time.time()
        self._util_last = {}
        self._util_ema = {}
        for role in ROLES:
            obj = self.objs[role]
            if obj is not None:
                self._util_last[role] = (obj.tx_bytes, obj.rx_bytes)
                self._util_ema[role] = {"tx": 0.0, "rx": 0.0}
        self.hub.reset()
        self._stress_running = True
        # Enable the firmware's 1 Hz ram.debug telemetry (RAM info source).
        if self.master:
            await self.master.send_ram_debug(True)
        self.log.append(port="ctrl", direction="SYS", guid=None,
                        summary=f"STRESS TEST started @ {self.cfg.rate_hz} req/s")
        self._stress_tasks = [
            asyncio.create_task(self._inventory_task(), name="ctrl:inv"),
            asyncio.create_task(self._stress_task(), name="ctrl:stress"),
            asyncio.create_task(self._stats_task(), name="ctrl:stats"),
            asyncio.create_task(self._sweeper_task(), name="ctrl:sweep"),
        ]

    async def stop_stress(self) -> None:
        if not self._stress_running:
            return
        self._stress_running = False
        # Turn off the firmware ram.debug telemetry (best-effort).
        if self.master:
            try:
                await self.master.send_ram_debug(False)
            except Exception:
                pass
        for t in self._stress_tasks:
            t.cancel()
        for t in self._stress_tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._stress_tasks = []
        self._pending.clear()
        self._passthru.clear()
        self._stopping = False
        self.hub.stop()
        self.log.append(port="ctrl", direction="SYS", guid=None, summary="STRESS TEST stopped")

    # ----- status ---------------------------------------------------------

    def status(self) -> dict:
        return {
            "ports": dict(self._open),
            "stress": self._stress_running,
            "baud": self.cfg.baud,
            "device_counts": {"aux": self.cfg.aux_devices, "downlink": self.cfg.downlink_devices},
            "rate_hz": self.cfg.rate_hz,
            "kinds": list(self.active_kinds),
            "available_kinds": list(REQUEST_KINDS),
        }

    # ----- routing scoring ------------------------------------------------

    def observe_routing(self, guid: bytes, role: str) -> None:
        q = self._pending.get(guid)
        if not q:
            return  # duplicate/broadcast delivery with no outstanding request
        pend = q.popleft()
        if role == pend.expected_role:
            self.hub.stats.routing_ok += 1
        else:
            self.hub.stats.routing_mismatch += 1
            self.log.append(port="ctrl", direction="ERR", guid=guid.hex(),
                            summary=f"MISROUTE: expected {pend.expected_role}, got {role}",
                            level="error")

    def _register(self, guid: bytes) -> None:
        q = self._pending.setdefault(guid, deque())
        q.append(_Pending(self.expected_port[guid], time.time() + self.cfg.route_timeout_s))

    def note_startup(self, role: str, now: Optional[float] = None) -> None:
        """Record a startup handshake. A real reboot emits the sequence on all
        three ports near-simultaneously, so only stop the run when >= N startups
        land within the window; lone/stray startups are logged as erroneous and
        the run continues. (`now` is injectable for tests.)"""
        now = now if now is not None else time.time()
        win = self.cfg.reboot_window_s
        self._startup_times = [t for t in self._startup_times if t >= now - win]
        self._startup_times.append(now)
        n = len(self._startup_times)
        ms = int(win * 1000)

        if self._stress_running and not self._stopping and n >= self.cfg.reboot_startup_count:
            self._stopping = True
            self.log.append(port="ctrl", direction="ERR", guid=None, level="error",
                            summary=f"hub rebooted ({n} startups within {ms}ms on incl. {role}) "
                                    f"— stopping stress test")
            asyncio.create_task(self.stop_stress())
        else:
            self.log.append(port="ctrl", direction="RX", guid=None, level="warn",
                            summary=f"erroneous startup on {role} ({n} within {ms}ms)")

    # ----- RAM telemetry + OOM recovery (from firmware ram.debug / status) ----

    def observe_ram(self, ram: dict) -> None:
        """Handle a firmware `ram.debug` line. Internal free heap drives the graph
        (the OOM-relevant metric); all four values land in stats."""
        s = self.hub.stats
        s.ram_int_free = int(ram.get("int_free", 0) or 0)
        s.ram_int_max = int(ram.get("int_max", 0) or 0)
        s.ram_ext_free = int(ram.get("ext_free", 0) or 0)
        s.ram_ext_max = int(ram.get("ext_max", 0) or 0)
        self.hub.add_memory(s.ram_int_free)

    def observe_crash(self, crash: dict) -> None:
        """Handle the hub's `crash` status (post-recovery / status?). Tracks both
        OOM and panic reboot counts and the full last-crash detail."""
        s = self.hub.stats
        oom = crash.get("oom_count")
        panic = crash.get("panic_count")
        if isinstance(oom, int):
            s.oom_count = oom
        if isinstance(panic, int):
            s.panic_count = panic
        s.crash_last = crash  # full object, surfaced for clipboard copy
        last = crash.get("last") or {}
        if last:
            detail = (f"type={last.get('type')} task={last.get('task')} "
                      f"reason={last.get('reason')} pc={last.get('pc')} "
                      f"bt={last.get('bt')}")
        else:
            detail = "no last-crash detail"
        self.log.append(port="ctrl", direction="ERR", guid=None, level="error",
                        summary=(f"CRASH reported (oom={s.oom_count} panic={s.panic_count}): "
                                 f"{detail}"))

    def observe_passthrough(self, index: int, payload: bytes) -> None:
        """Called by the uplink master when a 0x15 frame arrives. Compare it to
        what the aux/downlink tray sent under the same index."""
        pend = self._passthru.pop(index, None)
        if pend is None:
            self.hub.stats.passthru_corrupt += 1
            self.log.append(port="ctrl", direction="ERR", guid=None, level="warn",
                            summary=f"passthru: unexpected/late index {index} on uplink "
                                    f"(payload {payload.hex()})")
            return
        if payload == pend.payload:
            self.hub.stats.passthru_ok += 1
        else:
            self.hub.stats.passthru_corrupt += 1
            self.log.append(port="ctrl", direction="ERR", guid=None, level="error",
                            summary=(f"PASSTHRU CORRUPT from {pend.role} idx={index}: "
                                     f"sent {pend.payload.hex()} got {payload.hex()}"))

    # ----- stress tasks ---------------------------------------------------

    async def _inventory_task(self) -> None:
        for _ in range(3):
            if self.master:
                await self.master.send_inventory(0)
            await asyncio.sleep(0.3)
        while self._stress_running:
            await asyncio.sleep(self.cfg.reinventory_s)
            if self.master:
                await self.master.send_inventory(0)

    async def _stress_task(self) -> None:
        await asyncio.sleep(1.2)
        while self._stress_running:
            try:
                await self._one_request()
            except Exception as e:
                self.log.append(port="ctrl", direction="ERR", guid=None,
                                summary=f"request error: {e}", level="error")
            # Re-read rate each iteration so the messages/s control is live.
            rate = self.cfg.rate_hz
            await asyncio.sleep(1.0 / rate if rate > 0 else 0.02)

    async def _one_request(self) -> None:
        if self.master is None:
            return
        kind = self.rng.choice(self.active_kinds)
        self.hub.stats.requests_sent += 1
        self.hub.stats.by_kind[kind] = self.hub.stats.by_kind.get(kind, 0) + 1

        # Inventory is a broadcast (not GUID-addressed) — no routing expectation.
        if kind == "inventory":
            await self.master.send_inventory(0)
            return

        # 0x15 pass-through is emitted on aux/downlink, not from the master.
        if kind == "passthrough":
            await self._emit_passthrough()
            return

        guid = self.rng.choice(self.all_guids)
        self._register(guid)

        if kind == "ver":
            await self.master.send_ver(guid)
        elif kind == "record-save":
            data = {"v": self.rng.randrange(100000), "t": round(time.time(), 2)}
            await self.master.send_record(guid, "save", self.rng.choice(RECORD_NAMES), data)
        elif kind == "record-load":
            await self.master.send_record(guid, "load", self.rng.choice(RECORD_NAMES))
        elif kind == "record-delete":
            await self.master.send_record(guid, "delete", self.rng.choice(RECORD_NAMES))
        elif kind == "read-status":
            await self.master.send_read_status(guid, self.rng.randrange(self.cfg.stations))
        elif kind == "write-status":
            await self.master.send_write_status(guid, self.rng.randrange(self.cfg.stations),
                                                self.rng.randrange(256))

    async def _emit_passthrough(self) -> None:
        """Emit one 0x15 integrity packet from a random open aux/downlink port so
        the uplink master can verify it survives the trip through the hub."""
        ports = [p for p in (self.aux, self.downlink) if p is not None]
        if not ports:
            return  # no downstream port open to emit from
        port = self.rng.choice(ports)
        self._passthru_index = (self._passthru_index + 1) & 0xFFFF
        idx = self._passthru_index
        n = self.rng.randint(10, 20)
        payload = bytes(self.rng.choice(_PAYLOAD_ALPHABET) for _ in range(n))
        self._passthru[idx] = _PassPending(port.role, payload,
                                           time.time() + self.cfg.route_timeout_s)
        self.hub.stats.passthru_sent += 1
        await port.send_frame(P.pack_passthrough(idx, payload), f"passthru idx={idx} ({n}B)")

    async def _stats_task(self) -> None:
        while self._stress_running:
            self.hub.stats.bad_crc = (
                (self.master.bad_crc if self.master else 0)
                + (self.aux.bad_crc if self.aux else 0)
                + (self.downlink.bad_crc if self.downlink else 0)
            )
            self._update_utilization()
            self.hub.push_stats()
            await asyncio.sleep(1.0)

    def _update_utilization(self) -> None:
        """EMA-smoothed per-port TX/RX % of baud capacity since the last tick."""
        now = time.time()
        dt = now - self._util_last_t
        if dt <= 0:
            return
        util = {}
        for role in ROLES:
            obj = self.objs[role]
            if obj is None:
                self._util_last.pop(role, None)
                self._util_ema.pop(role, None)
                continue
            last = self._util_last.get(role, (obj.tx_bytes, obj.rx_bytes))
            tx_bps = max(0, obj.tx_bytes - last[0]) / dt
            rx_bps = max(0, obj.rx_bytes - last[1]) / dt
            self._util_last[role] = (obj.tx_bytes, obj.rx_bytes)
            ema = self._util_ema.setdefault(role, {"tx": 0.0, "rx": 0.0})
            ema["tx"] = _UTIL_ALPHA * util_pct(tx_bps, self.cfg.baud) + (1 - _UTIL_ALPHA) * ema["tx"]
            ema["rx"] = _UTIL_ALPHA * util_pct(rx_bps, self.cfg.baud) + (1 - _UTIL_ALPHA) * ema["rx"]
            util[role] = {"tx": round(ema["tx"], 1), "rx": round(ema["rx"], 1)}
        self._util_last_t = now
        self.hub.stats.port_util = util

    async def _sweeper_task(self) -> None:
        while self._stress_running:
            now = time.time()
            for guid, q in self._pending.items():
                while q and q[0].deadline <= now:
                    q.popleft()
                    self.hub.stats.routing_unrouted += 1
            for idx in [i for i, p in self._passthru.items() if p.deadline <= now]:
                self._passthru.pop(idx, None)
                self.hub.stats.passthru_lost += 1
            await asyncio.sleep(0.5)
