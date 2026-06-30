"""FastAPI server — web UI + REST + WebSocket for the gitCtrl daemon.

Manages tracked git working directories: status monitoring, fetch/push, and
syncing to remote branches. Localhost-only by default — it shells out to git
with the user's full credential access.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import hmac
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import auth
import config
import db
import gitops
import platform_service
import repo as repo_ops
from auth import SessionAuthMiddleware, is_loopback_host
from events import StatusRing
from manager import RepoManager

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"

ring = StatusRing()
manager = RepoManager(ring)


def _load_whitelist() -> None:
    """Load the system-wide whitelist from the DB into config (seed on first run)."""
    raw = db.get_setting("whitelist_dirs")
    if raw:
        try:
            config.WHITELIST_DIRS = set(json.loads(raw))
            return
        except (ValueError, TypeError):
            pass
    db.set_setting("whitelist_dirs", json.dumps(sorted(config.WHITELIST_DIRS)))


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    _load_whitelist()
    await manager.start()
    try:
        yield
    finally:
        await manager.stop()
        db.close()


app = FastAPI(title="gitCtrl", lifespan=lifespan)

# Loopback clients pass through; non-loopback clients need a session cookie.
app.add_middleware(SessionAuthMiddleware)


# --- auth: login / logout -------------------------------------------------

def _safe_next(target: str) -> str:
    """Only allow same-site relative redirects (block open-redirects)."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


@app.get("/login")
async def login_page() -> FileResponse:
    return FileResponse(WEB_DIR / "login.html")


@app.post("/login")
async def login_submit(request: Request) -> RedirectResponse:
    # Parse the urlencoded body directly to avoid a python-multipart dependency.
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    password = (form.get("password", [""])[0]).strip()
    next_url = _safe_next(form.get("next", ["/"])[0])
    configured = platform_service.web_password()
    if configured and hmac.compare_digest(password, configured):
        resp = RedirectResponse(next_url, status_code=303)
        # Mark the cookie Secure when the browser reached us over HTTPS (directly
        # or via a TLS-terminating proxy that sets X-Forwarded-Proto).
        secure = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        resp.set_cookie(
            auth.COOKIE_NAME, auth.issue_session(configured),
            max_age=auth.SESSION_TTL, httponly=True, samesite="lax",
            secure=secure, path="/",
        )
        return resp
    return RedirectResponse(f"/login?error=1&next={quote(next_url, safe='')}", status_code=303)


@app.post("/logout")
async def logout() -> RedirectResponse:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


# --- request models -------------------------------------------------------

class AddRepoRequest(BaseModel):
    mode: str                       # "existing" | "add-origin" | "clone"
    path: str
    origin_url: Optional[str] = None


class WhitelistRequest(BaseModel):
    dirs: List[str]


class BulkAddRequest(BaseModel):
    paths: List[str]
    mode: str = "existing"          # bulk add only supports "existing"


class UpdateRepoRequest(BaseModel):
    label: Optional[str] = None
    notes: Optional[str] = None
    enabled: Optional[bool] = None


class PushRequest(BaseModel):
    commit_message: Optional[str] = None
    new_branch: bool = False
    branch_name: Optional[str] = None


class OriginRequest(BaseModel):
    origin_url: str


class SyncRequest(BaseModel):
    branch: str


class SyncBulkItem(BaseModel):
    repo_id: int
    branch: str


class SyncBulkRequest(BaseModel):
    items: List[SyncBulkItem]


# --- static / index -------------------------------------------------------

@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


# --- repo registry --------------------------------------------------------

@app.get("/api/repos")
async def list_repos() -> dict:
    rows = await asyncio.to_thread(db.list_repos)
    repos = [await repo_ops.build_payload(r["id"]) for r in rows]
    return {"repos": repos}


