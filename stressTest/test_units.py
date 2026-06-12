"""Hub-free unit checks for stressTest.

These do not open serial ports or simulate the InoHub (the real hub is the
device under test). They verify the pieces stressTest owns: wire framing, the
simulated-device protocol replies, and the routing-scoring state machine.

Run:  python test_units.py
"""
from __future__ import annotations

import protocol as P
from framing import Decoder, FrameType, encode_binary
from device import SimDevice
from telemetry import LogRing, TelemetryHub
from controller import StressSession, StressConfig, resolve_kinds, REQUEST_KINDS, util_pct


def test_framing_roundtrip() -> None:
    guid = bytes(range(16))
    payloads = [
        P.pack_inventory_request(0),
        P.pack_ver_request(),
        P.pack_read_station_status(guid, 5),
        P.pack_write_station_status(guid, 5, 0xA3),
        P.pack_return_address(7, guid, 80),
    ]
    for payload in payloads:
        d = Decoder()
        frames = list(d.feed(encode_binary(payload)))
        assert frames == [(FrameType.BINARY, payload)], frames
        assert d.bad_crc == 0
    print("framing round-trip OK")


def test_startup_not_confused_with_crc_etx() -> None:
    # A payload summing to 0xFD makes CRC = (-0xFD)&0xFF = 0x03 (ETX), so the
    # frame tail on the wire is `02 02 FD 10 03 03` — the `10 03 03` looks like
    # the DLE,ETX,ETX startup handshake. The decoder must NOT emit STARTUP here.
    wire = encode_binary(b"\xfd")
    assert wire == bytes([0x02, 0x02, 0xFD, 0x10, 0x03, 0x03]), wire.hex()
    d = Decoder()
    frames = list(d.feed(wire))
    assert frames == [(FrameType.BINARY, b"\xfd")], frames  # exactly one BINARY, no STARTUP
    assert d.bad_crc == 0
    # A genuine handshake on an idle line is still detected.
    d2 = Decoder()
    assert list(d2.feed(bytes([0x10, 0x03, 0x03]))) == [(FrameType.STARTUP, bytes([0x10, 0x03, 0x03]))]
    print("startup vs CRC==ETX OK")


def test_device_protocol() -> None:
    guid = bytes(range(16))
    dev = SimDevice(guid, index=0)
    # ver via binary 'v'
    res, _ = dev.handle_binary(P.pack_ver_request())
    assert res[0] == "raw" and b'"record":"ver"' in res[1]
    # record save then load
    _, s = dev.handle_json({"uuid": dev.guid_str(), "cmd": "save", "record": "r1", "data": {"v": 1}})
    assert "OK" in s
    out, _ = dev.handle_json({"uuid": dev.guid_str(), "cmd": "load", "record": "r1"})
    assert b'"v":1' in out
    # load missing -> E_NOREC
    out, _ = dev.handle_json({"uuid": dev.guid_str(), "cmd": "load", "record": "nope"})
    assert b"E_NOREC" in out
    print("device protocol OK")


