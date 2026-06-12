"""SimDevice — one simulated InoAuto.Flex tray living on the aux or downlink bus.

Adapted from ../virtualRacks/tray.py. The stress tester plays the role of the
downstream devices so a real InoHub can discover them (inventory) and route
addressed traffic to them. Records are kept *in memory* (a plain dict) rather
than persisted to disk like virtualRacks' RecordStore — under stress traffic we
must not thrash the filesystem, and the data itself is throwaway.

Exposes ``handle_binary(payload)`` and ``handle_json(obj)`` returning the bytes
to send back on the wire (or ``None`` for silent commands), mirroring the
firmware's responses.
"""
from __future__ import annotations

import json
import uuid as _uuid
from typing import Optional

import protocol as P

# Mirrors firmware's ver[] in main.c (YYMMDD.patch). Trailing 'v' marks this
# build as the virtual-rack simulator so the host can tell sim from silicon.
APP_VERSION = "260424.11v"
SUPPORT_FLAGS = ["db", "json", "bootloader"]


class SimDevice:
    def __init__(self, guid: bytes, *, index: int, stations: int = 80) -> None:
        assert len(guid) == P.GUID_LEN
        self.guid = guid
        self.index = index
        self.stations = stations
        self.station_loaded = [False] * stations
        # LED state per station: dict with red/green/blink/duration/rate.
        self.led_state: list[dict] = [{} for _ in range(stations)]
        self.bl_armed = 0  # parity even by default
        # In-memory record store: name -> {"data": ..., "crc": int}.
        self.records: dict[str, dict] = {}

    # ----- helpers --------------------------------------------------------

    def guid_str(self) -> str:
        # Microsoft-style GUID: first three fields are little-endian over the
        # raw byte storage, last two are big-endian. Dashes included.
        return str(_uuid.UUID(bytes_le=self.guid))

    @staticmethod
    def _crc16(data: bytes) -> int:
        """CRC16-CCITT (matches records.py)."""
        crc = 0xFFFF
        for b in data:
            crc ^= b << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        return crc

    def _ver_json(self) -> bytes:
        obj = {
            "uuid": self.guid_str(),
            "sent": "db",
            "record": "ver",
            "data": {
                "app": f"InoAuto-{APP_VERSION}",
                "support": SUPPORT_FLAGS,
                "bl-armed": self.bl_armed,
                "stations": self.stations,
                "relay": {"oerr": 0, "alloc_fail": 0, "up": 0, "down": 0, "last_dn_cmd": 0},
            },
        }
        return (json.dumps(obj, separators=(",", ":")) + "\r\n").encode("ascii")

    # ----- binary dispatch ------------------------------------------------

    def handle_binary(self, payload: bytes) -> tuple[Optional[object], str]:
        """Return (response_or_None, summary_for_log).

        Response is either ``None`` (silent), a ``bytes`` packet payload (caller
        wraps in ``framing.encode_binary``), or a ``("raw", bytes)`` tuple
        written to the wire verbatim (already-framed JSON line).
        """
        if not payload:
            return None, "empty"

        op = payload[0]

        if op == P.VerRequest:
            return ("raw", self._ver_json()), "VerRequest -> ver JSON"

        if op == P.AssignGUID or op == P.AssignTrayGUID:
            return None, f"{P.opcode_name(op)} ignored (already provisioned)"

        if op == P.WriteStationStatusR2:
            # cmd(1) GUID(16) StationID(1) ctrl(1)
            if len(payload) >= 19:
                sid = payload[17]
                ctrl = payload[18]
                duration = ctrl & 0x0F
                red = bool((ctrl >> 4) & 1)
                green = bool((ctrl >> 5) & 1)
                rate = (ctrl >> 6) & 1
                blink = bool((ctrl >> 7) & 1)
                if 0 <= sid < self.stations:
                    self.led_state[sid] = {
                        "duration": duration, "red": red, "green": green,
                        "rate": rate, "blink": blink,
                    }
                return None, f"WriteStationStatusR2 sid={sid} ctrl=0x{ctrl:02X}"
            return None, "WriteStationStatusR2 (short)"

        if op == P.ResetAllLEDs:
            self.led_state = [{} for _ in range(self.stations)]
            return None, "ResetAllLEDs"

        if op == P.ReadStationStatus:
            # cmd(1) GUID(16) StationID(1)
            if len(payload) >= 18:
                sid = payload[17]
                loaded = self.station_loaded[sid] if 0 <= sid < self.stations else False
                resp = P.pack_read_station_status_return(self.guid, sid, loaded)
                return resp, f"ReadStationStatus sid={sid} -> {loaded}"
            return None, "ReadStationStatus (short)"

        if op == P.FirmwareCtrl:
            # cmd(1) GUID(16) sub(1)
            if len(payload) >= 18:
                sub = payload[17]
                if sub == P.FW_CTRL_DISARM_AUTOBOOT:
                    self.bl_armed = 0
                    return ("raw", self._ver_json()), "FW_CTRL_DISARM_AUTOBOOT -> ver"
                if sub == P.FW_CTRL_RESTART:
                    return ("raw", self._ver_json()), "FW_CTRL_RESTART -> ver"
                if sub == P.FW_CTRL_IDENTIFY:
                    return ("raw", self._ver_json()), "FW_CTRL_IDENTIFY -> ver"
                if sub == P.FW_CTRL_REQUEST_UPDATE:
                    nak = P.pack_fw_app_running_nak(self.guid, P.FirmwareCtrl, sub)
                    return nak, "FW_CTRL_REQUEST_UPDATE -> APP_RUNNING_NAK"
                return None, f"FirmwareCtrl sub=0x{sub:02X} ignored"
            return None, "FirmwareCtrl (short)"

        if op in (P.PageRequest, P.PageData):
            nak = P.pack_fw_app_running_nak(self.guid, op, 0)
            return nak, f"{P.opcode_name(op)} -> APP_RUNNING_NAK"

        if op == P.SendConfigurationRequest:
            cfg = {
                "uuid": self.guid_str(),
                "sent": "db",
                "record": "cfg",
                "data": {"stations": self.stations},
            }
            return ("raw", (json.dumps(cfg, separators=(",", ":")) + "\r\n").encode("ascii")), \
                   "SendConfigurationRequest -> cfg JSON"

        return None, f"unhandled op=0x{op:02X}"

    # ----- JSON dispatch --------------------------------------------------

    def handle_json(self, obj: dict) -> tuple[Optional[bytes], str]:
        """Handle a JSON request. UUID match has already been resolved by SimPort.

        Returns (raw_bytes_to_send_or_None, summary).
        """
        cmd = obj.get("cmd")
        record = obj.get("record")

        if cmd is None and record == "ver":
            return self._ver_json(), "json record:ver -> ver"

        if cmd == "load":
            if record == "ver":
                return self._ver_json(), "json load ver -> ver"
            if record == "*" or record is None:
                return self._reply_list("*"), "json load * -> list"
            return self._reply_load_one(record), f"json load {record}"

        if cmd == "save":
            if not isinstance(record, str) or not record:
                return self._reply_error("", "E_NAME"), "json save -> E_NAME (no record)"
            data = obj.get("data")
            crc = self._crc16(json.dumps(data, separators=(",", ":")).encode("utf-8"))
            self.records[record] = {"data": data, "crc": crc}
            return self._reply_list(record, "OK"), f"json save {record} -> OK"

        if cmd == "delete":
            if not isinstance(record, str) or not record:
                return self._reply_error("", "E_NAME"), "json delete -> E_NAME (no record)"
            existed = self.records.pop(record, None) is not None
            result = "OK" if existed else "E_NOREC"
            return self._reply_list(record, result), f"json delete {record} -> {result}"

        if cmd == "reboot":
            return self._ver_json(), "json reboot -> ver"

        return None, f"json unhandled cmd={cmd} record={record}"

    # ----- JSON response builders ----------------------------------------

    def _wrap(self, payload: dict) -> bytes:
        return (json.dumps(payload, separators=(",", ":")) + "\r\n").encode("utf-8")

    def _list_all(self) -> dict:
        return {name: {"crc": rec["crc"]} for name, rec in self.records.items()}

    def _reply_list(self, record_field: str, result: str = "OK") -> bytes:
        return self._wrap({
            "uuid": self.guid_str(),
            "sent": "db",
            "record": record_field,
            "data": self._list_all(),
            "result": result,
        })

    def _reply_load_one(self, name: str) -> bytes:
        meta = self.records.get(name)
        if meta is None:
            return self._reply_error(name, "E_NOREC")
        return self._wrap({
            "uuid": self.guid_str(),
            "sent": "db",
            "record": name,
            "data": meta["data"],
            "crc": meta["crc"],
            "result": "OK",
        })

    def _reply_error(self, record_field: str, err: str) -> bytes:
        return self._wrap({
            "uuid": self.guid_str(),
            "sent": "db",
            "record": record_field,
            "result": err,
        })
