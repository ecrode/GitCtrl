"""Opcode constants and packed-struct helpers — mirrors packets.h.

Copied verbatim from ../virtualRacks/protocol.py so stressTest is self-contained.
"""
from __future__ import annotations

import struct

# Opcodes (subset; values copied from packets.h::enum commands).
PageRequest = 0x5A
PageData = 0x5B
VerRequest = 0x76          # 'v'
Data_Json = 0x7B           # '{'
ReadStationStatus = 0x81
WriteStationStatusR2 = 0x82
ReadStationStatusReturn = 0x88
ChangeStatusReturn = 0x89
ReadBoardStatusReturn = 0x8A
WriteStationRGBValues = 0xB4
WriteStationStatusR3 = 0xB5
SendConfigurationRequest = 0xC1
SaveConfigurationRequest = 0xC2
SendConfigurationResponse = 0xC4
RequestInventoryBoardAddresses = 0xE1
ResetAllLEDs = 0xE2
InformCartID = 0xF0
ReturnAddressBroadcast = 0xF1
AssignTrayGUID = 0xF3
FirmwareCtrl = 0xFC
AssignGUID = 0xFF

# FirmwareCtrl sub-opcodes
FW_CTRL_IDENTIFY = 0x01
FW_CTRL_RESTART = 0x02
FW_CTRL_RESET = 0x03
FW_CTRL_REQUEST_UPDATE = 0x04
FW_CTRL_DISARM_AUTOBOOT = 0x08
FW_CTRL_APP_RUNNING_NAK = 0x09

GUID_LEN = 16

# Opcodes the firmware accepts without a GUID — broadcast/host-probe variants.
# When the simulator sees one of these, it fans the payload out to every tray
# on the port (each tray returns its own reply, if any).
BROADCAST_OPCODES = frozenset({
    RequestInventoryBoardAddresses,  # 0xE1 — INVREQ_T (cmd + addr_be)
    VerRequest,                      # 0x76 'v' — CMD_T
    ResetAllLEDs,                    # 0xE2 — CMD_T
})


# Opcodes whose first byte is followed by a 16-byte GUID we should match on.
OPCODES_WITH_GUID = frozenset({
    ReadStationStatus,
    WriteStationStatusR2,
    WriteStationStatusR3,
    WriteStationRGBValues,
    AssignTrayGUID,
    AssignGUID,
    FirmwareCtrl,
    PageRequest,
    PageData,
    SendConfigurationRequest,
    SaveConfigurationRequest,
})


def opcode_name(op: int) -> str:
    for k, v in globals().items():
        if isinstance(v, int) and v == op and k[0].isupper() and not k.startswith("FW_CTRL_") and k not in ("GUID_LEN",):
            return k
    return f"0x{op:02X}"


def extract_guid(payload: bytes) -> bytes | None:
    """Return the 16-byte GUID embedded in a packet, or None if the opcode
    doesn't carry one (or the payload is short)."""
    if not payload:
        return None
    op = payload[0]
    if op not in OPCODES_WITH_GUID:
        return None
    if len(payload) < 1 + GUID_LEN:
        return None
    return bytes(payload[1:1 + GUID_LEN])


def pack_return_address(index: int, guid: bytes, station_count: int = 80,
                        firmware_ver: int = 0x0001, config: int = 0,
                        indent: tuple[int, int] = (0, 0x10), runtime: int = 0,
                        alias: int = 0) -> bytes:
    """Build a BOARD_INV_T payload (28 bytes) for ReturnAddressBroadcast.

    Field order (from packets.h:411):
        cmd(1) addr_be(2) GUID(16) alias_be(2) station_count(1)
        FirmwareVer_be(2) config(1) indent(2) runtime(1)
    """
    assert len(guid) == GUID_LEN
    return struct.pack(
        ">B H 16s H B H B BB B",
        ReturnAddressBroadcast,
        index & 0xFFFF,
        guid,
        alias & 0xFFFF,
        station_count & 0xFF,
        firmware_ver & 0xFFFF,
        config & 0xFF,
        indent[0] & 0xFF, indent[1] & 0xFF,
        runtime & 0xFF,
    )


def pack_change_status(guid: bytes, station_id: int, loaded: bool) -> bytes:
    """CHANGE_STATUS_T (packets.h:334) — unsolicited sensor change report."""
    assert len(guid) == GUID_LEN
    data_byte = 0x01 if loaded else 0x00
    return struct.pack(
        ">B 16s B B",
        ChangeStatusReturn,
        guid,
        station_id & 0xFF,
        data_byte,
    )


def pack_fw_app_running_nak(guid: bytes, rejected_cmd: int, rejected_sub: int = 0) -> bytes:
    """FW_APP_NAK_T (packets.h:607) — sent when a BL-only op is addressed to us."""
    assert len(guid) == GUID_LEN
    return struct.pack(
        ">B 16s B B B",
        FirmwareCtrl,
        guid,
        FW_CTRL_APP_RUNNING_NAK,
        rejected_cmd & 0xFF,
        rejected_sub & 0xFF,
    )


def pack_read_station_status_return(guid: bytes, station_id: int, loaded: bool) -> bytes:
    """ReadStationStatusReturn (0x88) — same shape as CHANGE_STATUS_T."""
    assert len(guid) == GUID_LEN
    return struct.pack(
        ">B 16s B B",
        ReadStationStatusReturn,
        guid,
        station_id & 0xFF,
        0x01 if loaded else 0x00,
    )


def guid_hex(guid: bytes) -> str:
    return guid.hex()


def guid_pretty(guid: bytes) -> str:
    h = guid.hex()
    return f"{h[:16]} {h[16:]}"


# ----- request builders (master side) ------------------------------------

def pack_inventory_request(seed: int = 0) -> bytes:
    """INVREQ_T (cmd + addr_be). Big-endian seed address per Network16inc walk."""
    return struct.pack(">B H", RequestInventoryBoardAddresses, seed & 0xFFFF)


def pack_ver_request() -> bytes:
    """CMD_T — 'v' broadcast version request (no GUID)."""
    return bytes([VerRequest])


def pack_read_station_status(guid: bytes, station_id: int) -> bytes:
    """ReadStationStatus (0x81): cmd(1) GUID(16) StationID(1)."""
    assert len(guid) == GUID_LEN
    return struct.pack(">B 16s B", ReadStationStatus, guid, station_id & 0xFF)


def pack_write_station_status(guid: bytes, station_id: int, ctrl: int) -> bytes:
    """WriteStationStatusR2 (0x82): cmd(1) GUID(16) StationID(1) ctrl(1)."""
    assert len(guid) == GUID_LEN
    return struct.pack(">B 16s B B", WriteStationStatusR2, guid, station_id & 0xFF, ctrl & 0xFF)


# ----- 0x15 pass-through integrity test -----------------------------------
# An arbitrary opcode used to push a binary blob from a simulated aux/downlink
# tray up through the hub to the uplink master, so the payload can be compared
# end-to-end (detects corruption / loss on the upstream path).
PassThrough = 0x15


def pack_passthrough(index: int, payload: bytes) -> bytes:
    """[0x15][index_be:2][payload bytes]."""
    return bytes([PassThrough]) + (index & 0xFFFF).to_bytes(2, "big") + bytes(payload)


def parse_passthrough(frame: bytes):
    """Return (index, payload) for a 0x15 frame, or None if it isn't one."""
    if len(frame) < 3 or frame[0] != PassThrough:
        return None
    return int.from_bytes(frame[1:3], "big"), bytes(frame[3:])
