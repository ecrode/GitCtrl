"""FastAPI server — UI + REST + WebSocket fan-out for the InoHub stress tester.

Ports are opened/closed independently by role; the stress run is started/stopped
separately on top of the open ports. The real InoHub is the device under test.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from telemetry import LogRing, TelemetryHub
from controller import StressSession, StressConfig, ROLES, REQUEST_KINDS

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"

app = FastAPI(title="InoHub Stress Test")

log_ring = LogRing()
hub = TelemetryHub()
session: Optional[StressSession] = None
_lock = asyncio.Lock()


class OpenRequest(BaseModel):
    role: str
    device: str
    baud: int = 230400
    aux_devices: int = 4
    downlink_devices: int = 4
    stations: int = 80
    seed: int = 1


class CloseRequest(BaseModel):
    role: str


class StressStartRequest(BaseModel):
    rate_hz: float = 100.0
    kinds: Optional[List[str]] = None  # subset of available command kinds; None = all


class RateRequest(BaseModel):
    rate_hz: float


class KindsRequest(BaseModel):
    kinds: List[str]


class ProbeRequest(BaseModel):
    action: str  # "free" | "inv"


def _status_payload() -> dict:
    if session is not None:
        s = session.status()
    else:
        s = {
            "ports": {r: False for r in ROLES},
            "stress": False,
            "baud": 230400,
            "device_counts": {"aux": 4, "downlink": 4},
            "rate_hz": 100.0,
            "kinds": list(REQUEST_KINDS),
            "available_kinds": list(REQUEST_KINDS),
        }
    s["stats"] = hub.stats.as_dict()
    return s


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/api/serial-ports")
async def list_serial_ports() -> dict:
    from serial.tools import list_ports as lp
    devices = []
    for p in lp.comports():
        devices.append({
            "device": p.device,
            "description": p.description or "",
            "hwid": p.hwid or "",
            "manufacturer": p.manufacturer or "",
        })
    devices.sort(key=lambda d: d["device"])
    return {"devices": devices}


@app.get("/api/status")
async def status() -> dict:
    return _status_payload()


@app.post("/api/port/open")
async def port_open(req: OpenRequest) -> dict:
    global session
    if req.role not in ROLES:
        raise HTTPException(status_code=400, detail=f"unknown role {req.role!r}")
    async with _lock:
        if session is None:
            cfg = StressConfig(baud=req.baud, aux_devices=req.aux_devices,
                               downlink_devices=req.downlink_devices,
                               stations=req.stations, seed=req.seed)
            session = StressSession(cfg, log_ring, hub)
        # Guard against the same device on two roles.
        for r, dev in session.device_path.items():
            if dev == req.device and session.status()["ports"][r] and r != req.role:
                raise HTTPException(status_code=400, detail=f"{req.device} already open as {r}")
        try:
            await session.open_role(req.role, req.device)
        except Exception as e:
            if not session.any_open():
                session = None
            raise HTTPException(status_code=400, detail=f"open {req.role} failed: {e}")
    return _status_payload()


@app.post("/api/port/close")
async def port_close(req: CloseRequest) -> dict:
    global session
    if req.role not in ROLES:
        raise HTTPException(status_code=400, detail=f"unknown role {req.role!r}")
    async with _lock:
        if session is None:
            return _status_payload()
        await session.close_role(req.role)
        if not session.any_open():
            session = None
    return _status_payload()


@app.post("/api/stress/start")
async def stress_start(req: StressStartRequest) -> dict:
    async with _lock:
        if session is None:
            raise HTTPException(status_code=400, detail="no ports open")
        try:
            await session.start_stress(req.rate_hz, req.kinds)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return _status_payload()


@app.post("/api/stress/rate")
async def stress_rate(req: RateRequest) -> dict:
    if session is None:
        raise HTTPException(status_code=400, detail="no session")
    try:
        session.set_rate(req.rate_hz)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _status_payload()


@app.post("/api/stress/kinds")
async def stress_kinds(req: KindsRequest) -> dict:
    if session is None:
        raise HTTPException(status_code=400, detail="no session")
    try:
        session.set_kinds(req.kinds)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _status_payload()


@app.post("/api/stress/stop")
async def stress_stop() -> dict:
    async with _lock:
        if session is not None:
            await session.stop_stress()
    return _status_payload()


@app.post("/api/probe")
async def probe(req: ProbeRequest) -> dict:
    if session is None:
        raise HTTPException(status_code=400, detail="no ports open")
    try:
        await session.probe(req.action)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.get("/api/log/download")
async def download_log() -> Response:
    """Serve the full server-side log ring (up to 5000, chronological) as a TSV
    file. The browser pulls this on demand — the UI keeps only ~100 rows live."""
    cols = ("id", "time", "port", "dir", "guid", "summary", "raw")
    lines = ["\t".join(cols)]
    for e in log_ring.snapshot():
        ts = datetime.fromtimestamp(e["ts"]).isoformat(timespec="milliseconds")
        row = [str(e.get("id", "")), ts, e.get("port", ""), e.get("dir", ""),
               e.get("guid", ""), e.get("summary", ""), e.get("raw", "")]
        # Strip any stray tabs/newlines so the TSV stays one-row-per-entry.
        lines.append("\t".join(str(c).replace("\t", " ").replace("\n", " ").replace("\r", " ")
                               for c in row))
    body = "\n".join(lines) + "\n"
    return Response(content=body, media_type="text/tab-separated-values",
                    headers={"Content-Disposition": 'attachment; filename="stresstest-log.tsv"'})


@app.websocket("/ws/log")
async def ws_log(ws: WebSocket) -> None:
    await ws.accept()
    queue = log_ring.subscribe()
    try:
        # Only the last 100 entries; full history is via /api/log/download.
        await ws.send_text(json.dumps({"type": "snapshot", "entries": log_ring.snapshot()[-100:]}))
        while True:
            entry = await queue.get()
            await ws.send_text(json.dumps({"type": "entry", "entry": entry}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        log_ring.unsubscribe(queue)


@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket) -> None:
    await ws.accept()
    queue = hub.subscribe()
    try:
        await ws.send_text(json.dumps(hub.snapshot()))
        while True:
            msg = await queue.get()
            await ws.send_text(json.dumps(msg))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        hub.unsubscribe(queue)


@app.on_event("shutdown")
async def _shutdown() -> None:
    global session
    if session is not None:
        await session.close_all()
        session = None


def main() -> None:
    import uvicorn
    host = "127.0.0.1"
    port = 8000
    args = sys.argv[1:]
    if "--host" in args:
        host = args[args.index("--host") + 1]
    if "--port" in args:
        port = int(args[args.index("--port") + 1])
    uvicorn.run("server:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
