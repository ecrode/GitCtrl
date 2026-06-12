"""Rack — one COM port hosting N virtual trays.

Owns a serial transport (via pyserial-asyncio), a Decoder fed by the RX
stream, and a list of VirtualTray instances. Dispatches incoming frames to
the tray whose GUID matches the embedded GUID; unknown-GUID packets are
logged as errors and dropped.
"""
from __future__ import annotations

import asyncio
import json as _json
import uuid as _uuid
from typing import Optional

import serial_asyncio  # type: ignore

import protocol as P
from framing import Decoder, FrameType, encode_binary, STARTUP
from log_ring import LogRing
from persistence import ensure_state, clear_state, save_state
from tray import VirtualTray


class Rack:
    def __init__(self, port: str, baud: int, tray_count: int,
                 log_ring: LogRing, *, stations: int = 80) -> None:
        self.port = port
        self.baud = baud
        self.tray_count = tray_count
        self.stations = stations
        self.log = log_ring
        self.trays: list[VirtualTray] = []
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._task: Optional[asyncio.Task] = None
        self._decoder = Decoder()
        self._by_guid: dict[bytes, VirtualTray] = {}

    def _load_trays(self) -> None:
        st = ensure_state(self.port, self.baud, self.tray_count, self.stations)
        self.trays = []
        self._by_guid.clear()
        for i, t in enumerate(st["trays"]):
            guid = bytes.fromhex(t["guid"])
            tray = VirtualTray(guid, index=i, stations=t.get("stations", self.stations))
            self.trays.append(tray)
            self._by_guid[guid] = tray

    def snapshot(self) -> dict:
        return {
            "port": self.port,
            "baud": self.baud,
            "tray_count": len(self.trays),
            "trays": [
                {"index": t.index, "guid": t.guid.hex(), "stations": t.stations}
                for t in self.trays
            ],
        }

    async def open(self) -> None:
        self._load_trays()
        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self.port, baudrate=self.baud
        )
        self.log.append(port=self.port, direction="SYS", guid=None,
                        summary=f"port opened, {len(self.trays)} trays @ {self.baud}",
                        level="info")
        # Startup handshake — 3x on the port, ~200 ms apart.
        for _ in range(3):
            self._writer.write(bytes(STARTUP))
            await self._writer.drain()
            await asyncio.sleep(0.2)
        self.log.append(port=self.port, direction="TX", guid=None,
                        summary="startup handshake (3x DLE,ETX,ETX)", raw=STARTUP.hex())
        self._task = asyncio.create_task(self._run(), name=f"rack:{self.port}")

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
        self.log.append(port=self.port, direction="SYS", guid=None,
                        summary="port closed", level="info")

    def clear_guids(self) -> None:
        clear_state(self.port)
        # Trays will be regenerated next time open() is called.

    async def _run(self) -> None:
        assert self._reader is not None
        while True:
            try:
                chunk = await self._reader.read(256)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.append(port=self.port, direction="ERR", guid=None,
                                summary=f"serial read error: {e}", level="error")
                await asyncio.sleep(0.5)
                continue
            if not chunk:
                await asyncio.sleep(0.01)
                continue
            for ftype, frame in self._decoder.feed(chunk):
                try:
                    await self._dispatch(ftype, frame)
                except Exception as e:
                    self.log.append(port=self.port, direction="ERR", guid=None,
                                    summary=f"dispatch error: {e}", level="error")

    async def _dispatch(self, ftype: FrameType, frame: bytes) -> None:
        if ftype is FrameType.STARTUP:
            self.log.append(port=self.port, direction="RX", guid=None,
                            summary="startup handshake from host", raw=frame.hex())
            return

        if ftype is FrameType.STRING:
            try:
                text = frame.decode("ascii", errors="replace")
            except Exception:
                text = frame.hex()
            self.log.append(port=self.port, direction="RX", guid=None,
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

        # 1a) Inventory probe: broadcast WITH a seed address. Each tray's reply
        # carries addr = seed + tray.index (16-bit wrap), matching the
        # Network16inc-on-forward semantics of the real bus.
        if op == P.RequestInventoryBoardAddresses:
            seed = int.from_bytes(payload[1:3], "big") if len(payload) >= 3 else 0
            self.log.append(port=self.port, direction="RX", guid=None,
                            summary=f"{opname} (broadcast, seed=0x{seed:04X})",
                            raw=payload.hex())
            for tray in self.trays:
                addr = (seed + tray.index) & 0xFFFF
                resp = P.pack_return_address(addr, tray.guid, tray.stations)
                framed = encode_binary(resp)
                await self._write(framed)
                self.log.append(port=self.port, direction="TX", guid=tray.guid.hex(),
                                summary=f"ReturnAddressBroadcast addr=0x{addr:04X}",
                                raw=resp.hex())
            return

        # 1b) Other broadcast opcodes (no address): fan out to every tray.
        if op in P.BROADCAST_OPCODES:
            self.log.append(port=self.port, direction="RX", guid=None,
                            summary=f"{opname} (broadcast)", raw=payload.hex())
            for tray in self.trays:
                result, summary = tray.handle_binary(payload)
                await self._emit_response(tray, result, summary)
            return

        # 2) GUID-addressed opcode: extract and route.
        if op in P.OPCODES_WITH_GUID:
            if len(payload) < 1 + P.GUID_LEN:
                self.log.append(port=self.port, direction="ERR", guid=None,
                                summary=f"{opname}: payload too short for GUID",
                                raw=payload.hex(), level="error")
                return
            guid = bytes(payload[1:1 + P.GUID_LEN])
            tray = self._by_guid.get(guid)
            if tray is None:
                self.log.append(port=self.port, direction="ERR", guid=guid.hex(),
                                summary=f"{opname}: unknown GUID, dropped",
                                raw=payload.hex(), level="error")
                return
            self.log.append(port=self.port, direction="RX", guid=tray.guid.hex(),
                            summary=f"{opname}", raw=payload.hex())
            result, summary = tray.handle_binary(payload)
            await self._emit_response(tray, result, summary)
            return

        # 3) Unknown / not-yet-implemented opcode — warn and drop.
        self.log.append(port=self.port, direction="RX", guid=None,
                        summary=f"unknown opcode 0x{op:02X}",
                        raw=payload.hex(), level="warn")

    async def _dispatch_json(self, raw: bytes) -> None:
        try:
            obj = _json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as e:
            self.log.append(port=self.port, direction="ERR", guid=None,
                            summary=f"JSON parse error: {e}",
                            raw=raw.decode("utf-8", errors="replace"), level="error")
            return

        if not isinstance(obj, dict):
            self.log.append(port=self.port, direction="ERR", guid=None,
                            summary="JSON not object", raw=raw.decode("utf-8", "replace"),
                            level="error")
            return

        # UUID match. Accept dashed UUID, raw hex (with/without space), or "*".
        target_uuid = obj.get("uuid", "") if isinstance(obj.get("uuid", ""), str) else ""
        target_normalized = target_uuid.strip().replace(" ", "").replace("-", "").lower()

        if target_normalized == "*":
            # Broadcast to all trays.
            self.log.append(port=self.port, direction="RX", guid="*",
                            summary=f"JSON broadcast cmd={obj.get('cmd')} record={obj.get('record')}",
                            raw=raw.decode("utf-8", "replace"))
            for tray in self.trays:
                result, summary = tray.handle_json(obj)
                await self._emit_response(tray, ("raw", result) if result else None, summary)
            return

        target: VirtualTray | None = None
        if target_uuid and isinstance(target_uuid, str):
            target = self._lookup_tray(target_uuid)

        if target is None:
            self.log.append(port=self.port, direction="ERR", guid=target_normalized,
                            summary=f"JSON unknown UUID, dropped (uuid={target_uuid})",
                            raw=raw.decode("utf-8", "replace"), level="error")
            return

        self.log.append(port=self.port, direction="RX", guid=target.guid.hex(),
                        summary=f"JSON cmd={obj.get('cmd')} record={obj.get('record')}",
                        raw=raw.decode("utf-8", "replace"))
        result, summary = target.handle_json(obj)
        await self._emit_response(target, ("raw", result) if result else None, summary)

    def _lookup_tray(self, uuid_text: str) -> Optional[VirtualTray]:
        """Match a tray by uuid string in any of the accepted formats:
        raw hex (with or without internal spaces) OR dashed UUID string
        (Microsoft mixed-endian like uuid.UUID's default str)."""
        s = uuid_text.strip()
        if not s:
            return None
        # Try dashed UUID first (matches what tray.guid_str() emits).
        try:
            u = _uuid.UUID(s)
            tray = self._by_guid.get(u.bytes_le)
            if tray:
                return tray
            tray = self._by_guid.get(u.bytes)  # in case some host sends big-endian
            if tray:
                return tray
        except (ValueError, AttributeError):
            pass
        # Fall back to raw 32-hex string.
        clean = s.replace(" ", "").replace("-", "").lower()
        if len(clean) == 32:
            try:
                return self._by_guid.get(bytes.fromhex(clean))
            except ValueError:
                pass
        return None

    async def _emit_response(self, tray: VirtualTray, result, summary: str) -> None:
        if result is None:
            self.log.append(port=self.port, direction="TX", guid=tray.guid.hex(),
                            summary=f"(silent) {summary}")
            return
        # result is either bytes (wrap in binary framing) or ("raw", bytes).
        if isinstance(result, tuple) and len(result) == 2 and result[0] == "raw":
            data = result[1]
            await self._write(data)
            self.log.append(port=self.port, direction="TX", guid=tray.guid.hex(),
                            summary=summary, raw=data.decode("utf-8", "replace"))
            return
        framed = encode_binary(result)
        await self._write(framed)
        self.log.append(port=self.port, direction="TX", guid=tray.guid.hex(),
                        summary=summary, raw=result.hex())

    async def _write(self, data: bytes) -> None:
        if not self._writer:
            return
        self._writer.write(data)
        try:
            await self._writer.drain()
        except Exception as e:
            self.log.append(port=self.port, direction="ERR", guid=None,
                            summary=f"serial write error: {e}", level="error")
