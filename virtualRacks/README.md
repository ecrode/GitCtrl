# Virtual Racks

Host-side Python simulator that pretends to be N InoAuto.Flex tray devices
over real serial ports. One COM port = one "rack" carrying a configurable
number of virtual trays (default 22), each with a random persistent GUID.

Each tray speaks both the binary protocol (STX/ETX/DLE framing with 8-bit
two's-complement checksum) and the JSON protocol exactly as real firmware
does, so `sandbox/core.html`, `tools/updateflex.py`, etc. can't tell them
apart on the wire.

## Quick start

```bash
pip install -r requirements.txt
python server.py            # → http://127.0.0.1:8000
```

Add a COM port from the UI (e.g. `COM5` on Windows, `/dev/ttys005` on macOS
when paired through `socat`). The simulator will:

1. Generate a random GUID per tray and persist them under `state/<port>.json`.
2. Emit the 3× DLE/ETX/ETX startup handshake on the port.
3. Wait for inventory probes (`0xE1`), version queries (`'v'` or JSON
   `record:"ver"`), LED writes (`0x82`), GUID assignments, FirmwareCtrl, etc.
4. Stream every RX/TX/error to the web UI over a WebSocket, keeping the
   last 5,000 entries.

Click **Clear GUIDs** on a port card to regenerate its random GUIDs.

## Protocol coverage (rev 1)

| Opcode | Behavior |
|--------|----------|
| 0xE1 RequestInventoryBoardAddresses | All trays reply with 0xF1 ReturnAddressBroadcast |
| 0x76 VerRequest (`'v'`) | JSON `record:"ver"` line |
| 0x82 WriteStationStatusR2 | Update in-memory LED state, no reply |
| 0xE2 ResetAllLEDs | Clear LED state, no reply |
| 0x81 ReadStationStatus | Reply with 0x88 ReadStationStatusReturn |
| 0xFC FirmwareCtrl | Sub-dispatch: RESTART/IDENTIFY/DISARM_AUTOBOOT → ver; REQUEST_UPDATE → APP_RUNNING_NAK |
| 0x5A/0x5B PageRequest/PageData | APP_RUNNING_NAK |
| 0xC1 SendConfigurationRequest | Stub JSON cfg response |
| 0xFF/0xF3 AssignGUID / AssignTrayGUID | Ignored (trays already provisioned) |
| JSON `record:"ver"`, `cmd:"load"/"save"/"reboot"/…` | JSON responses |

**Out of scope (rev 2+):** random sensor activation that emits 0x89
`ChangeStatusReturn` frames; live LED visualization in the UI;
firmware-update emulation past the NAK.

## Files

- `server.py` — FastAPI app, REST + `/ws/log`
- `rack.py` — Per-port runner: serial I/O, frame routing, GUID lookup
- `tray.py` — `VirtualTray`: opcode handlers
- `framing.py` — STX/ETX/DLE encoder + decoder state machine
- `protocol.py` — Opcode constants, packed-struct helpers
- `persistence.py` — `state/<port>.json` load/save/clear
- `log_ring.py` — Bounded 5k deque + WebSocket fan-out
- `web/index.html` + `web/app.js` — UI