@app.post("/api/repos")
async def add_repo(req: AddRepoRequest) -> dict:
    try:
        if req.mode == "existing":
            payload = await manager.add_existing(req.path)
        elif req.mode == "add-origin":
            if not req.origin_url:
                raise ValueError("origin_url is required")
            payload = await manager.add_with_origin(req.path, req.origin_url)
        elif req.mode == "clone":
            if not req.origin_url:
                raise ValueError("origin_url is required")
            payload = await manager.clone(req.path, req.origin_url)
        else:
            raise ValueError(f"unknown mode: {req.mode}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))
    return payload


@app.post("/api/repos/bulk")
async def add_repos_bulk(req: BulkAddRequest) -> dict:
    """Add several directories at once (existing git repos). Per-path results."""
    results = []
    for p in req.paths:
        try:
            payload = await manager.add_existing(p)
            results.append({"path": p, "ok": True, "id": payload["id"]})
        except ValueError as e:
            results.append({"path": p, "ok": False, "error": str(e)})
        except gitops.GitError as e:
            results.append({"path": p, "ok": False, "error": e.stderr or str(e)})
    return {"results": results}


@app.get("/api/repos/{repo_id}")
async def get_repo(repo_id: int) -> dict:
    payload = await repo_ops.build_payload(repo_id)
    if not payload:
        raise HTTPException(status_code=404, detail="repo not found")
    return payload


@app.patch("/api/repos/{repo_id}")
async def patch_repo(repo_id: int, req: UpdateRepoRequest) -> dict:
    fields = {k: v for k, v in req.dict().items() if v is not None}
    payload = await manager.update(repo_id, **fields)
    if payload is None:
        raise HTTPException(status_code=404, detail="repo not found")
    ring.publish(payload)
    return payload


@app.delete("/api/repos/{repo_id}")
async def delete_repo(repo_id: int) -> dict:
    await manager.remove(repo_id)
    ring.drop(repo_id)
    return {"ok": True}


# --- status / fetch -------------------------------------------------------

@app.post("/api/repos/{repo_id}/refresh")
async def refresh_repo(repo_id: int) -> dict:
    payload = await manager.refresh(repo_id, fetch=False)
    if payload is None:
        raise HTTPException(status_code=404, detail="repo not found")
    return payload


@app.post("/api/repos/{repo_id}/fetch")
async def fetch_repo(repo_id: int) -> dict:
    payload = await manager.refresh(repo_id, fetch=True)
    if payload is None:
        raise HTTPException(status_code=404, detail="repo not found")
    return payload


@app.post("/api/fetch-all")
async def fetch_all() -> dict:
    repos = await manager.refresh_all(fetch=True)
    return {"repos": repos}


@app.get("/api/settings")
async def get_settings() -> dict:
    return {"whitelist_dirs": sorted(config.WHITELIST_DIRS)}


@app.put("/api/settings/whitelist")
async def set_whitelist(req: WhitelistRequest) -> dict:
    # Normalize: strip slashes/whitespace, drop blanks, dedupe.
    dirs = sorted({d.strip().strip("/").strip() for d in req.dirs if d.strip()})
    config.WHITELIST_DIRS = set(dirs)
    await asyncio.to_thread(db.set_setting, "whitelist_dirs", json.dumps(dirs))
    # Recompute counts for every repo so the change is reflected immediately.
    await manager.refresh_all(fetch=False)
    return {"whitelist_dirs": dirs}


@app.post("/api/reload")
async def reload_server() -> dict:
    """Reload the source code by re-exec'ing the process with the same args.

    Picks up code edits without a manual restart. The DB is checkpointed first,
    and the same environment (e.g. GITCTRL_DB) and CLI args are preserved.
    """
    async def _reexec() -> None:
        await asyncio.sleep(0.25)          # let this response flush first
        try:
            await manager.stop()
            db.close()
        except Exception:
            pass
        script = os.path.abspath(sys.argv[0])
        os.execv(sys.executable, [sys.executable, script] + sys.argv[1:])

    asyncio.create_task(_reexec())
    return {"ok": True, "reloading": True}


# --- detail views ---------------------------------------------------------

@app.get("/api/browse")
async def browse(path: str = "") -> dict:
    try:
        return await manager.browse(path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/repos/{repo_id}/uncommitted")
async def get_uncommitted(repo_id: int) -> dict:
    try:
        return await manager.uncommitted(repo_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))


@app.get("/api/repos/{repo_id}/diff")
async def get_diff(repo_id: int, path: str, staged: bool = False) -> dict:
    try:
        text = await manager.file_diff(repo_id, path, staged)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))
    return {"path": path, "staged": staged, "diff": text}


