# stressTest — InoHub routing & memory stress tester

A host-side stress tester for the **InoHub** ESP32 firmware. It connects to the
hub's three UARTs and:

- acts as **master on uplink** — rapidly fires inventory walks plus random
  addressed **version / record / station-status** requests (and a 0x15
  pass-through integrity check);
- **simulates the downstream devices on aux and downlink** (reusing the
  `virtualRacks` tray protocol) so the hub discovers them via inventory;
- **verifies every addressed packet is routed to the correct port** (aux vs
  downlink) by comparing where each frame lands against the port that owns the
  target GUID;
- **monitors RAM** via the firmware `ram.debug` 1 Hz telemetry — plots internal
  free heap, tracks PSRAM + fragmentation, and flags **crashes** (OOM + panic
  counts with the last-crash backtrace).

Built on the same stack as `../virtualRacks`: FastAPI + pyserial-asyncio +
WebSocket, with a browser UI (Chart.js, vendored — works offline).

## Install & run

```bash
pip install -r requirements.txt
python server.py            # http://127.0.0.1:8000
```

## Hardware setup

Wire the PC to the InoHub's **three UARTs** with three USB-serial adapters — one
each to the hub's **uplink**, **aux**, and **downlink** ports. The InoHub itself
is the device under test; stressTest drives it from the outside.

Open the page, pick the **distinct** serial port for each of uplink / aux /
downlink, set the baud (230400 for InoHub) and device counts, then **Start**.
Watch:

- **Stats** — `routed ok` climbing, `misrouted` and `bad CRC` staying at 0,
  `pass-rate %` at 100.
- **Internal free RAM graph** — a new point each second from `ram.debug`; watch
  for a downward trend (a leak) and any `OOM reboots`.
- **Log** — INVREQ → `ReturnAddressBroadcast` replies, addressed requests,
  `ram.debug` telemetry, and any `crash` recovery status (OOM / panic).

If `routed ok` stays at 0, the hub has not learned the simulated devices yet —
check that aux/downlink are wired to the right ports and that inventory replies
appear in the log.

## Tests

`python test_units.py` runs hub-free checks (wire framing round-trip, the
simulated-device protocol replies, the routing-scoring state machine, and the
memory series). No hardware required.

## Layout

| File | Purpose |
|------|---------|
| `framing.py` / `protocol.py` | STX/ETX/DLE framing + opcodes (copied from virtualRacks) |
| `device.py` | `SimDevice` — simulated tray (in-memory records) |
| `sim_port.py` | `SimPort` — aux/downlink bus + routing-observe hook |
| `uplink.py` | `UplinkMaster` — request senders + reply / `ram.debug` / OOM reader |
| `controller.py` | `StressController` — GUID map, stress/inventory/memory tasks, scoring |
| `telemetry.py` | `LogRing` + `TelemetryHub` (stats + memory series) |
| `server.py` | FastAPI app (REST + `/ws/log` + `/ws/telemetry`) |
| `web/` | UI: port pickers, stats, Chart.js memory graph, live log |
| `test_units.py` | Hub-free unit checks (framing, device protocol, scoring) |
