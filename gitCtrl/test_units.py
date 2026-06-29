"""Hub-free unit tests. Run directly: ``python test_units.py``.

Covers the pure parsing/decision logic that doesn't need a real repository.
"""
from __future__ import annotations

import asyncio
import base64
import os
import sys

import auth
import gitops
import platform_service
import version_branch as vb


_failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  ok: {msg}")
    else:
        print(f"  FAIL: {msg}")
        _failures.append(msg)


def test_status_clean_with_upstream() -> None:
    text = (
        "# branch.oid 1111111111111111111111111111111111111111\n"
        "# branch.head main\n"
        "# branch.upstream origin/main\n"
        "# branch.ab +2 -3\n"
    )
    r = gitops.parse_status_v2(text)
    check(r["current_branch"] == "main", "branch head parsed")
    check(r["upstream"] == "origin/main", "upstream parsed")
    check(r["ahead"] == 2 and r["behind"] == 3, "ahead/behind parsed")
    check(r["has_commits"] is True, "has commits")
    check(not r["detached"], "not detached")


def test_status_detached_initial_and_files() -> None:
    text = (
        "# branch.oid (initial)\n"
        "# branch.head (detached)\n"
        "1 M. N... 100644 100644 100644 aaa bbb staged_only.txt\n"
        "1 .M N... 100644 100644 100644 aaa bbb work_only.txt\n"
        "1 MM N... 100644 100644 100644 aaa bbb both.txt\n"
        "2 R. N... 100644 100644 100644 aaa bbb R100 new.txt\told.txt\n"
        "u UU N... 100644 100644 100644 100644 aaa bbb ccc conflict.txt\n"
        "? untracked.txt\n"
    )
    r = gitops.parse_status_v2(text)
    check(r["has_commits"] is False, "initial -> no commits")
    check(r["detached"] is True, "detached parsed")
    staged = {e["path"] for e in r["staged"]}
    modified = {e["path"] for e in r["modified"]}
    check(staged == {"staged_only.txt", "both.txt", "new.txt"}, f"staged set: {staged}")
    check(modified == {"work_only.txt", "both.txt"}, f"modified set: {modified}")
    check(len(r["unmerged"]) == 1 and r["unmerged"][0]["path"] == "conflict.txt", "unmerged parsed")
    check(len(r["untracked"]) == 1 and r["untracked"][0]["path"] == "untracked.txt", "untracked parsed")


def test_for_each_ref() -> None:
    text = (
        "refs/remotes/origin/main\tabc123\t1700000000\n"
        "refs/remotes/origin/feature/x\tdef456\t1700001000\n"
        "refs/remotes/origin/HEAD\tabc123\t1700000000\n"
    )
    rows = gitops.parse_for_each_ref(text, strip_prefix="refs/remotes/origin/")
    names = {r["name"] for r in rows}
    check(names == {"main", "feature/x"}, f"HEAD skipped, names={names}")
    check(rows[0]["committed_at"] == 1700000000.0, "committerdate parsed")


def test_rev_list_count() -> None:
    check(gitops.parse_rev_list_count("3\t5") == (3, 5), "tab-separated count")
    check(gitops.parse_rev_list_count("0 0") == (0, 0), "space-separated zero")
    check(gitops.parse_rev_list_count("garbage") == (0, 0), "malformed -> zero")


def test_sanitize_ref() -> None:
    check(vb.sanitize_ref("1.4.2") == "1.4.2", "plain version kept")
    check(vb.sanitize_ref("v 1.0 beta") == "v-1.0-beta", "spaces collapsed")
    check(vb.sanitize_ref("a~b^c:d?") == "a-b-c-d", "illegal chars replaced")
    check(vb.sanitize_ref("--lead--") == "lead", "leading/trailing dashes stripped")
    check(vb.sanitize_ref("x..y") == "x-y", "double-dot replaced")


def test_normalize_version() -> None:
    check(vb.normalize_version("  1.2.3 \n") == "1.2.3", "trim whitespace")
    check(vb.normalize_version("\n\n2.0\nextra") == "2.0", "first non-empty line")
    check(vb.normalize_version(None) is None, "none stays none")
    check(vb.normalize_version("﻿1.0") == "1.0", "BOM stripped")


