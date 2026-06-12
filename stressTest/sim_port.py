"""SimPort — one COM port playing the downstream devices on aux OR downlink.

Adapted from ../virtualRacks/rack.py. Where Rack loaded its trays from a
persisted state file, SimPort takes a caller-supplied list of GUIDs (the
controller owns the GUID->expected-port assignment). It answers the InoHub's
inventory walk (0xE1 -> 0xF1 per device) so the hub learns which port each GUID
lives on, and replies to addressed traffic exactly like a real tray.

Routing-verification hook: whenever an addressed binary/JSON frame matches one
of this port's devices, ``observe(guid, role)`` is invoked *before* replying so
the controller can confirm the hub routed it to the correct port.
"""
from __future__ import annotations

import asyncio
import json as _json
import uuid as _uuid
from typing import Callable, Optional

import serial_asyncio  # type: ignore

import protocol as P
from framing import Decoder, FrameType, encode_binary, STARTUP
from device import SimDevice
from telemetry import LogRing

ObserveCb = Callable[[bytes, str], None]


class SimPort:
    def __init__(self, role: str, port: str, baud: int, guids: list[bytes],
                 log_ring: LogRing, observe: ObserveCb, *, stations: int = 80) -> None:
        self.role = role          # "aux" | "downlink"
        self.port = port
        self.baud = baud
        self.stations = stations
        self.log = log_ring
        self.observe = observe
        self.devices: list[SimDevice] = [
            SimDevice(g, index=i, stations=stations) for i, g in enumerate(guids)
        ]
        self._by_guid: dict[bytes, SimDevice] = {d.guid: d for d in self.devices}
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._task: Optional[asyncio.Task] = None
        self._decoder = Decoder()
        # Byte counters for port-utilization estimate.
        self.tx_bytes = 0
        self.rx_bytes = 0
        # Set by the session: called with role on a startup handshake (hub reboot).
        self.on_startup = None

    @property
    def bad_crc(self) -> int:
        return self._decoder.bad_crc

    def label(self) -> str:
        return f"{self.role}:{self.port}"

    async def open(self) -> None:
        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self.port, baudrate=self.baud
        )
        self.log.append(port=self.label(), direction="SYS", guid=None,
                        summary=f"{self.role} open, {len(self.devices)} devices @ {self.baud}",
                        level="info")
        self._task = asyncio.create_task(self._run(), name=f"simport:{self.role}")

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
                        summary=f"{self.role} closed", level="info")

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
                try:
                    await self._dispatch(ftype, frame)
                except Exception as e:
                    self.log.append(port=self.label(), direction="ERR", guid=None,
                                    summary=f"dispatch error: {e}", level="error")

    async def _dispatch(self, ftype: FrameType, frame: bytes) -> None:
        if ftype is FrameType.STARTUP:
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary="startup handshake from hub", raw=frame.hex())
            if self.on_startup:
                self.on_startup(self.role)
            return
        if ftype is FrameType.STRING:
            text = frame.decode("ascii", errors="replace")
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary=f"ASCII: {text!r}", raw=frame.hex())
            return
        if ftype is FrameType.JSON:
            await self._dispatch_json(frame)
            return
        if ftype is FrameType.BINARY:
            await self._dispatch_binary(frame)
            return

    async def _dispatch_binary(self, payload: bytes) -> None:
        if not payload:
            return
        op = payload[0]
        opname = P.opcode_name(op)

        # Inventory probe: each device replies 0xF1 with addr = seed + index so
        # the hub maps the GUID to THIS port.
        if op == P.RequestInventoryBoardAddresses:
            seed = int.from_bytes(payload[1:3], "big") if len(payload) >= 3 else 0
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary=f"{opname} (seed=0x{seed:04X})", raw=payload.hex())
            for dev in self.devices:
                addr = (seed + dev.index) & 0xFFFF
                resp = P.pack_return_address(addr, dev.guid, dev.stations)
                await self._write(encode_binary(resp))
                self.log.append(port=self.label(), direction="TX", guid=dev.guid.hex(),
                                summary=f"ReturnAddressBroadcast addr=0x{addr:04X}",
                                raw=resp.hex())
            return

        # Other broadcast opcodes (e.g. ver 'v'): fan out, no routing assertion.
        if op in P.BROADCAST_OPCODES:
            self.log.append(port=self.label(), direction="RX", guid=None,
                            summary=f"{opname} (broadcast)", raw=payload.hex())
            for dev in self.devices:
                result, summary = dev.handle_binary(payload)
                await self._emit_response(dev, result, summary)
            return

        # GUID-addressed opcode: this frame was *routed* to us by the hub.
        if op in P.OPCODES_WITH_GUID:
            if len(payload) < 1 + P.GUID_LEN:
                self.log.append(port=self.label(), direction="ERR", guid=None,
                                summary=f"{opname}: payload too short for GUID",
                                raw=payload.hex(), level="error")
                return
            guid = bytes(payload[1:1 + P.GUID_LEN])
            self.observe(guid, self.role)
            dev = self._by_guid.get(guid)
            if dev is None:
                # Hub routed a GUID here that we don't own — still observed above.
                self.log.append(port=self.label(), direction="RX", guid=guid.hex(),
                                summary=f"{opname}: GUID not on this port",
                                raw=payload.hex(), level="warn")
                return
            self.log.append(port=self.label(), direction="RX", guid=guid.hex(),
                            summary=opname, raw=payload.hex())
            result, summary = dev.handle_binary(payload)
            await self._emit_response(dev, result, summary)
            return

        self.log.append(port=self.label(), direction="RX", guid=None,
                        summary=f"unknown opcode 0x{op:02X}", raw=payload.hex(), level="warn")

    async def _dispatch_json(self, raw: bytes) -> None:
        try:
            obj = _json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as e:
            self.log.append(port=self.label(), direction="ERR", guid=None,
                            summary=f"JSON parse error: {e}",
                            raw=raw.decode("utf-8", "replace"), level="error")
            return
        if not isinstance(obj, dict):
            return

        target_uuid = obj.get("uuid", "") if isinstance(obj.get("uuid", ""), str) else ""
        dev = self._lookup_device(target_uuid) if target_uuid else None
        if dev is None:
            # Not ours (or broadcast) — ignore quietly to avoid log noise.
            return

        guid = dev.guid
        self.observe(guid, self.role)
        self.log.append(port=self.label(), direction="RX", guid=guid.hex(),
                        summary=f"JSON cmd={obj.get('cmd')} record={obj.get('record')}",
                        raw=raw.decode("utf-8", "replace"))
        result, summary = dev.handle_json(obj)
        await self._emit_response(dev, ("raw", result) if result else None, summary)

    def _lookup_device(self, uuid_text: str) -> Optional[SimDevice]:
        s = uuid_text.strip()
        if not s:
            return None
        try:
            u = _uuid.UUID(s)
            dev = self._by_guid.get(u.bytes_le) or self._by_guid.get(u.bytes)
            if dev:
                return dev
        except (ValueError, AttributeError):
            pass
        clean = s.replace(" ", "").replace("-", "").lower()
        if len(clean) == 32:
            try:
                return self._by_guid.get(bytes.fromhex(clean))
            except ValueError:
                pass
        return None

    async def _emit_response(self, dev: SimDevice, result, summary: str) -> None:
        if result is None:
            self.log.append(port=self.label(), direction="TX", guid=dev.guid.hex(),
                            summary=f"(silent) {summary}")
            return
        if isinstance(result, tuple) and len(result) == 2 and result[0] == "raw":
            data = result[1]
            await self._write(data)
            self.log.append(port=self.label(), direction="TX", guid=dev.guid.hex(),
                            summary=summary, raw=data.decode("utf-8", "replace"))
            return
        framed = encode_binary(result)
        await self._write(framed)
        self.log.append(port=self.label(), direction="TX", guid=dev.guid.hex(),
                        summary=summary, raw=result.hex())

    async def send_frame(self, payload: bytes, summary: str) -> None:
        """Emit a binary packet upstream from this bus (e.g. an unsolicited
        tray report). Wraps `payload` in STX/CRC/ETX framing."""
        await self._write(encode_binary(payload))
        self.log.append(port=self.label(), direction="TX", guid=None,
                        summary=summary, raw=payload.hex())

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
