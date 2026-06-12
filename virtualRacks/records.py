"""Per-tray EEPROM record store — faithful to firmware semantics.

Each VirtualTray owns one RecordStore tied to its UUID. The store mimics
the on-chip CAT25128 EEPROM (16 KB total, 32-byte header per record, data
follows). Persisted to ``state/records/<uuid>.json`` so records survive
simulator restarts.

Response shapes match `uart.c:346-372` and `eeprom.c:460-492` in the
firmware verbatim, including UPPERCASE ``"OK"`` result strings.
"""
from __future__ import annotations

import json
import os
import uuid as _uuid
from pathlib import Path
from typing import Any, Optional

STATE_DIR = Path(__file__).resolve().parent / "state"
RECORDS_DIR = STATE_DIR / "records"

NAME_MAX = 23                  # 23 chars + NUL in ee_rec_hdr_t::name[24]
HEADER_BYTES = 32              # sizeof(ee_rec_hdr_t) on the real chip
TOTAL_CAPACITY = 16 * 1024     # CAT25128 = 16 KB

TYPE_ASCII = "ascii"
TYPE_BINARY = "binary"


def crc16_ccitt_false(data: bytes, seed: int = 0xFFFF) -> int:
    """Poly 0x1021, init 0xFFFF, no reflect, no final XOR. Matches
    ``crc16_ccitt_false`` in firmware/packets.c:26-38."""
    crc = seed & 0xFFFF
    for b in data:
        crc ^= (b << 8) & 0xFFFF
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _serialize(value: Any) -> tuple[bytes, str]:
    """Serialize a JSON value to the bytes that get CRC'd and length-counted.

    Strings are stored as UTF-8 with type ASCII; everything else is stored
    as compact JSON text with type BINARY. (The firmware distinguishes the
    two by ee_type_t but treats both as opaque blobs on the wire.)
    """
    if isinstance(value, str):
        return value.encode("utf-8"), TYPE_ASCII
    return json.dumps(value, separators=(",", ":")).encode("utf-8"), TYPE_BINARY


def _uuid_str_for_store(guid: bytes) -> str:
    return str(_uuid.UUID(bytes_le=guid))


class RecordStore:
    def __init__(self, guid: bytes) -> None:
        self.guid = guid
        self.uuid_str = _uuid_str_for_store(guid)
        self._records: dict[str, dict] = {}
        self._load_from_disk()

    # ----- persistence ----------------------------------------------------

    def _path(self) -> Path:
        return RECORDS_DIR / f"{self.uuid_str}.json"

    def _load_from_disk(self) -> None:
        p = self._path()
        if not p.exists():
            return
        try:
            payload = json.loads(p.read_text())
        except (OSError, ValueError):
            return
        recs = payload.get("records")
        if isinstance(recs, dict):
            # Strip out any entries that don't match expected shape; keep
            # the rest. Backwards-compatible loading.
            for name, meta in recs.items():
                if not isinstance(meta, dict):
                    continue
                self._records[name] = {
                    "data": meta.get("data"),
                    "crc": int(meta.get("crc", 0)) & 0xFFFF,
                    "size": int(meta.get("size", 0)),
                    "type": meta.get("type", TYPE_BINARY),
                    "flags": int(meta.get("flags", 0)),
                    "corrupt": bool(meta.get("corrupt", False)),
                }

    def _save_to_disk(self) -> None:
        RECORDS_DIR.mkdir(parents=True, exist_ok=True)
        self._path().write_text(json.dumps({
            "uuid": self.uuid_str,
            "records": self._records,
        }, indent=2))

    # ----- accounting -----------------------------------------------------

    def used_bytes(self) -> int:
        return sum(HEADER_BYTES + r["size"] for r in self._records.values())

    def free_bytes(self) -> int:
        return max(0, TOTAL_CAPACITY - self.used_bytes())

    # ----- query / mutate -------------------------------------------------

    def list_all(self) -> list[dict]:
        """Return the firmware-shaped list array including the free_space
        pseudo-record terminator."""
        out: list[dict] = []
        for name, meta in self._records.items():
            entry = {"name": name, "crc": meta["crc"], "s": meta["size"]}
            if meta.get("corrupt"):
                entry["corrupt"] = 1
            out.append(entry)
        out.append({"name": "free_space", "crc": 0, "s": self.free_bytes()})
        return out

    def load(self, name: str) -> Optional[dict]:
        meta = self._records.get(name)
        if meta is None:
            return None
        return dict(meta)  # shallow copy

    def save(self, name: str, value: Any) -> str:
        """Insert/update a record. Returns one of: ``"OK"``, ``"E_NAME"``,
        ``"E_FULL"``, ``"DONE_SAME"``. Caller still emits the list response
        either way (firmware behavior)."""
        if not isinstance(name, str) or not name:
            return "E_NAME"
        if len(name.encode("utf-8")) > NAME_MAX:
            return "E_NAME"

        blob, type_str = _serialize(value)
        size = len(blob)
        crc = crc16_ccitt_false(blob)

        existing = self._records.get(name)
        if existing is not None and existing["crc"] == crc and existing["size"] == size:
            # Identical content — firmware's EE_DONE_SAME path: no rewrite,
            # still return the list.
            return "DONE_SAME"

        # Check capacity. If the record exists, treat its current footprint
        # as freed before checking.
        projected_used = self.used_bytes()
        if existing is not None:
            projected_used -= (HEADER_BYTES + existing["size"])
        projected_used += (HEADER_BYTES + size)
        if projected_used > TOTAL_CAPACITY:
            return "E_FULL"

        self._records[name] = {
            "data": value,
            "crc": crc,
            "size": size,
            "type": type_str,
            "flags": 0,
            "corrupt": False,
        }
        self._save_to_disk()
        return "OK"

    def delete(self, name: str) -> str:
        if name not in self._records:
            return "E_NOREC"
        del self._records[name]
        self._save_to_disk()
        return "OK"

    def clear(self) -> None:
        self._records.clear()
        try:
            os.remove(self._path())
        except FileNotFoundError:
            pass