def test_decide() -> None:
    # Default (no prefix): changed version -> just the version.
    r = vb.decide(v_work="1.4.2", v_head="1.4.1", detached=False,
                  current_branch="main", existing=set())
    check(r["suggested"] == "1.4.2" and r["reason"] == vb.REASON_VERSION_CHANGED,
          f"changed version -> {r}")

    r = vb.decide(v_work="1.0", v_head=None, detached=False,
                  current_branch="main", existing=set())
    check(r["reason"] == vb.REASON_VERSION_NEW and r["suggested"] == "1.0",
          f"new version file -> {r}")

    # Unchanged / no version -> current branch name (no work/ prefix).
    r = vb.decide(v_work="1.0", v_head="1.0", detached=False,
                  current_branch="main", existing=set())
    check(r["reason"] == vb.REASON_UNCHANGED and r["suggested"] == "main",
          f"unchanged -> {r}")

    r = vb.decide(v_work=None, v_head=None, detached=False,
                  current_branch="dev", existing=set())
    check(r["reason"] == vb.REASON_NO_VERSION and r["suggested"] == "dev",
          f"no version -> {r}")

    r = vb.decide(v_work="2.0", v_head="1.0", detached=True,
                  current_branch=None, existing=set())
    check(r["reason"] == vb.REASON_DETACHED, f"detached -> {r}")

    # An optional prefix still works and collisions disambiguate.
    r = vb.decide(v_work="1.4.2", v_head="1.4.1", detached=False,
                  current_branch="main", existing={"1.4.2"})
    check(r["suggested"] == "1.4.2-2", f"collision disambiguated -> {r}")


# --- auth / network exposure ---------------------------------------------

def _basic_header(user: str, pw: str) -> tuple[bytes, bytes]:
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return (b"authorization", f"Basic {token}".encode())


def _drive(mw, scope) -> list:
    """Run an ASGI middleware against one scope, return the messages it sent."""
    sent: list = []
    pending = [{"type": "websocket.connect"}] if scope["type"] == "websocket" else []

    async def receive():
        return pending.pop(0) if pending else {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)

    asyncio.run(mw(scope, receive, send))
    return sent


def _mw(passed: dict):
    async def inner(scope, receive, send):
        passed["v"] = True
    return auth.BasicAuthMiddleware(inner, password_getter=lambda: "s3cret")


def test_is_loopback_host() -> None:
    check(auth.is_loopback_host("127.0.0.1"), "127.0.0.1 is loopback")
    check(auth.is_loopback_host("::1"), "::1 is loopback")
    check(auth.is_loopback_host("127.0.0.5"), "127.x is loopback")
    check(not auth.is_loopback_host("0.0.0.0"), "0.0.0.0 not loopback")
    check(not auth.is_loopback_host("100.64.0.9"), "tailscale ip not loopback")
    check(not auth.is_loopback_host(None), "None not loopback")


def test_auth_loopback_bypass() -> None:
    passed: dict = {"v": False}
    scope = {"type": "http", "client": ("127.0.0.1", 5000), "headers": []}
    sent = _drive(_mw(passed), scope)
    check(passed["v"] is True, "loopback passes through with no creds")
    check(sent == [], "loopback produced no 401")


def test_auth_remote_missing_creds() -> None:
    passed: dict = {"v": False}
    scope = {"type": "http", "client": ("100.64.0.9", 5000), "headers": []}
    sent = _drive(_mw(passed), scope)
    check(passed["v"] is False, "remote with no header blocked")
    check(sent and sent[0]["status"] == 401, "remote with no header -> 401")
    hdrs = dict(sent[0]["headers"]) if sent else {}
    check(hdrs.get(b"www-authenticate", b"").startswith(b"Basic"), "WWW-Authenticate present")


