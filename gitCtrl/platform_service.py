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
    existing_ssh = env.get("GIT_SSH_COMMAND", "ssh")
    # Before login (LaunchDaemon) there is no ssh-agent or unlocked keychain, so
    # an explicit passphraseless key can be supplied via GITCTRL_GIT_SSH_KEY.
    key = env.get("GITCTRL_GIT_SSH_KEY")
    if key and "-i " not in existing_ssh:
        existing_ssh = f"{existing_ssh} -i {key} -o IdentitiesOnly=yes"
    # BatchMode keeps ssh non-interactive (no password/passphrase prompt) but
    # still honours ssh-agent and configured keys.
    if "BatchMode" not in existing_ssh:
        existing_ssh = f"{existing_ssh} -o BatchMode=yes"
    env["GIT_SSH_COMMAND"] = existing_ssh

    # With a dedicated SSH key set, route HTTPS remotes for these hosts over SSH
    # so existing https:// remotes use the key too — the daemon has no keychain
    # to answer an HTTPS credential prompt. Injected via git's own env-based
    # config (GIT_CONFIG_*) so it applies only here, not to the user's gitconfig.
    if key:
        hosts = ["github.com"] + [h for h in env.get("GITCTRL_SSH_HOSTS", "").split() if h]
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
        for host in hosts:
            env[f"GIT_CONFIG_KEY_{count}"] = f"url.git@{host}:.insteadOf"
            env[f"GIT_CONFIG_VALUE_{count}"] = f"https://{host}/"
            count += 1
        env["GIT_CONFIG_COUNT"] = str(count)

    return env


def web_host() -> str | None:
    """Bind host override for the web server, or None to use the default.

    Set via GITCTRL_HOST (e.g. ``0.0.0.0`` when exposing over Tailscale).
    """
    return os.environ.get("GITCTRL_HOST") or None


def web_password() -> str:
    """Password required for non-loopback web access ('' = none configured).

    Reads GITCTRL_PASSWORD first, then a ``secret`` file (chmod 600) in the data
    directory. Loopback clients never need this; it gates remote access only.
    """
    pw = os.environ.get("GITCTRL_PASSWORD")
    if pw:
        return pw.strip()
    secret = data_dir() / "secret"
    try:
        if secret.exists():
            return secret.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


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
