"""UplinkMaster — the host/master side on the InoHub uplink port.

Sends the stress traffic (inventory walk, addressed version/record/status
requests) plus the periodic ``free?\\n`` memory query, and runs a read loop that
parses the hub's replies: ``<Free: N>`` ASCII lines feed the memory graph, and
relayed device responses (JSON/binary) count as round-trips.
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid as _uuid
from typing import Optional

import serial_asyncio  # type: ignore

import protocol as P
from framing import Decoder, FrameType, encode_binary
from telemetry import LogRing, TelemetryHub

_FREE_RE = re.compile(r"<?Free:\s*(\d+)", re.IGNORECASE)


class UplinkMaster:
    def __init__(self, port: str, baud: int, log_ring: LogRing, hub: TelemetryHub) -> None:
        self.port = port
        self.baud = baud
        self.log = log_ring
        self.hub = hub
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._task: Optional[asyncio.Task] = None
        self._decoder = Decoder()
        # Byte counters for port-utilization estimate.
        self.tx_bytes = 0
        self.rx_bytes = 0
        # Set by the session: called with (index, payload) on each 0x15 frame the
        # hub forwards up to uplink, so the master can match it by index.
        self.on_passthrough = None
        # Set by the session: ram.debug telemetry + crash-recovery status.
        self.on_ram = None      # called with the `ram` dict
        self.on_crash = None    # called with the `crash` dict (oom_count/panic_count/last)
        self.on_startup = None  # called with role on a startup handshake (hub reboot)

    @property
    def bad_crc(self) -> int:
        return self._decoder.bad_crc

    def label(self) -> str:
        return f"uplink:{self.port}"

    async def open(self) -> None:
        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self.port, baudrate=self.baud
        )
        self.log.append(port=self.label(), direction="SYS", guid=None,
                        summary=f"uplink open @ {self.baud}", level="info")
        self._task = asyncio.create_task(self._run(), name="uplink:read")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
        self._reader = None
        self.log.append(port=self.label(), direction="SYS", guid=None,
                        summary="uplink closed", level="info")

    # ----- TX: request builders -------------------------------------------

    async def _write(self, data: bytes) -> None:
        if not self._writer:
            return
        self.tx_bytes += len(data)
        self._writer.write(data)
        try:
            await self._writer.drain()
        except Exception as e:
            self.log.append(port=self.label(), direction="ERR", guid=None,
                            summary=f"serial write error: {e}", level="error")

    async def send_inventory(self, seed: int = 0) -> None:
        payload = P.pack_inventory_request(seed)
        await self._write(encode_binary(payload))
        self.log.append(port=self.label(), direction="TX", guid=None,
                        summary=f"INVREQ seed=0x{seed:04X}", raw=payload.hex())

    async def send_ver(self, guid: bytes) -> None:
        """Addressed (routable) version query via JSON record:ver."""
        line = json.dumps({"uuid": str(_uuid.UUID(bytes_le=guid)), "record": "ver"},
                          separators=(",", ":")) + "\r\n"
        await self._write(line.encode("ascii"))
        self.log.append(port=self.label(), direction="TX", guid=guid.hex(),
                        summary="ver (json record:ver)", raw=line.strip())

    async def send_read_status(self, guid: bytes, station_id: int) -> None:
        payload = P.pack_read_station_status(guid, station_id)
        await self._write(encode_binary(payload))
        self.log.append(port=self.label(), direction="TX", guid=guid.hex(),
                        summary=f"ReadStationStatus sid={station_id}", raw=payload.hex())

    async def send_write_status(self, guid: bytes, station_id: int, ctrl: int) -> None:
        payload = P.pack_write_station_status(guid, station_id, ctrl)
        await self._write(encode_binary(payload))
        self.log.append(port=self.label(), direction="TX", guid=guid.hex(),
                        summary=f"WriteStationStatusR2 sid={station_id} ctrl=0x{ctrl:02X}",
                        raw=payload.hex())

    async def send_record(self, guid: bytes, op: str, name: str, data: Optional[dict] = None) -> None:
        obj = {"uuid": str(_uuid.UUID(bytes_le=guid)), "cmd": op, "record": name}
        if data is not None:
            obj["data"] = data
        line = json.dumps(obj, separators=(",", ":")) + "\r\n"
        await self._write(line.encode("ascii"))
        self.log.append(port=self.label(), direction="TX", guid=guid.hex(),
                        summary=f"record {op} {name}", raw=line.strip())

    async def send_free_query(self) -> None:
        await self._write(b"free?\n")
        self.log.append(port=self.label(), direction="TX", guid=None, summary="free?")

    async def send_ram_debug(self, on: bool = True) -> None:
        cmd = b"ram.debug\n" if on else b"ram.debug.off\n"
        await self._write(cmd)
        self.log.append(port=self.label(), direction="TX", guid=None,
                        summary=f"ram.debug {'on' if on else 'off'}")

    # ----- RX: hub replies -------------------------------------------------

    async def _run(self) -> None:
        assert self._reader is not None
        while True:
            try:
                chunk = await self._reader.read(256)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.append(port=self.label(), direction="ERR", guid=None,
                                summary=f"serial read error: {e}", level="error")
                await asyncio.sleep(0.5)
                continue
            if not chunk:
                await asyncio.sleep(0.01)
                continue
            self.rx_bytes += len(chunk)
            for ftype, frame in self._decoder.feed(chunk):
                self._handle(ftype, frame)

    def _handle(self, ftype: FrameType, frame: bytes) -> None:
        if ftype is FrameType.STARTUP:
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary="startup handshake from hub", raw=frame.hex())
            if self.on_startup:
                self.on_startup("uplink")
            return
        if ftype is FrameType.STRING:
            text = frame.decode("ascii", errors="replace")
            m = _FREE_RE.search(text)
            if m:
                # Log only — used by the free? probe to identify the uplink cable.
                # RAM telemetry comes from ram.debug JSON, not from free?.
                self.log.append(port=self.label(), direction="RX", guid=None,
                                summary=f"<Free: {int(m.group(1))}>", raw=text)
            else:
                self.log.append(port=self.label(), direction="RX", guid=None,
                                summary=f"ASCII: {text!r}", raw=text)
            return
        if ftype is FrameType.JSON:
            text = frame.decode("utf-8", errors="replace")
            obj = None
            try:
                obj = json.loads(text)
            except Exception:
                obj = None
            if isinstance(obj, dict):
                if isinstance(obj.get("ram"), dict) and self.on_ram:
                    self.log.append(port=self.label(), direction="RX", guid=None,
                                    summary="ram.debug telemetry", raw=text)
                    self.on_ram(obj["ram"])
                    return
                if isinstance(obj.get("crash"), dict) and self.on_crash:
                    self.log.append(port=self.label(), direction="RX", guid=None,
                                    summary="crash status", raw=text, level="error")
                    self.on_crash(obj["crash"])
                    return
            self.hub.stats.responses_ok += 1
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary="JSON reply (relayed)", raw=text)
            return
        if ftype is FrameType.BINARY:
            # 0x15 forwarded up from aux/downlink by the hub — match it by index.
            if frame and frame[0] == P.PassThrough and self.on_passthrough:
                parsed = P.parse_passthrough(frame)
                if parsed is not None:
                    idx, payload = parsed
                    self.log.append(port=self.label(), direction="RX", guid=None,
                                    summary=f"passthru idx={idx} ({len(payload)}B)", raw=frame.hex())
                    self.on_passthrough(idx, payload)
                    return
            self.hub.stats.responses_ok += 1
            op = frame[0] if frame else 0
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary=f"binary reply {P.opcode_name(op)}", raw=frame.hex())
            return
