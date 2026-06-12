"""FastAPI server — UI + REST + WebSocket log fan-out."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from log_ring import get_log_ring
from rack import Rack

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"

app = FastAPI(title="Virtual Racks")

racks: dict[str, Rack] = {}
log_ring = get_log_ring()


class AddPortRequest(BaseModel):
    port: str
    tray_count: int = 22
    baud: int = 230400


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/api/ports")
async def list_ports() -> dict:
    return {"ports": [r.snapshot() for r in racks.values()]}


@app.get("/api/serial-ports")
async def list_serial_ports() -> dict:
    """Discover real serial devices on the host via pyserial."""
    from serial.tools import list_ports as lp
    open_set = set(racks.keys())
    devices = []
    for p in lp.comports():
        devices.append({
            "device": p.device,
            "description": p.description or "",
            "hwid": p.hwid or "",
            "manufacturer": p.manufacturer or "",
            "in_use": p.device in open_set,
        })
    devices.sort(key=lambda d: d["device"])
    return {"devices": devices}


@app.post("/api/ports")
async def add_port(req: AddPortRequest) -> dict:
    if req.port in racks:
        raise HTTPException(status_code=409, detail="port already open")
    rack = Rack(req.port, req.baud, req.tray_count, log_ring)
    try:
        await rack.open()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"open failed: {e}")
    racks[req.port] = rack
    return {"ok": True, "port": rack.snapshot()}


@app.delete("/api/ports/{port:path}")
async def close_port(port: str) -> dict:
    rack = racks.pop(port, None)
    if not rack:
        raise HTTPException(status_code=404, detail="not open")
    await rack.close()
    return {"ok": True}


@app.post("/api/ports/{port:path}/clear")
async def clear_port_guids(port: str) -> dict:
    rack = racks.get(port)
    if not rack:
        raise HTTPException(status_code=404, detail="not open")
    # Cycle: close, clear state file, reopen with fresh GUIDs.
    baud, tray_count = rack.baud, rack.tray_count
    await rack.close()
    rack.clear_guids()
    new_rack = Rack(port, baud, tray_count, log_ring)
    await new_rack.open()
    racks[port] = new_rack
    return {"ok": True, "port": new_rack.snapshot()}


@app.websocket("/ws/log")
async def ws_log(ws: WebSocket) -> None:
    await ws.accept()
    queue = log_ring.subscribe()
    try:
        # Replay current ring on connect.
        await ws.send_text(json.dumps({"type": "snapshot", "entries": log_ring.snapshot()}))
        while True:
            entry = await queue.get()
            await ws.send_text(json.dumps({"type": "entry", "entry": entry}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        log_ring.unsubscribe(queue)


@app.on_event("shutdown")
async def _shutdown() -> None:
    for r in list(racks.values()):
        await r.close()
    racks.clear()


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