def test_routing_scoring() -> None:
    cfg = StressConfig(aux_devices=2, downlink_devices=2, seed=1)
    ctrl = StressSession(cfg, LogRing(), TelemetryHub())  # __init__ opens nothing
    aux_guid = next(g for g, p in ctrl.expected_port.items() if p == "aux")
    dn_guid = next(g for g, p in ctrl.expected_port.items() if p == "downlink")

    # Correct routing: register then observe on the expected port.
    ctrl._register(aux_guid)
    ctrl.observe_routing(aux_guid, "aux")
    assert ctrl.hub.stats.routing_ok == 1
    assert ctrl.hub.stats.routing_mismatch == 0

    # Misroute: register aux GUID but it lands on downlink.
    ctrl._register(aux_guid)
    ctrl.observe_routing(aux_guid, "downlink")
    assert ctrl.hub.stats.routing_mismatch == 1

    # Observe with no pending request is ignored (no counter change).
    before = (ctrl.hub.stats.routing_ok, ctrl.hub.stats.routing_mismatch)
    ctrl.observe_routing(dn_guid, "aux")
    assert (ctrl.hub.stats.routing_ok, ctrl.hub.stats.routing_mismatch) == before

    # Unrouted: a pending expectation that is never observed and times out.
    ctrl.cfg.route_timeout_s = -1.0  # immediately expired
    ctrl._register(dn_guid)
    import asyncio
    async def _sweep_once():
        import time
        now = time.time()
        for guid, q in ctrl._pending.items():
            while q and q[0].deadline <= now:
                q.popleft()
                ctrl.hub.stats.routing_unrouted += 1
    asyncio.run(_sweep_once())
    assert ctrl.hub.stats.routing_unrouted == 1
    print("routing scoring OK")


def test_session_state() -> None:
    import asyncio
    sess = StressSession(StressConfig(aux_devices=2, downlink_devices=2), LogRing(), TelemetryHub())
    st = sess.status()
    assert st["ports"] == {"uplink": False, "aux": False, "downlink": False}
    assert st["stress"] is False and st["device_counts"] == {"aux": 2, "downlink": 2}
    assert not sess.any_open()
    # start_stress with no uplink open must be rejected.
    try:
        asyncio.run(sess.start_stress())
        assert False, "expected ValueError (uplink not open)"
    except ValueError:
        pass
    # probe with no uplink must be rejected.
    try:
        asyncio.run(sess.probe("free"))
        assert False, "expected ValueError (uplink not open)"
    except ValueError:
        pass
    print("session state OK")


def test_command_selection() -> None:
    assert resolve_kinds(None) == list(REQUEST_KINDS)
    assert resolve_kinds([]) == list(REQUEST_KINDS)
    # subset preserves canonical order, de-dups
    assert resolve_kinds(["read-status", "ver", "ver"]) == ["ver", "read-status"]
    try:
        resolve_kinds(["bogus"])
        assert False, "expected ValueError on unknown command"
    except ValueError:
        pass
    # session honors configured kinds and set_kinds()
    sess = StressSession(StressConfig(kinds=["ver", "read-status"]), LogRing(), TelemetryHub())
    assert sess.active_kinds == ["ver", "read-status"]
    sess.set_kinds(["record-save"])
    assert sess.active_kinds == ["record-save"]
    print("command selection OK")


def test_passthrough() -> None:
    import time as _t
    from controller import _PassPending
    # pack/parse round-trip
    payload = b"abc1234567"
    idx, got = P.parse_passthrough(P.pack_passthrough(0x1234, payload))
    assert idx == 0x1234 and got == payload
    assert P.parse_passthrough(b"\x99\x00\x00") is None  # not a 0x15 frame

    sess = StressSession(StressConfig(), LogRing(), TelemetryHub())
    # intact: same payload under the registered index
    sess._passthru[1] = _PassPending("aux", payload, _t.time() + 5)
    sess.observe_passthrough(1, payload)
    assert sess.hub.stats.passthru_ok == 1 and sess.hub.stats.passthru_corrupt == 0
    # corrupt: payload differs
    sess._passthru[2] = _PassPending("downlink", payload, _t.time() + 5)
    sess.observe_passthrough(2, b"XXXcorrupt9")
    assert sess.hub.stats.passthru_corrupt == 1
    # unexpected/late index -> counted corrupt
    sess.observe_passthrough(999, payload)
    assert sess.hub.stats.passthru_corrupt == 2
    print("passthrough OK")


def test_inventory_kind() -> None:
    assert "inventory" in REQUEST_KINDS
    assert resolve_kinds(["inventory", "read-status"]) == ["inventory", "read-status"]
    print("inventory kind OK")