def test_auth_remote_wrong_password() -> None:
    passed: dict = {"v": False}
    scope = {"type": "http", "client": ("100.64.0.9", 5000),
             "headers": [_basic_header("gitctrl", "nope")]}
    sent = _drive(_mw(passed), scope)
    check(passed["v"] is False, "wrong password blocked")
    check(sent and sent[0]["status"] == 401, "wrong password -> 401")


def test_auth_remote_correct_password() -> None:
    passed: dict = {"v": False}
    scope = {"type": "http", "client": ("100.64.0.9", 5000),
             "headers": [_basic_header("gitctrl", "s3cret")]}
    sent = _drive(_mw(passed), scope)
    check(passed["v"] is True, "correct password passes through")
    check(sent == [], "correct password produced no 401")


def test_auth_websocket_reject() -> None:
    passed: dict = {"v": False}
    scope = {"type": "websocket", "client": ("100.64.0.9", 5000), "headers": []}
    sent = _drive(_mw(passed), scope)
    check(passed["v"] is False, "remote ws without creds blocked")
    check(sent and sent[-1].get("type") == "websocket.close", "ws rejected with close")


def test_startup_guard() -> None:
    import server
    orig = platform_service.web_password
    try:
        platform_service.web_password = lambda: ""
        check(server._refuse_exposure("0.0.0.0") is True, "0.0.0.0 + no password refused")
        check(server._refuse_exposure("127.0.0.1") is False, "loopback never refused")
        platform_service.web_password = lambda: "pw"
        check(server._refuse_exposure("0.0.0.0") is False, "0.0.0.0 + password allowed")
    finally:
        platform_service.web_password = orig


def test_web_password_env() -> None:
    orig = os.environ.get("GITCTRL_PASSWORD")
    try:
        os.environ["GITCTRL_PASSWORD"] = "  hunter2  "
        check(platform_service.web_password() == "hunter2", "env password read + trimmed")
    finally:
        if orig is None:
            os.environ.pop("GITCTRL_PASSWORD", None)
        else:
            os.environ["GITCTRL_PASSWORD"] = orig


def test_git_ssh_key_env() -> None:
    orig_key = os.environ.get("GITCTRL_GIT_SSH_KEY")
    orig_cmd = os.environ.get("GIT_SSH_COMMAND")
    try:
        os.environ.pop("GIT_SSH_COMMAND", None)
        os.environ["GITCTRL_GIT_SSH_KEY"] = "/keys/deploy"
        cmd = platform_service.default_git_env()["GIT_SSH_COMMAND"]
        check("-i /keys/deploy" in cmd, "explicit key injected")
        check("IdentitiesOnly=yes" in cmd, "IdentitiesOnly set")
        check("BatchMode=yes" in cmd, "BatchMode preserved")
    finally:
        for k, v in (("GITCTRL_GIT_SSH_KEY", orig_key), ("GIT_SSH_COMMAND", orig_cmd)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_https_to_ssh_rewrite() -> None:
    saved = {k: os.environ.get(k) for k in
             ("GITCTRL_GIT_SSH_KEY", "GITCTRL_SSH_HOSTS", "GIT_CONFIG_COUNT")}
    try:
        os.environ["GITCTRL_GIT_SSH_KEY"] = "/keys/deploy"
        os.environ["GITCTRL_SSH_HOSTS"] = "gitlab.com"
        os.environ.pop("GIT_CONFIG_COUNT", None)
        env = platform_service.default_git_env()
        n = int(env["GIT_CONFIG_COUNT"])
        pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(n)}
        check(pairs.get("url.git@github.com:.insteadOf") == "https://github.com/",
              "github https->ssh rewrite injected")
        check(pairs.get("url.git@gitlab.com:.insteadOf") == "https://gitlab.com/",
              "extra-host rewrite injected")
        # No key -> no rewrite.
        os.environ.pop("GITCTRL_GIT_SSH_KEY", None)
        os.environ.pop("GIT_CONFIG_COUNT", None)
        check("GIT_CONFIG_COUNT" not in platform_service.default_git_env(),
              "no key -> no rewrite injected")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        print(f"\n{t.__name__}:")
        t()
    print()
    if _failures:
        print(f"{len(_failures)} FAILURE(S)")
        return 1
    print("all tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