@app.get("/api/repos/{repo_id}/tree")
async def get_tree(repo_id: int, subpath: str = "") -> dict:
    try:
        entries = await manager.tree(repo_id, subpath)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))
    return {"subpath": subpath, "entries": entries}


@app.get("/api/repos/{repo_id}/branches")
async def get_branches(repo_id: int) -> dict:
    payload = await repo_ops.build_payload(repo_id)
    if not payload:
        raise HTTPException(status_code=404, detail="repo not found")
    return {
        "remote": payload["remote_branches"],
        "latest": payload["latest_branch"],
        "current_branch": payload["current_branch"],
    }


# --- git actions ----------------------------------------------------------

@app.post("/api/repos/{repo_id}/push")
async def push(repo_id: int, req: PushRequest) -> dict:
    try:
        return await manager.push(
            repo_id, commit_message=req.commit_message,
            new_branch=req.new_branch, branch_name=req.branch_name,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))


@app.post("/api/repos/{repo_id}/origin")
async def set_origin(repo_id: int, req: OriginRequest) -> dict:
    try:
        return await manager.set_origin(repo_id, req.origin_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))


@app.get("/api/repos/{repo_id}/suggested-branch")
async def suggested_branch(repo_id: int) -> dict:
    try:
        return await manager.suggested_branch(repo_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))


@app.post("/api/repos/{repo_id}/sync")
async def sync(repo_id: int, req: SyncRequest) -> dict:
    try:
        return await manager.sync(repo_id, req.branch)
    except PermissionError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=e.stderr or str(e))


@app.post("/api/sync-bulk")
async def sync_bulk(req: SyncBulkRequest) -> dict:
    results = []
    for item in req.items:
        try:
            await manager.sync(item.repo_id, item.branch)
            results.append({"repo_id": item.repo_id, "ok": True})
        except PermissionError as e:
            results.append({"repo_id": item.repo_id, "ok": False, "error": str(e)})
        except (ValueError, gitops.GitError) as e:
            msg = getattr(e, "stderr", "") or str(e)
            results.append({"repo_id": item.repo_id, "ok": False, "error": msg})
    return {"results": results}


# --- websocket ------------------------------------------------------------

@app.websocket("/ws/status")
async def ws_status(ws: WebSocket) -> None:
    await ws.accept()
    queue = ring.subscribe()
    try:
        await ws.send_text(json.dumps({"type": "snapshot", "repos": ring.snapshot()}))
        while True:
            msg = await queue.get()
            await ws.send_text(json.dumps(msg))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ring.unsubscribe(queue)


def _refuse_exposure(host: str) -> bool:
    """True if binding ``host`` would expose the daemon with no password set.

    The daemon runs git with the user's credentials and can browse the
    filesystem, so a non-loopback bind without a password is never allowed.
    """
    return not is_loopback_host(host) and not platform_service.web_password()


def main() -> None:
    import uvicorn
    args = sys.argv[1:]
    # Host precedence: --host > GITCTRL_HOST > config default.
    host = platform_service.web_host() or config.DEFAULT_HOST
    if "--host" in args:
        host = args[args.index("--host") + 1]
    port = config.DEFAULT_PORT
    if "--port" in args:
        port = int(args[args.index("--port") + 1])

    # Fail safe: never expose the daemon to the network without a password.
    if _refuse_exposure(host):
        print(
            f"refusing to bind to non-loopback host {host!r} without a password.\n"
            "set GITCTRL_PASSWORD (or create the data-dir 'secret' file) first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # --reload auto-restarts the server on source edits (development only).
    reload = "--reload" in args
    uvicorn.run("server:app", host=host, port=port, reload=reload,
                timeout_graceful_shutdown=int(config.GRACEFUL_SHUTDOWN_SECONDS))


if __name__ == "__main__":
    main()
