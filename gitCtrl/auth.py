"""Session-cookie auth gate for non-loopback access.

The daemon runs git with the user's full credentials and can browse the
filesystem, so it must never be reachable from the network unauthenticated.
Loopback clients pass through untouched (local use stays frictionless); everyone
else needs a valid **session cookie** issued by ``POST /login`` after entering the
configured password (``platform_service.web_password``).

This replaces HTTP Basic — a login page + cookie behaves well behind an nginx
reverse proxy (no native browser popup, a real logout, cookies forwarded for both
REST and the same-origin ``/ws/status`` WebSocket). HTTP Basic credentials are
still *accepted* (handy for curl/scripts), but never *challenged*, so browsers
never show the Basic dialog.

The cookie is a stateless HMAC token (``<expiry>.<sig>``) signed with a key
derived from the password, so it needs no server-side store and survives daemon
restarts; changing the password invalidates every outstanding session.

Pure-ASGI middleware (not ``BaseHTTPMiddleware``) so it also guards WebSockets.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from http.cookies import SimpleCookie
from typing import Callable, Optional

import platform_service

COOKIE_NAME = "gitctrl_session"
SESSION_TTL = 30 * 24 * 3600          # 30 days
REALM = "gitCtrl"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
EXEMPT_PATHS = ("/login", "/logout")  # reachable without a session


def is_loopback_host(host: Optional[str]) -> bool:
    """True for addresses that reach the machine only from itself."""
    if not host:
        return False
    return host in LOOPBACK_HOSTS or host.startswith("127.")


# --- session tokens --------------------------------------------------------

def _signing_key(password: str) -> bytes:
    return hashlib.sha256(("gitctrl-session:" + password).encode()).digest()


def issue_session(password: str, now: Optional[float] = None) -> str:
    """Mint a signed session token valid for SESSION_TTL seconds."""
    exp = int((time.time() if now is None else now) + SESSION_TTL)
    sig = hmac.new(_signing_key(password), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def valid_session(token: Optional[str], password: str, now: Optional[float] = None) -> bool:
    """Verify a session token's signature and expiry against the password."""
    if not token or not password:
        return False
    try:
        exp_str, sig = token.split(".", 1)
        exp = int(exp_str)
    except (ValueError, AttributeError):
        return False
    if (time.time() if now is None else now) >= exp:
        return False
    expected = hmac.new(_signing_key(password), exp_str.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


# --- header / cookie helpers ----------------------------------------------

def _get_header(scope: dict, name: bytes) -> Optional[bytes]:
    for key, value in scope.get("headers", []):
        if key == name:
            return value
    return None


def _cookie(scope: dict, name: str) -> Optional[str]:
    raw = _get_header(scope, b"cookie")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw.decode("latin-1"))
    except Exception:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel else None


def _check_basic(header: Optional[bytes], password: str) -> bool:
    """Constant-time check of an ``Authorization: Basic`` header (accepted, not challenged)."""
    if not header:
        return False
    try:
        scheme, _, encoded = header.partition(b" ")
        if scheme.lower() != b"basic":
            return False
        decoded = base64.b64decode(encoded).decode("utf-8", "replace")
    except Exception:
        return False
    _user, _, supplied = decoded.partition(":")
    return hmac.compare_digest(supplied, password)


class SessionAuthMiddleware:
    """Allow loopback and the login routes; require a valid session otherwise."""

    def __init__(
        self,
        app,
        password_getter: Callable[[], str] = platform_service.web_password,
    ) -> None:
        self.app = app
        self._password_getter = password_getter

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("path", "") in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        if self._allowed(scope):
            await self.app(scope, receive, send)
            return
        await self._reject(scope, receive, send)

    def _allowed(self, scope) -> bool:
        client = scope.get("client")
        host = client[0] if client else None
        if is_loopback_host(host):
            return True
        password = self._password_getter()
        if not password:                       # no password set -> deny remote
            return False
        if valid_session(_cookie(scope, COOKIE_NAME), password):
            return True
        # Accept (but never challenge) HTTP Basic for curl/scripts.
        return _check_basic(_get_header(scope, b"authorization"), password)

    async def _reject(self, scope, receive, send) -> None:
        if scope["type"] == "websocket":
            await receive()                    # consume websocket.connect
            await send({"type": "websocket.close", "code": 1008})
            return
        # Browser navigation -> bounce to the login page (no Basic popup).
        accept = _get_header(scope, b"accept") or b""
        if scope.get("method") == "GET" and b"text/html" in accept:
            path = scope.get("path", "/")
            location = "/login"
            if path and path != "/":
                from urllib.parse import quote
                location = f"/login?next={quote(path, safe='')}"
            await send({
                "type": "http.response.start",
                "status": 303,
                "headers": [(b"location", location.encode()), (b"content-length", b"0")],
            })
            await send({"type": "http.response.body", "body": b""})
            return
        body = b"401 Unauthorized"
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})
