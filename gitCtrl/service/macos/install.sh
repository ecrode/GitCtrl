#!/bin/sh
# Install gitCtrl as a macOS launchd service. Two modes:
#
#   sh service/macos/install.sh                 # LaunchAgent: starts at LOGIN,
#                                               # binds 127.0.0.1, no password.
#
#   sudo sh service/macos/install.sh --system   # LaunchDaemon: starts at BOOT,
#                                               # before login; binds 0.0.0.0 and
#                                               # requires a web password for
#                                               # non-loopback (Tailscale) access.
#
# Uninstall either with:  sudo sh service/macos/install.sh uninstall
#
# --system options (env vars):
#   GITCTRL_PASSWORD  web password (prompted if unset)
#   GITCTRL_HOST      bind host (default 0.0.0.0)
#   GITCTRL_SSH_KEY   passphraseless SSH key for git ops before login (optional)
set -e

DIR="$(cd "$(dirname "$0")/../.." && pwd)"
LABEL="com.eugenebright.gitctrl"
AGENT_PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SYSTEM_PLIST="/Library/LaunchDaemons/$LABEL.plist"

# --- uninstall (handles both agent and daemon installs) -------------------
if [ "$1" = "uninstall" ]; then
    REAL_USER="${SUDO_USER:-$(id -un)}"
    UID_NUM="$(id -u "$REAL_USER")"
    REAL_HOME="$(eval echo "~$REAL_USER")"
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    launchctl bootout "system/$LABEL" 2>/dev/null || true
    rm -f "$REAL_HOME/Library/LaunchAgents/$LABEL.plist"
    [ -w /Library/LaunchDaemons ] && rm -f "$SYSTEM_PLIST" 2>/dev/null || true
    echo "uninstalled $LABEL"
    exit 0
fi

# Ensure the venv exists (using the project's requirements).
if [ ! -x "$DIR/.venv/bin/python" ]; then
    echo "Creating virtualenv…"
    python3 -m venv "$DIR/.venv"
    "$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"
fi

# --- system / LaunchDaemon mode (boot, pre-login, network + password) -----
if [ "$1" = "--system" ] || [ "$1" = "system" ]; then
    if [ "$(id -u)" != "0" ]; then
        echo "system install needs root: sudo sh service/macos/install.sh --system" >&2
        exit 1
    fi
    REAL_USER="${SUDO_USER:-$(id -un)}"
    REAL_HOME="$(eval echo "~$REAL_USER")"
    UID_NUM="$(id -u "$REAL_USER")"
    HOST="${GITCTRL_HOST:-0.0.0.0}"
    SSHKEY="${GITCTRL_SSH_KEY:-}"

    DATA_DIR="$REAL_HOME/Library/Application Support/gitCtrl"
    SECRET="$DATA_DIR/secret"
    LOG_DIR="$REAL_HOME/Library/Logs/gitCtrl"

    # Collect the web password (required for non-loopback exposure).
    if [ -n "$GITCTRL_PASSWORD" ]; then
        PW="$GITCTRL_PASSWORD"
    else
        printf "Set gitCtrl web password: "
        stty -echo 2>/dev/null || true
        read PW
        stty echo 2>/dev/null || true
        printf "\n"
    fi
    if [ -z "$PW" ]; then
        echo "empty password — aborting (a non-loopback bind needs one)." >&2
        exit 1
    fi

    install -d -o "$REAL_USER" "$DATA_DIR" "$LOG_DIR"
    printf '%s' "$PW" > "$SECRET"
    chown "$REAL_USER" "$SECRET"
    chmod 600 "$SECRET"

    # Render the daemon plist into /Library/LaunchDaemons (root-owned).
    sed -e "s|__PROJECT_DIR__|$DIR|g" \
        -e "s|__HOME__|$REAL_HOME|g" \
        -e "s|__USER__|$REAL_USER|g" \
        -e "s|__HOST__|$HOST|g" \
        -e "s|__SSHKEY__|$SSHKEY|g" \
        "$DIR/service/macos/$LABEL.daemon.plist" > "$SYSTEM_PLIST"
    chown root:wheel "$SYSTEM_PLIST"
    chmod 644 "$SYSTEM_PLIST"

    # Avoid running both: tear down any per-user LaunchAgent first.
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    rm -f "$AGENT_PLIST"

    # Reload the daemon. bootout is async — immediately re-bootstrapping a label
    # that launchd is still draining returns "5: Input/output error", so wait for
    # teardown and retry the bootstrap.
    launchctl bootout "system/$LABEL" 2>/dev/null || true
    i=0
    while launchctl print "system/$LABEL" >/dev/null 2>&1 && [ "$i" -lt 50 ]; do
        sleep 0.2; i=$((i + 1))
    done
    i=0
    until launchctl bootstrap system "$SYSTEM_PLIST" 2>/dev/null; do
        i=$((i + 1))
        if [ "$i" -ge 10 ]; then
            echo "launchctl bootstrap failed after retries; try manually:" >&2
            echo "  sudo launchctl bootout system/$LABEL; sudo launchctl bootstrap system $SYSTEM_PLIST" >&2
            exit 1
        fi
        sleep 0.5
    done
    launchctl enable "system/$LABEL"

    echo "installed $LABEL as a LaunchDaemon (starts at boot, before login)"
    echo "listening on $HOST:8180 — remote access requires the web password"
    echo "secret: $SECRET (chmod 600)"
    echo "logs: $LOG_DIR/"
    [ -z "$SSHKEY" ] && echo "note: no GITCTRL_SSH_KEY set — git fetch/push before login will fail until you add a passphraseless key."
    exit 0
fi

# --- default / LaunchAgent mode (login, loopback, unchanged) --------------
UID_NUM="$(id -u)"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/gitCtrl"

sed -e "s|__PROJECT_DIR__|$DIR|g" -e "s|__HOME__|$HOME|g" \
    "$DIR/service/macos/$LABEL.plist" > "$AGENT_PLIST"

launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$AGENT_PLIST"
launchctl enable "gui/$UID_NUM/$LABEL"

echo "installed $LABEL (LaunchAgent, starts at login)"
echo "gitCtrl is now running at http://127.0.0.1:8180"
echo "logs: $HOME/Library/Logs/gitCtrl/"