def test_passthrough_kind() -> None:
    # 0x15 is now a selectable command so a run can fire only pass-through.
    assert "passthrough" in REQUEST_KINDS
    assert resolve_kinds(["passthrough"]) == ["passthrough"]
    sess = StressSession(StressConfig(kinds=["passthrough"]), LogRing(), TelemetryHub())
    assert sess.active_kinds == ["passthrough"]
    assert hasattr(sess, "_emit_passthrough") and not hasattr(sess, "_passthru_task")
    print("passthrough kind OK")


def test_port_utilization() -> None:
    # 8N1 = 10 bits/byte; 230400 baud -> 23040 bytes/s == 100%.
    assert util_pct(23040, 230400) == 100.0
    assert util_pct(11520, 230400) == 50.0
    assert util_pct(0, 230400) == 0.0
    assert util_pct(1000, 0) == 0.0  # guard divide-by-zero
    print("port utilization OK")


def test_memory_series() -> None:
    hub = TelemetryHub()
    hub.reset()
    for v in (1000, 900, 950):
        hub.add_memory(v)
    assert len(hub.mem) == 3
    assert hub.stats.free_last == 950
    assert hub.stats.free_min == 900
    print("memory series OK")


def test_ram_debug_and_oom() -> None:
    sess = StressSession(StressConfig(), LogRing(), TelemetryHub())
    sess.hub.reset()
    # ram.debug telemetry -> stats + graph fed from int_free.
    sess.observe_ram({"int_free": 210480, "int_max": 196608,
                      "ext_free": 4153728, "ext_max": 4128768})
    s = sess.hub.stats
    assert s.ram_int_free == 210480 and s.ram_int_max == 196608
    assert s.ram_ext_free == 4153728 and s.ram_ext_max == 4128768
    assert s.free_last == 210480 and len(sess.hub.mem) == 1  # graph point from int_free
    # Crash status (real firmware shape) -> oom + panic counts + last detail.
    crash = {"oom_count": 33, "panic_count": 1,
             "last": {"type": "panic", "task": "App_RUN", "reason": "IllegalInstruction",
                      "pc": "0x40382858", "bt": ["0x40382855", "0x40382821"]}}
    sess.observe_crash(crash)
    assert sess.hub.stats.oom_count == 33
    assert sess.hub.stats.panic_count == 1
    assert sess.hub.stats.crash_last == crash  # full object surfaced for clipboard
    print("ram.debug + crash OK")


def test_startup_debounce() -> None:
    import asyncio

    # 3 startups within 100 ms while running -> stop.
    async def _burst():
        sess = StressSession(StressConfig(), LogRing(), TelemetryHub())
        sess._stress_running = True
        sess.note_startup("uplink", now=1000.00)
        sess.note_startup("aux", now=1000.02)
        assert sess._stress_running is True            # only 2 so far
        sess.note_startup("downlink", now=1000.05)     # 3rd within 100 ms -> stop
        await asyncio.sleep(0.05)
        assert sess._stress_running is False
    asyncio.run(_burst())

    # A single startup, and 3 spread > 100 ms apart -> run keeps going.
    sess2 = StressSession(StressConfig(), LogRing(), TelemetryHub())
    sess2._stress_running = True
    sess2.note_startup("uplink", now=2000.00)
    assert sess2._stress_running is True
    sess2.note_startup("aux", now=2000.30)
    sess2.note_startup("downlink", now=2000.65)        # window pruned each time -> never 3
    assert sess2._stress_running is True
    print("startup debounce OK")


if __name__ == "__main__":
    test_framing_roundtrip()
    test_startup_not_confused_with_crc_etx()
    test_device_protocol()
    test_routing_scoring()
    test_session_state()
    test_command_selection()
    test_passthrough()
    test_inventory_kind()
    test_passthrough_kind()
    test_port_utilization()
    test_memory_series()
    test_ram_debug_and_oom()
    test_startup_debounce()
    print("\nALL UNIT TESTS PASSED")
