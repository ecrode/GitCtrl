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

# Make sure Homebrew git and system git are both reachable.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

exec "$PY" "$DIR/server.py" --host 127.0.0.1 --port 8180
