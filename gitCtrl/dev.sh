#!/bin/sh
# Check dependencies and run the gitCtrl server in the foreground for testing,
# BEFORE installing it as a launchd service.
#
#   sh dev.sh                 # http://127.0.0.1:8180
#   sh dev.sh --port 9000     # custom port
#   sh dev.sh --skip-tests    # don't run the unit tests first
#   sh dev.sh --reload        # auto-restart on Python source edits
#
# Ctrl-C to stop. When you're happy, install the background service with:
#   sh service/macos/install.sh
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
PORT=8180
HOST=127.0.0.1
RUN_TESTS=1
RELOAD=""

# --- parse args -----------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --port)  PORT="$2"; shift 2 ;;
        --host)  HOST="$2"; shift 2 ;;
        --skip-tests) RUN_TESTS=0; shift ;;
        --reload) RELOAD="--reload"; shift ;;
        -h|--help)
            sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }

echo "==> Checking dependencies"

# --- python3 --------------------------------------------------------------
if ! command -v python3 >/dev/null 2>&1; then
    fail "python3 not found. Install Python 3.9+ (e.g. 'brew install python')."
fi
PYVER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
echo "    python3 ... $PYVER"
python3 -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 9) else 1)' \
    || fail "Python 3.9+ required, found $PYVER."

# --- git ------------------------------------------------------------------
if ! command -v git >/dev/null 2>&1; then
    fail "git not found. Install it (e.g. 'brew install git' or Xcode CLT)."
fi
echo "    git ....... $(git --version | awk '{print $3}')"

# --- virtualenv + python deps --------------------------------------------
VENV="$DIR/.venv"
PY="$VENV/bin/python"
if [ ! -x "$PY" ]; then
    echo "==> Creating virtualenv at .venv"
    python3 -m venv "$VENV"
fi

# Install/upgrade requirements if anything is missing.
if ! "$PY" - <<'PY' >/dev/null 2>&1
import importlib.util as u, sys
mods = ["fastapi", "uvicorn", "watchdog"]
sys.exit(0 if all(u.find_spec(m) for m in mods) else 1)
PY
then
    echo "==> Installing Python dependencies"
    "$PY" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
    "$PY" -m pip install --quiet -r "$DIR/requirements.txt"
else
    echo "    python deps ... ok (fastapi, uvicorn, watchdog)"
fi

# --- unit tests -----------------------------------------------------------
if [ "$RUN_TESTS" -eq 1 ]; then
    echo "==> Running unit tests"
    "$PY" "$DIR/test_units.py" || fail "unit tests failed (use --skip-tests to bypass)."
fi

# --- run ------------------------------------------------------------------
echo "==> Starting gitCtrl at http://$HOST:$PORT  (Ctrl-C to stop)"
[ -n "$RELOAD" ] && echo "    auto-reload on source edits: ON"
exec "$PY" "$DIR/server.py" --host "$HOST" --port "$PORT" $RELOAD
