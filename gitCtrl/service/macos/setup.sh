#!/bin/sh
# setup.sh — one-shot setup AND update for the gitCtrl boot-time service (macOS).
#
# Idempotent: run it to install, run it again to update. It reuses your existing
# web password and deploy key, reinstalls deps, re-renders the LaunchDaemon, and
# restarts it. It elevates with sudo only for the privileged install step, so run
# it as your NORMAL user in a real terminal (sudo prompts for your admin password).
#
#   sh service/macos/setup.sh             # set up / update the system service
#   sh service/macos/setup.sh --pull      # git-pull the project first, then update
#   sh service/macos/setup.sh restart     # clean in-place restart (loads new code, no sudo)
#   sh service/macos/setup.sh --status    # show current state, change nothing
#   sh service/macos/setup.sh --uninstall # remove the service
#
# Override behaviour with env vars:
#   GITCTRL_HOST       bind host (default 0.0.0.0)
#   GITCTRL_PASSWORD   force a specific web password (else reuse/generate)
#   GITCTRL_SSH_HOSTS  extra hosts to add to known_hosts (e.g. "gitlab.com")
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
LABEL="com.eugenebright.gitctrl"
SYSTEM_PLIST="/Library/LaunchDaemons/$LABEL.plist"

if [ "$(id -u)" = "0" ]; then
    echo "run this as your normal user (not sudo) — it sudo's itself for the install step." >&2
    exit 1
fi

USER_HOME="$HOME"
DATA_DIR="$USER_HOME/Library/Application Support/gitCtrl"
SECRET="$DATA_DIR/secret"
KEY="$USER_HOME/.ssh/gitctrl_deploy"
HOST="${GITCTRL_HOST:-0.0.0.0}"
PY="$DIR/.venv/bin/python"

# --- status (read-only) ----------------------------------------------------
if [ "$1" = "--status" ]; then
    echo "project:   $DIR"
    if [ -f "$SYSTEM_PLIST" ]; then
        echo "service:   installed (LaunchDaemon)"
        echo "  host: $(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:GITCTRL_HOST' "$SYSTEM_PLIST" 2>/dev/null)"
        echo "  key:  $(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:GITCTRL_GIT_SSH_KEY' "$SYSTEM_PLIST" 2>/dev/null)"
    else
        echo "service:   not installed"
    fi
    [ -f "$SECRET" ] && echo "password:  set ($SECRET)" || echo "password:  none"
    [ -f "$KEY" ]    && echo "deploy key: $KEY" || echo "deploy key: none"
    if lsof -ti :8180 >/dev/null 2>&1; then echo "port 8180: in use"; else echo "port 8180: free"; fi
    exit 0
fi

# --- uninstall -------------------------------------------------------------
if [ "$1" = "--uninstall" ]; then
    echo "==> removing the service (sudo)…"
    sudo sh "$DIR/service/macos/install.sh" uninstall
    exit 0
fi

# --- restart (clean, no sudo) ----------------------------------------------
# Asks the running daemon to re-exec in place (loads latest code, drops open
# sockets cleanly). Falls back to a SIGTERM respawn, which now exits promptly
# thanks to uvicorn's graceful-shutdown timeout.
if [ "$1" = "restart" ] || [ "$1" = "--restart" ]; then
    if curl -fsS -X POST "http://127.0.0.1:8180/api/reload" >/dev/null 2>&1; then
        echo "==> restart requested (in-place reload on 127.0.0.1:8180)"
    else
        echo "==> reload endpoint unreachable; restarting via SIGTERM (KeepAlive respawns)…"
        pkill -f "$DIR/server.py" 2>/dev/null || true
        echo "   (if installed as a system daemon, you can also: sudo launchctl kickstart -k system/$LABEL)"
    fi
    # Wait until it's serving again.
    for _ in $(seq 1 30); do
        sleep 1
        curl -fsS -o /dev/null "http://127.0.0.1:8180/login" 2>/dev/null && { echo "   back up."; break; }
    done
    exit 0
fi

# --- optional: update project code first -----------------------------------
if [ "$1" = "--pull" ]; then
    echo "==> updating project code (git pull --ff-only)…"
    git -C "$DIR" pull --ff-only || echo "  (skipped: not a clean fast-forward)"
