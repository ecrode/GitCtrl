"""Per-COM-port GUID persistence — state/<sanitized_port>.json."""
from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Optional

STATE_DIR = Path(__file__).resolve().parent / "state"
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _state_path(port: str) -> Path:
    safe = _SAFE.sub("_", port)
    return STATE_DIR / f"{safe}.json"


def _gen_guid() -> str:
    return secrets.token_hex(16)


def load_state(port: str) -> Optional[dict]:
    p = _state_path(port)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def save_state(port: str, baud: int, trays: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = _state_path(port)
    p.write_text(json.dumps({
        "port": port,
        "baud": baud,
        "trays": trays,
    }, indent=2))


def clear_state(port: str) -> None:
    p = _state_path(port)
    try:
        os.remove(p)
    except FileNotFoundError:
        pass


def ensure_state(port: str, baud: int, tray_count: int, stations: int = 80) -> dict:
    """Load existing state, or create a fresh one with random GUIDs.

    If the existing state has fewer trays than requested, top it up. If it has
    more, truncate. Baud is updated to the latest request.
    """
    st = load_state(port) or {"port": port, "baud": baud, "trays": []}
    st["baud"] = baud
    trays = st.get("trays", [])
    if len(trays) > tray_count:
        trays = trays[:tray_count]
    while len(trays) < tray_count:
        trays.append({"guid": _gen_guid(), "stations": stations})
    st["trays"] = trays
    save_state(port, baud, trays)
    return st
