# hardware-python — Virtual Racks & InoHub Stress Test

Two sibling Python projects for bench-testing the **InoHub** (ESP32) and the
InoAuto.Flex tray bus. Both share the same wire protocol — STX/ETX/DLE framing
with a two's-complement CRC — and the same web stack (FastAPI + pyserial-asyncio
+ a vanilla-JS browser UI).

| Project | What it is |
|---------|------------|
| [`virtualRacks/`](virtualRacks/) | Simulates InoAuto.Flex **tray devices** on a serial bus — answers inventory, version, and record (DB) requests so a host/hub can be exercised without physical trays. |
| [`stressTest/`](stressTest/) | A host-side **stress tester for a real InoHub**. Acts as master on *uplink* + simulated devices on *aux* & *downlink*, rapidly drives inventory / version / record / station-status / 0x15 traffic, **verifies each addressed packet is routed to the correct port**, and monitors RAM + crashes (OOM / panic) via the firmware `ram.debug` telemetry. The InoHub is the device under test. |

`stressTest` reuses `virtualRacks`'s framing/protocol/device logic (copied in, so
it is self-contained).

> Also in this repo: [`gitCtrl/`](gitCtrl/) — an unrelated localhost web/daemon
> tool (FastAPI + SQLite + watchdog) for managing local git working directories:
> monitor out-of-sync state, push to origin / new branches, and sync to the
> latest remote branches. Runs as a macOS launchd service. See its
> [README](gitCtrl/README.md).

## Quick start

Each project is a standalone FastAPI app. Python 3.9+.

```bash
# Tray simulator
cd virtualRacks && pip install -r requirements.txt && python server.py
#   → http://127.0.0.1:8000   (add COM ports in the UI)

# InoHub stress tester
cd stressTest && pip install -r requirements.txt && python server.py
#   → http://127.0.0.1:8000   (pick the uplink/aux/downlink serial ports, Start)
```

## Docs

- [`stressTest/README.md`](stressTest/README.md) — wiring, UI walkthrough, layout.
- [`stressTest/STRESS_TESTING_API.md`](stressTest/STRESS_TESTING_API.md) — drive the
  stress test programmatically over HTTP (for agents / CI).
- [`virtualRacks/README.md`](virtualRacks/README.md) — tray-simulator usage.

## Hub-free tests

```bash
cd stressTest && python test_units.py    # framing, device protocol, routing scoring, RAM/crash, startup debounce
```

## Notes

- No hardware is required for the unit tests; the stress test itself needs a real
  InoHub on three USB-serial adapters (uplink / aux / downlink, 230400 baud).
- Runtime state (`virtualRacks/state/`) and virtualenvs are gitignored.
