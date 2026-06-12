"""VirtualTray — one virtual InoAuto.Flex tray.

Owns its GUID, station count, and (rev-1: in-memory only) LED + sensor state.
Exposes `handle_binary(payload)` and `handle_json(obj)` returning the bytes
to send back on the wire (or `None` for silent commands).

Rev-1 scope: protocol responses only. No unsolicited sensor activity, no
LED rendering — those are flagged TODO for rev 2.
"""
from __future__ import annotations

import json
import uuid as _uuid
from typing import Optional

import protocol as P
from records import RecordStore

# Mirrors firmware's ver[] in main.c (YYMMDD.patch). Trailing 'v' marks this
# build as the virtual-rack simulator so the host can tell sim from silicon.
APP_VERSION = "260424.11v"
SUPPORT_FLAGS = ["db", "json", "bootloader"]


class VirtualTray:
    def __init__(self, guid: bytes, *, index: int, stations: int = 80) -> None:
        assert len(guid) == P.GUID_LEN
        self.guid = guid
        self.index = index
        self.stations = stations
        self.station_loaded = [False] * stations
        # LED state per station: dict with red/green/blink/duration/rate.
        self.led_state: list[dict] = [{} for _ in range(stations)]
        self.bl_armed = 0  # parity even by default
        self.records = RecordStore(self.guid)

    # ----- helpers --------------------------------------------------------

    def guid_str(self) -> str:
        # Microsoft-style GUID: first three fields are little-endian over the
        # raw byte storage, last two are big-endian. Dashes included.
        # e.g. raw 21 22 a4 cf d6 9d 11 fc 10 15 b3 16 3a fe b0 f7
        #   -> "cfa42221-9dd6-fc11-1015-b3163afeb0f7"
        return str(_uuid.UUID(bytes_le=self.guid))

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

    def handle_binary(self, payload: bytes) -> tuple[Optional[bytes], str]:
        """Return (response_payload_or_framed_or_None, summary_for_log).

        For frames that already include their own framing (JSON ver line, raw
        startup), the response bytes are returned ready-to-send. For frames
        that are pure packet payloads, the rack will wrap them in
        ``framing.encode_binary`` before writing.

        To distinguish, this method returns a tuple where the first element is
        either ``None``, a ``bytes`` payload (rack wraps), or a special
        ``("raw", bytes)`` tuple (rack writes verbatim). We keep it simple by
        always returning the unframed payload; the JSON path uses a separate
        method.
        """
        if not payload:
            return None, "empty"

        op = payload[0]

        if op == P.VerRequest:
            # 'v' query — reply with the JSON ver line (raw, not framed).
            return ("raw", self._ver_json()), f"VerRequest -> ver JSON"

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
                    # No BL in the simulator; NAK so the host sees something.
                    nak = P.pack_fw_app_running_nak(self.guid, P.FirmwareCtrl, sub)
                    return nak, "FW_CTRL_REQUEST_UPDATE -> APP_RUNNING_NAK"
                return None, f"FirmwareCtrl sub=0x{sub:02X} ignored"
            return None, "FirmwareCtrl (short)"

        if op in (P.PageRequest, P.PageData):
            # BL-only opcodes addressed to the app -> NAK.
            nak = P.pack_fw_app_running_nak(self.guid, op, 0)
            return nak, f"{P.opcode_name(op)} -> APP_RUNNING_NAK"

        if op == P.SendConfigurationRequest:
            # Stub JSON config response.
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
        """Handle a JSON request. UUID match has already been resolved by Rack.

        Returns (raw_bytes_to_send_or_None, summary).
        """
        cmd = obj.get("cmd")
        record = obj.get("record")

        # Direct ver query (no cmd).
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
            result = self.records.save(record, data)
            # Firmware: save reply is always the full list (with the result string).
            return self._reply_list(record, result), f"json save {record} -> {result}"

        if cmd == "delete":
            if not isinstance(record, str) or not record:
                return self._reply_error("", "E_NAME"), "json delete -> E_NAME (no record)"
            result = self.records.delete(record)
            return self._reply_list(record, result), f"json delete {record} -> {result}"

        if cmd == "reboot":
            return self._ver_json(), "json reboot -> ver"

        return None, f"json unhandled cmd={cmd} record={record}"

    # ----- JSON response builders ----------------------------------------

    def _wrap(self, payload: dict) -> bytes:
        return (json.dumps(payload, separators=(",", ":")) + "\r\n").encode("utf-8")

    def _reply_list(self, record_field: str, result: str = "OK") -> bytes:
        return self._wrap({
            "uuid": self.guid_str(),
            "sent": "db",
            "record": record_field,
            "data": self.records.list_all(),
            "result": result,
        })

    def _reply_load_one(self, name: str) -> bytes:
        meta = self.records.load(name)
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
