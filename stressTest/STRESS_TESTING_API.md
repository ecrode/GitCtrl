# Stress-testing the InoHub via the HTTP API (agent guide)

This guide teaches an automated agent how to drive `stressTest` against a real
**InoHub** over its HTTP API — no browser needed. The InoHub is the device under
test (DUT). `stressTest` connects to its three UARTs and acts as **master on
uplink** + **simulated devices on aux & downlink**, then verifies that every
GUID-addressed packet the hub routes lands on the correct port and monitors the
hub's RAM via the firmware `ram.debug` telemetry.

Base URL: `http://127.0.0.1:8000` (start the server with `python server.py`).

---

## Mental model

- **uplink** — `stressTest` is the master here: it sends inventory walks and
  addressed requests, and enables the firmware `ram.debug` RAM telemetry.
- **aux** / **downlink** — `stressTest` simulates the downstream devices here. It
  owns their GUIDs, so it knows the *expected* port for each GUID.
- A run = open the three ports → start the stress loop. The loop fires random
  addressed requests at `rate_hz` messages/second (fire-and-forget; replies are
  matched asynchronously by GUID). Each addressed frame the hub forwards is
  scored **routed-ok / misrouted / unrouted**. On start it sends `ram.debug` to
  the hub, which then pushes a 1 Hz `{"ram":{…}}` line; those drive the memory
  graph and RAM stats, and an auto-emitted `crash` status (after a reboot) sets
  `oom_count` / `panic_count`.

**Pass criteria for a healthy hub:** `routing_mismatch == 0`, `bad_crc == 0`,
`passthru_corrupt == 0`, `oom_count` and `panic_count` unchanged,
`routing_pass_rate == 100`, and `ram_int_free` not trending down over time (no
leak).

---

## Endpoint reference