fi

# --- 1. venv + deps (idempotent) -------------------------------------------
echo "==> python venv + deps…"
[ -x "$PY" ] || python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"

# --- 2. deploy SSH key (reuse or generate) ---------------------------------
mkdir -p "$USER_HOME/.ssh"; chmod 700 "$USER_HOME/.ssh"
NEW_KEY=0
if [ ! -f "$KEY" ]; then
    echo "==> generating passphraseless deploy key…"
    ssh-keygen -t ed25519 -f "$KEY" -N "" -C "gitctrl-daemon" -q
    NEW_KEY=1
fi
chmod 600 "$KEY"

# --- 3. known_hosts for the git host(s) ------------------------------------
echo "==> ensuring known_hosts…"
for h in github.com ${GITCTRL_SSH_HOSTS:-}; do
    if ! ssh-keygen -F "$h" >/dev/null 2>&1; then
        ssh-keyscan -t ed25519,rsa "$h" >> "$USER_HOME/.ssh/known_hosts" 2>/dev/null \
            && echo "  added $h"
    fi
done
# GitHub's port-443 SSH endpoint (used by the workaround below).
ssh-keygen -F "[ssh.github.com]:443" >/dev/null 2>&1 || \
    ssh-keyscan -p 443 ssh.github.com >> "$USER_HOME/.ssh/known_hosts" 2>/dev/null || true

# --- 3b. route GitHub SSH over 443 if port 22 is blocked -------------------
# The daemon reaches GitHub over SSH; some networks block port 22. github.com's
# 443 endpoint (ssh.github.com:443) always works. Only intervene if 22 is
# actually unreachable and nothing already routes over 443. Marked + removable.
CFG="$USER_HOME/.ssh/config"
if [ "$(ssh -G github.com 2>/dev/null | awk '$1=="port"{print $2}')" != "443" ] \
   && ! grep -q "gitctrl managed" "$CFG" 2>/dev/null \
   && ! nc -G 5 -z github.com 22 >/dev/null 2>&1; then
    echo "==> port 22 blocked — routing github.com SSH over 443 in ~/.ssh/config…"
    touch "$CFG"; chmod 600 "$CFG"
    printf '\n# >>> gitctrl managed >>>\n# Network blocks SSH port 22; use 443.\nHost github.com\n    HostName ssh.github.com\n    Port 443\n# <<< gitctrl managed <<<\n' >> "$CFG"
fi

# --- 4. web password (env > existing secret > generate) --------------------
if [ -n "$GITCTRL_PASSWORD" ]; then
    PW="$GITCTRL_PASSWORD"; PW_SRC="from env"
elif [ -f "$SECRET" ]; then
    PW="$(cat "$SECRET")"; PW_SRC="reused existing"
else
    PW="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(18))')"; PW_SRC="generated"
fi

# --- 5. install/update the LaunchDaemon (needs root) -----------------------
echo "==> installing/updating the boot-time service (sudo)…"
sudo GITCTRL_PASSWORD="$PW" GITCTRL_HOST="$HOST" GITCTRL_SSH_KEY="$KEY" \
     sh "$DIR/service/macos/install.sh" --system

# --- 6. verify the deploy key (informational, non-fatal) -------------------
echo "==> checking deploy key against github.com…"
if ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 \
       -T git@github.com 2>&1 | grep -q "successfully authenticated"; then
    KEY_OK="yes"
else
    KEY_OK="no"
fi

# --- 7. summary ------------------------------------------------------------
echo
echo "================= gitCtrl service ready ================="
echo "local:   http://127.0.0.1:8180   (no password on loopback)"
echo "remote:  http://$HOST:8180        (login required)"
echo "login:   any username · password ($PW_SRC):"
echo "             $PW"
echo "git key: $KEY  (github auth: $KEY_OK)"
if [ "$NEW_KEY" = "1" ] || [ "$KEY_OK" = "no" ]; then
    echo
    echo "!! Register this PUBLIC key so the service can fetch/push private repos:"
    echo
    cat "$KEY.pub"
    echo
    echo "   GitHub → Settings → SSH and GPG keys → New SSH key (or a repo Deploy key,"
    echo "   tick 'Allow write access' to push), then re-run this script to re-verify."
fi
echo "========================================================"
