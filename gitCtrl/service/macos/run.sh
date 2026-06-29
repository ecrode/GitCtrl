#!/bin/sh
# Launch the gitCtrl daemon using the project's virtualenv.
#
# Kept separate from the launchd plist so the plist stays stable and this script
# can set up PATH/env so git, ssh-agent and the keychain credential helper are
# reachable when launchd starts us at login.
set -e

DIR="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$DIR/.venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "virtualenv not found at $PY — create it with:" >&2
  echo "  python3 -m venv $DIR/.venv && $DIR/.venv/bin/pip install -r $DIR/requirements.txt" >&2
  exit 1
fi

# Make sure Homebrew git, system git, and the Tailscale CLI are reachable.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

# Bind host: defaults to loopback, but the LaunchDaemon plist sets GITCTRL_HOST
# (typically 0.0.0.0) to expose it over Tailscale. A non-loopback host requires a
# password — GITCTRL_PASSWORD or the data-dir 'secret' file — or server.py exits.
exec "$PY" "$DIR/server.py" --host "${GITCTRL_HOST:-127.0.0.1}" --port 8180
