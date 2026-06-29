"""HTTP Basic-auth gate for non-loopback access.

The daemon runs git with the user's full credentials and can browse the
filesystem, so it must never be reachable from the network unauthenticated. This
pure-ASGI middleware lets **loopback** clients through untouched (local use stays
frictionless) and requires HTTP Basic credentials from everyone else, matching
the password from ``platform_service.web_password``.

It is a pure-ASGI middleware (not ``BaseHTTPMiddleware``) on purpose: that base
class only sees ``http`` scopes, whereas we must also guard the ``/ws/status``
WebSocket. Browsers re-send the cached ``Authorization`` header on the same-origin
WebSocket upgrade, so once the page is authenticated the live socket is too.
"""
from __future__ import annotations

import base64
import secrets
from typing import Callable, Optional

import platform_service

REALM = "gitCtrl"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def is_loopback_host(host: Optional[str]) -> bool:
    """True for addresses that reach the machine only from itself."""
    if not host:
        return False
    return host in LOOPBACK_HOSTS or host.startswith("127.")


def _get_header(scope: dict, name: bytes) -> Optional[bytes]:
    for key, value in scope.get("headers", []):
        if key == name:
            return value
    return None


def _check_basic(header: Optional[bytes], password: str) -> bool:
    """Constant-time check of an ``Authorization: Basic`` header value."""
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
    return secrets.compare_digest(supplied, password)


class BasicAuthMiddleware:
    """Reject non-loopback requests that lack valid Basic credentials."""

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
        return _check_basic(_get_header(scope, b"authorization"), password)

    async def _reject(self, scope, receive, send) -> None:
        if scope["type"] == "websocket":
            await receive()                    # consume websocket.connect
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"401 Unauthorized"
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"www-authenticate", f'Basic realm="{REALM}"'.encode()),
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})