All POST bodies are JSON. All state-changing endpoints return the full status
payload (see [Status payload](#status-payload)).

| Method & path | Body | Purpose |
|---|---|---|
| `GET /api/serial-ports` | — | List host serial devices (`{device, description, ...}`). |
| `GET /api/status` | — | Current ports/stress/stats snapshot. |
| `POST /api/port/open` | `{role, device, baud?, aux_devices?, downlink_devices?, stations?, seed?}` | Open one role. First open creates the session and fixes baud/device-counts. |
| `POST /api/port/close` | `{role}` | Close one role. Closing the last open port tears the session down (lets you change baud/counts). |
| `POST /api/probe` | `{action: "free" \| "inv"}` | Send `free?\n` or one inventory walk on uplink (uplink must be open). Use to identify which cable is which. |
| `POST /api/stress/start` | `{rate_hz?, kinds?}` | Start the stress loop (also enables `ram.debug`). Requires uplink open. |
| `POST /api/stress/rate` | `{rate_hz}` | Live-change messages/second (no restart). |
| `POST /api/stress/kinds` | `{kinds: [...]}` | Live-change which commands are fired. |
| `POST /api/stress/stop` | — | Stop the stress loop (ports stay open). |
| `WS /ws/log` | — | Live log entries (last 100 snapshot + stream). Optional; agents can poll status instead. |
| `GET /api/log/download` | — | Full server-side log ring (up to 5000, chronological) as a downloadable TSV file. |
| `WS /ws/telemetry` | — | Live `{type:"stats"}` (~1 Hz) and `{type:"mem"}` points. |

`role` ∈ `"uplink" | "aux" | "downlink"`. Errors return HTTP 400 with
`{"detail": "..."}`.

### Selecting which commands are tested

The stress loop fires a random pick from a set of **command kinds**. Restrict it
with `kinds` on `/api/stress/start`, or live via `/api/stress/kinds`. Omit (or
pass `null`/`[]`) to fire **all** of them.

| kind | Wire request | What it exercises |
|---|---|---|
| `inventory` | binary `0xE1 INVREQ` | Broadcast inventory walk (not GUID-addressed, so not routing-scored). |
| `passthrough` | binary `0x15` emitted on aux/downlink | 0x15 integrity packet; the hub forwards it to uplink where it is matched (see below). |
| `ver` | JSON `{"uuid":…, "record":"ver"}` | Addressed version query (routable). |
| `record-save` | JSON `{cmd:"save", record, data}` | Record write (random name/data). |
| `record-load` | JSON `{cmd:"load", record}` | Record read. |
| `record-delete` | JSON `{cmd:"delete", record}` | Record delete. |
| `read-status` | binary `0x81 ReadStationStatus` | Addressed binary read. |
| `write-status` | binary `0x82 WriteStationStatusR2` | Addressed binary write (LED). |

### Binary pass-through integrity (0x15)

`passthrough` is a normal command kind, so it shares the `rate_hz` budget. When
fired, a simulated aux/downlink tray emits a binary packet
`[0x15][index:2][random 10–20-byte payload]`; the hub forwards it to uplink,
where the master matches it by index and byte-compares the payload — catching
corruption or loss on the `aux/downlink → hub → uplink` path end-to-end.

To run **only** the 0x15 test, start with `{"kinds":["passthrough"]}` (open
aux and/or downlink first, since that is where the packets originate). Results
land in these stats:

| stat | meaning |
|---|---|
| `passthru_sent` | 0x15 packets emitted from aux/downlink |
| `passthru_ok` | arrived on uplink with the exact payload |
| `passthru_corrupt` | arrived but payload/index mismatched (logged with sent-vs-got hex) |
| `passthru_lost` | never arrived before `route_timeout_s` — CRC-dropped on the wire **or** the hub did not forward it |

A clean hub forwarding verbatim gives `passthru_corrupt == 0`. A high
`passthru_lost` means the frames are being dropped (line corruption → also shows
in `bad_crc`) or the hub does not relay this opcode upstream.

The valid list is always echoed in status as `available_kinds`; the active set is
`kinds`.

---

## Status payload

```json
{
  "ports": {"uplink": true, "aux": true, "downlink": true},
  "stress": true,
  "baud": 230400,
  "device_counts": {"aux": 4, "downlink": 4},
  "rate_hz": 100.0,
  "kinds": ["passthrough"],
  "available_kinds": ["inventory","passthrough","ver","record-save","record-load","record-delete","read-status","write-status"],
  "stats": {
    "requests_sent": 1234, "responses_ok": 1200,
    "routing_ok": 1234, "routing_mismatch": 0, "routing_unrouted": 0,
    "routing_pass_rate": 100.0, "bad_crc": 0,
    "passthru_sent": 240, "passthru_ok": 240, "passthru_corrupt": 0, "passthru_lost": 0,
    "ram_int_free": 210480, "ram_int_max": 196608, "ram_ext_free": 4153728, "ram_ext_max": 4128768,
    "oom_count": 33, "panic_count": 1,
    "crash_last": {"oom_count": 33, "panic_count": 1, "last": {"type": "panic", "task": "App_RUN", "reason": "IllegalInstruction", "pc": "0x40382858", "bt": ["0x40382855"]}},
    "free_last": 210480, "free_min": 205000,
    "port_util": {"uplink": {"tx": 12.3, "rx": 47.1}, "aux": {"tx": 8.0, "rx": 5.2}, "downlink": {"tx": 7.5, "rx": 4.9}},
    "req_per_sec": 99.8, "elapsed_s": 12.4, "running": true
  }
}
```

Key stats:
- `routing_ok / routing_mismatch / routing_unrouted` — addressed frames scored by
  landing port. `mismatch` = wrong port (a real routing bug). `unrouted` = no sim
  port saw it before `route_timeout_s` (often the hub hasn't discovered that GUID
  yet — expected briefly at the very start of a run).
- `routing_pass_rate` — `100 * ok / (ok+mismatch+unrouted)`.
- `bad_crc` — corrupted frames across all decoders. Non-zero ⇒ line/throughput
  problems.
- `ram_int_free` / `ram_int_max` — internal heap free / largest free block
  (fragmentation), from the firmware's 1 Hz `ram.debug` telemetry. **Internal
  heap is the OOM-relevant resource** — watch `ram_int_free` for a downward trend
  and `ram_int_max` for fragmentation (a large gap between them = fragmented).
- `ram_ext_free` / `ram_ext_max` — PSRAM free / largest free block.
- `oom_count` / `panic_count` — cumulative out-of-memory and panic (firmware
  crash, e.g. `IllegalInstruction`) reboot counts from the hub's `crash` status.
  `crash_last` holds the full last-crash object (type/task/reason/pc/bt) for the
  clipboard. **Any increase in either is a hard failure** — the log carries the
  faulting task + backtrace (symbolize panic `pc`/`bt` with `addr2line`).
- `free_last` / `free_min` — latest / lowest **internal free RAM** (mirrors
  `ram_int_free`); the memory graph plots this.
- `port_util` — per-port estimate of serial-line capacity used, as a running
  average (EMA): `bytes_per_sec × 10 ÷ baud × 100`, TX and RX separately (8N1 =
  10 bits/byte). Counts all traffic on the port. Use it to see how close a port
  is to saturation as you raise `rate_hz`.
- `req_per_sec` — actually achieved send rate.

---

## Recommended agent workflow

```bash
BASE=http://127.0.0.1:8000

# 1. Discover serial devices.
curl -s $BASE/api/serial-ports | jq .

# 2. Identify the uplink cable: open a candidate as uplink, probe free?, read the log.
curl -s -XPOST $BASE/api/port/open  -H 'content-type: application/json' \
     -d '{"role":"uplink","device":"/dev/cu.usbserial-XXXX"}'
curl -s -XPOST $BASE/api/probe -H 'content-type: application/json' -d '{"action":"free"}'
#   -> watch /ws/log (or just trust it); a "<Free: N>" line confirms the uplink cable.
#   If it is the wrong cable: curl -s -XPOST $BASE/api/port/close -d '{"role":"uplink"}' and try another.

# 3. Open aux and downlink (these simulate devices).
curl -s -XPOST $BASE/api/port/open -H 'content-type: application/json' \
     -d '{"role":"aux","device":"/dev/cu.usbserial-YYYY","aux_devices":4,"downlink_devices":4}'
curl -s -XPOST $BASE/api/port/open -H 'content-type: application/json' \
     -d '{"role":"downlink","device":"/dev/cu.usbserial-ZZZZ"}'

# 4. Start the stress test. Example: only addressed reads + version at 200 msg/s.
curl -s -XPOST $BASE/api/stress/start -H 'content-type: application/json' \
     -d '{"rate_hz":200,"kinds":["ver","read-status"]}' | jq .

# 5. Poll status and check pass criteria.
curl -s $BASE/api/status | jq '.stats | {req_per_sec, routing_ok, routing_mismatch, routing_unrouted, routing_pass_rate, bad_crc, free_last, free_min}'

# 6. (optional) tune live — no restart.
curl -s -XPOST $BASE/api/stress/rate  -H 'content-type: application/json' -d '{"rate_hz":500}'
curl -s -XPOST $BASE/api/stress/kinds -H 'content-type: application/json' -d '{"kinds":["record-save","record-load","record-delete"]}'

# 7. Stop and close.
curl -s -XPOST $BASE/api/stress/stop
for r in uplink aux downlink; do curl -s -XPOST $BASE/api/port/close -H 'content-type: application/json' -d "{\"role\":\"$r\"}"; done
```

### Programmatic pass/fail (let the agent decide)

`oom_count` / `panic_count` are **cumulative** (lifetime totals, e.g. 33), so
capture them as a baseline right after starting and assert they did **not
increase** during the window:

```bash
B=$(curl -s $BASE/api/status | jq '{oom:.stats.oom_count, panic:.stats.panic_count}')
sleep 30
S=$(curl -s $BASE/api/status | jq .stats)
echo "$S" | jq -e --argjson b "$B" \
  '.routing_mismatch==0 and .bad_crc==0 and .passthru_corrupt==0 and .routing_pass_rate>=99.5
   and .oom_count==$b.oom and .panic_count==$b.panic' >/dev/null \
  && echo "PASS" || echo "FAIL: $S"
```

For a leak check, sample `ram_int_free` (internal heap) at the start and end of a
long run and compare (`ram_int_max` also flags fragmentation; a rise in
`oom_count`/`panic_count` is the definitive crash signal):

```bash
START=$(curl -s $BASE/api/status | jq '.stats.ram_int_free'); sleep 300
END=$(curl -s $BASE/api/status   | jq '.stats.ram_int_free')
echo "int_free start=$START end=$END  (a steady decline suggests a leak)"
```

---

## Gotchas

- **Open uplink before `/api/stress/start`** — otherwise it returns 400.
- **Open aux *and* downlink before starting**, or addressed requests have nowhere
  to be routed and score as `routing_unrouted`. (The server logs a warning if you
  start without them.)
- A brief burst of `routing_unrouted` at the very start is normal: the hub needs
  one inventory walk to learn the GUID→port map before addressed routing works.
  Let it run a few seconds; `pass_rate` should climb to 100.
- **RAM telemetry needs the *designated* uplink.** `start` sends `ram.debug`, and
  the firmware pushes the 1 Hz `ram` lines to the hub's **designated uplink**. If
  that isn't the port stressTest is connected to, no `ram` lines arrive and the
  RAM stats / graph stay at 0. If `ram_int_free` stays 0 a few seconds after
  start, you're not on the designated uplink (the `free?` probe still works for
  cable identification). `ram.debug` auto-expires after 24 h in firmware; `stop`
  turns it off.
- **A rise in `oom_count` or `panic_count` is the headline failure.** The hub ran
  out of memory (OOM) or hit a firmware fault (panic, e.g. `IllegalInstruction`)
  and rebooted during the run; the log line + `stats.crash_last` carry the
  faulting task, reason, `pc` and backtrace (symbolize panic `pc`/`bt` with
  `xtensa-esp32s3-elf-addr2line`). The UI shows a **last crash** row with a
  **copy** button for the full crash JSON. (Counts are cumulative — compare to a
  baseline taken at start.)
- **A run auto-stops on a startup handshake.** Any `DLE,ETX,ETX` startup frame on
  a port means the hub (re)booted, so the stress loop stops itself (ports stay
  open, so the follow-up `crash` status is still captured → `oom_count` /
  `panic_count`). A poll after the run will show `stress=false`; compare the crash
  counts to your baseline to see whether — and how — the hub crashed.
- **baud / device counts are fixed once any port is open.** To change them, close
  all ports (which tears down the session), then reopen.
- The same physical device can't be opened in two roles (returns 400).
- If a port won't open with `could not open port … Resource busy`, something else
  holds it — commonly an ESP-IDF serial monitor (`idf.py monitor`) on the USB
  console. Close that first.
- The run uses a seeded RNG (`seed`, default 1) so a given config replays the same
  request sequence.
