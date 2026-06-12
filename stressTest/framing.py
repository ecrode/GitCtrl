"""STX/ETX/DLE framing — matches uart.c::Packet_Send / Capture_Data exactly.

Frame on the wire:
    [STX][STX] <DLE-escaped payload> <DLE-escaped CRC> [ETX]

STX=0x02, ETX=0x03, DLE=0x10. Any payload or CRC byte equal to one of those
three is prefixed with DLE. CRC is the 8-bit two's complement of the unescaped
payload sum: ``CRC = (-sum(payload)) & 0xFF`` — so
``(sum(payload) + CRC) & 0xFF == 0`` validates a received frame.

Strings are newline-terminated; JSON is detected by balanced braces. Both share
the same byte stream and the same decoder state machine.

Copied verbatim from ../virtualRacks/framing.py so stressTest is self-contained.
"""
from __future__ import annotations

from enum import Enum
from typing import Iterator

STX = 0x02
ETX = 0x03
DLE = 0x10

# Startup handshake: DLE, ETX, ETX — sent 3x on boot per UART.
STARTUP = bytes([DLE, ETX, ETX])


def encode_binary(payload: bytes) -> bytes:
    """Wrap `payload` in STX/STX ... CRC ETX framing."""
    out = bytearray([STX, STX])
    csum = 0
    for b in payload:
        if b in (STX, ETX, DLE):
            out.append(DLE)
        out.append(b)
        csum = (csum + b) & 0xFF
    crc = (-csum) & 0xFF
    if crc in (STX, ETX, DLE):
        out.append(DLE)
    out.append(crc)
    out.append(ETX)
    return bytes(out)


class _S(Enum):
    IDLE = 0
    ARMED = 1
    LOADING = 2
    DISARMED = 3
    JSON = 4
    STRING = 5


class FrameType(Enum):
    BINARY = "bin"
    JSON = "json"
    STRING = "str"
    STARTUP = "startup"


class Decoder:
    """Feed bytes one at a time; yields (FrameType, bytes) when a frame completes.

    BINARY frames return the unescaped payload (no STX/CRC/ETX). The decoder
    validates the CRC and silently drops frames whose CRC fails (caller can
    inspect ``self.bad_crc`` to count them).
    """

    def __init__(self) -> None:
        self.state = _S.IDLE
        self.buf = bytearray()
        self.csum = 0
        self.startup_idx = 0
        self.json_level = 0
        self.bad_crc = 0

    def feed(self, data: bytes) -> Iterator[tuple[FrameType, bytes]]:
        for b in data:
            yield from self._step(b)

    def _reset_idle(self) -> None:
        self.state = _S.IDLE
        self.buf.clear()
        self.csum = 0
        self.json_level = 0

    def _step(self, b: int) -> Iterator[tuple[FrameType, bytes]]:
        # Startup handshake (DLE,ETX,ETX = 10 03 03) is only valid on an IDLE
        # line. It must NOT be scanned mid-frame: a frame whose CRC byte is ETX
        # (0x03) is escaped to `10 03` and then terminated by ETX `03`, so the
        # frame tail is `... 10 03 03` — identical to the startup sequence. Only
        # scanning while IDLE avoids that false positive (and the resulting
        # frame-drop, since the detector would otherwise eat the terminating ETX).
        if self.state is _S.IDLE:
            if b == STARTUP[self.startup_idx]:
                self.startup_idx += 1
                if self.startup_idx == len(STARTUP):
                    self.startup_idx = 0
                    yield FrameType.STARTUP, bytes(STARTUP)
                    return
            else:
                self.startup_idx = 0
        else:
            self.startup_idx = 0

        if self.state is _S.IDLE:
            if b == STX:
                self.state = _S.ARMED
                return
            if b == ord('{'):
                self.state = _S.JSON
                self.buf = bytearray(b'{')
                self.json_level = 1
                return
            if b in (ord('\r'), ord('\n')):
                if self.buf:
                    out = bytes(self.buf)
                    self.buf.clear()
                    yield FrameType.STRING, out
                return
            if b >= 0x20:
                # Accumulate a printable string (ASCII commands like "bootload\n").
                self.state = _S.STRING
                self.buf = bytearray([b])
            return

        if self.state is _S.STRING:
            if b in (ord('\r'), ord('\n')):
                out = bytes(self.buf)
                self.buf.clear()
                self.state = _S.IDLE
                yield FrameType.STRING, out
                return
            if b == STX:
                self.buf.clear()
                self.state = _S.ARMED
                return
            if b >= 0x20:
                self.buf.append(b)
            return

        if self.state is _S.JSON:
            if b == ord('{'):
                self.json_level += 1
                self.buf.append(b)
                return
            if b == ord('}'):
                self.json_level -= 1
                self.buf.append(b)
                if self.json_level == 0:
                    out = bytes(self.buf)
                    self.buf.clear()
                    self.state = _S.IDLE
                    yield FrameType.JSON, out
                return
            if b < 0x20:
                # Stray control byte inside JSON — reset like firmware does.
                self.buf.clear()
                self.json_level = 0
                self.state = _S.IDLE
                return
            self.buf.append(b)
            return

        if self.state is _S.ARMED:
            if b == STX:
                self.buf.clear()
                self.csum = 0
                self.state = _S.LOADING
            else:
                self.state = _S.IDLE
            return

        if self.state is _S.LOADING:
            if b == STX:
                self.buf.clear()
                self.csum = 0
                self.state = _S.LOADING  # restart
                return
            if b == ETX:
                # Last accumulated byte is the CRC; pop it off the payload.
                if not self.buf:
                    self._reset_idle()
                    return
                crc_byte = self.buf[-1]
                payload = bytes(self.buf[:-1])
                # csum included crc_byte too. payload_sum = csum - crc_byte.
                payload_sum = (self.csum - crc_byte) & 0xFF
                self._reset_idle()
                if ((payload_sum + crc_byte) & 0xFF) == 0:
                    yield FrameType.BINARY, payload
                else:
                    self.bad_crc += 1
                return
            if b == DLE:
                self.state = _S.DISARMED
                return
            self.buf.append(b)
            self.csum = (self.csum + b) & 0xFF
            return

        if self.state is _S.DISARMED:
            self.buf.append(b)
            self.csum = (self.csum + b) & 0xFF
            self.state = _S.LOADING
            return
