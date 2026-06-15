"""OS-isolation seam.

Every place that needs to know about the host OS lives here, so future Windows
support is "fill in the branches" rather than hunting through the codebase.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "gitCtrl"
SERVICE_LABEL = "com.eugenebright.gitctrl"


def data_dir() -> Path:
    """Where the SQLite database and any persistent state live."""
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP_NAME
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "gitctrl"
    base.mkdir(parents=True, exist_ok=True)
    return base


def log_dir() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Logs" / APP_NAME
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP_NAME / "logs"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "gitctrl"
    base.mkdir(parents=True, exist_ok=True)
    return base


def default_git_env() -> dict[str, str]:
    """Environment additions for git subprocesses.

    Network ops must fail fast instead of blocking on an interactive prompt,
    while still using the user's ssh-agent / credential helpers.
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # BatchMode keeps ssh non-interactive (no password/passphrase prompt) but
    # still honours ssh-agent and configured keys.
    existing_ssh = env.get("GIT_SSH_COMMAND", "ssh")
    if "BatchMode" not in existing_ssh:
        env["GIT_SSH_COMMAND"] = f"{existing_ssh} -o BatchMode=yes"
    return env


def db_path() -> Path:
    """Path to the SQLite database.

    Honors the GITCTRL_DB environment variable so tests / alternate instances
    can point at a throwaway database and never touch the real one.
    """
    override = os.environ.get("GITCTRL_DB")
    if override:
        p = Path(override).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    return data_dir() / "gitctrl.db"


def service_descriptor() -> dict[str, str]:
    return {"label": SERVICE_LABEL, "platform": sys.platform}
