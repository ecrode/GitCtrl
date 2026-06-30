"""Tunable constants for the gitCtrl daemon."""
from __future__ import annotations

# Web server defaults. Localhost-only by default — the daemon shells out to git
# with the user's full credential access. To expose it (e.g. over Tailscale) set
# GITCTRL_HOST=0.0.0.0 AND a password (GITCTRL_PASSWORD or the data-dir 'secret'
# file); without a password a non-loopback bind is refused at startup. Remote
# clients then need HTTP Basic auth; loopback clients never do.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8180

# Watchdog debounce: refresh a repo this many seconds after the last fs event.
DEBOUNCE_SECONDS = 1.8

# Periodic background fetch interval (seconds).
FETCH_INTERVAL_SECONDS = 15 * 60

# Subprocess timeouts (seconds).
LOCAL_GIT_TIMEOUT = 15.0
NET_GIT_TIMEOUT = 60.0

# Max seconds uvicorn waits for in-flight requests / open WebSockets to close on
# shutdown before force-closing them. Bounds this so a restart (SIGTERM, e.g.
# `launchctl kickstart -k`) can't hang on the live /ws/status sockets.
GRACEFUL_SHUTDOWN_SECONDS = 3.0

# Max concurrent git subprocesses for bulk operations (fetch-all, sync-bulk).
MAX_CONCURRENT_GIT = 6

# Cap on detail-list sizes returned to the UI (uncommitted files, tree entries).
DETAIL_CAP = 1000

# Cap on counting ignored files on the home screen (huge trees).
IGNORED_COUNT_CAP = 50000

# Directory OR file names to treat as "allowed": excluded from BOTH the ignored
# and the untracked counts, and highlighted in blue (not red) in the tree
# explorer. Matched against any path component, so "build" matches build/ at any
# depth and ".DS_Store" matches the file anywhere.
#
# DEFAULT_WHITELIST_DIRS seeds the database on first run; WHITELIST_DIRS is the
# live, system-wide set (loaded from the DB at startup, editable via the UI).
DEFAULT_WHITELIST_DIRS = {"build", ".vscode"}
WHITELIST_DIRS = set(DEFAULT_WHITELIST_DIRS)

# Optional prefix applied when suggesting a branch name from version.txt.
# Empty by default: the suggested name is just the version (e.g. "1.4.2"), and
# when version.txt is absent/unchanged it falls back to the current branch name.
VERSION_BRANCH_PREFIX = ""

# Compare working-tree version.txt against origin's upstream instead of the
# local branch HEAD when suggesting a branch name.
VERSION_COMPARE_AGAINST_UPSTREAM = False
