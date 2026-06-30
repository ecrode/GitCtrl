# gitCtrl

A local web control panel + background daemon for managing many local **git working
directories** from a single page. Track directories, watch them for out-of-sync state,
review diffs, push changes (optionally into a new branch), and sync to the latest remote
branches — all from `http://127.0.0.1:8180`.

Runs as a macOS **launchd** service (Windows planned). It shells out to the system `git`
CLI and reuses your existing **SSH keys / credential helpers** — no credentials are ever
stored. The server binds to `127.0.0.1` by default; it can be exposed beyond loopback (e.g. over
Tailscale), but only **with a password** — see [Security](#security).

---

## Features

- **Track directories** in a local SQLite database:
  - add an existing repo, add an origin to a local repo, or clone a remote into an empty dir;
  - a built-in **server-side directory browser** with **multi-select bulk add** and sort by
    name / most-recently-modified.
- **Live monitoring** via the `watchdog` library (debounced) + `git status`: per-directory
  origin URL, current branch, ahead/behind counts, and uncommitted state.
- **Accurate "modified" detection** — based on real content diffs (`git diff --numstat`), so a
  no-op re-save or a filemode-only change is **not** counted as modified.
- **Per-file diff view** — expand any modified/staged file to see its colorized unified diff.
- **Git-ignored tree explorer** — a lazy folder tree where ignored files/dirs are **red**,
  directories that merely *contain* ignored files are **pink**, whitelisted names are **blue**,
  and clean entries are normal.
- **System-wide whitelist** of directory **or file** names (e.g. `build`, `.vscode`,
  `node_modules`, `.DS_Store`) — excluded from both the **ignored** and **untracked** counts,
  shown blue in the tree. Editable in **Settings**, persisted in the database.
- **Push** with a commit message; optionally into a **new branch**:
  - all working changes are committed *before* pushing;
  - the new branch is created first, so your current branch is left untouched;
  - the branch name is prepopulated from `version.txt` when it differs from the current branch.
- **Edit/set the origin URL** for any tracked directory.
- **Remote checks** on page visit *and* on a periodic background timer (`git fetch --prune`):
  branches ahead of your checkout are flagged.
- **Sync to a branch** — per-directory dropdown (defaults to the latest remote branch) plus
  multi-checkbox **bulk sync**. Sync is fast-forward-only, so it never creates a surprise merge.
- **Live UI** over WebSocket; sort the directory list by name or recently-modified.
- **Hot reload** — `POST /api/reload` (or `sh reload.sh`) re-execs the server in place to pick
  up code edits without a manual restart.

---

## Quick start (development)

```sh
git clone https://github.com/ecrode/GitCtrl.git gitctrl
cd gitctrl
sh dev.sh                 # checks deps, runs unit tests, serves http://127.0.0.1:8180
```

Other options:

```sh
sh dev.sh --port 9000     # custom port
sh dev.sh --reload        # auto-restart on source edits
sh dev.sh --skip-tests    # skip the unit-test gate
```

On macOS you can also double-click **`dev.command`** to launch it in Terminal.

Run the unit tests directly:

```sh
.venv/bin/python test_units.py
```

---

## Run as a service (macOS)

**Default — LaunchAgent (starts at login, loopback only):**

```sh
sh service/macos/install.sh            # install + start the LaunchAgent
sh service/macos/install.sh uninstall  # remove it
```

It auto-starts at login, restarts on crash, and logs to `~/Library/Logs/gitCtrl/`.

Useful launchctl commands:

```sh
launchctl kickstart -k gui/$(id -u)/com.eugenebright.gitctrl   # restart
launchctl bootout    gui/$(id -u)/com.eugenebright.gitctrl     # stop
```

**Boot-time + remote — LaunchDaemon (starts at boot *before login*, password-protected):**

The easiest path is the **one-shot setup/update script** — run it as your normal user (it `sudo`s
itself for the privileged step). It is idempotent: the first run installs; re-running updates in
place, reusing your password and deploy key, reinstalling deps, re-rendering the plist, and
restarting. It also generates a passphraseless deploy key and prints the public key to register.

```sh
sh service/macos/setup.sh             # set up / update the system service
sh service/macos/setup.sh --pull      # git-pull the project first, then update
sh service/macos/setup.sh --status    # show current state, change nothing
sh service/macos/setup.sh --uninstall # remove the service
```

Or drive the lower-level installer directly:

```sh
sudo sh service/macos/install.sh --system     # prompts for a web password
sudo sh service/macos/install.sh uninstall    # remove it
```

This installs a **LaunchDaemon** in `/Library/LaunchDaemons` (system domain), so gitCtrl runs at
boot without anyone logged in, binds `0.0.0.0:8180`, and requires the password for any
**non-loopback** request (local loopback access stays password-free). Options via env vars:

```sh
sudo GITCTRL_PASSWORD=… GITCTRL_HOST=0.0.0.0 \
     GITCTRL_SSH_KEY=$HOME/.ssh/gitctrl_deploy \
     sh service/macos/install.sh --system
```

The password is stored in `~/Library/Application Support/gitCtrl/secret` (chmod 600), **not** in
the plist. Manage it with:

```sh
sudo launchctl kickstart -k system/com.eugenebright.gitctrl   # restart
sudo launchctl print       system/com.eugenebright.gitctrl    # status / domain
```

> **Pre-login credentials.** Before anyone logs in there is no ssh-agent and no unlocked login
> keychain, so **remote git ops (fetch/push/sync/clone) will fail** unless you point the daemon at
> a **passphraseless** SSH key via `GITCTRL_SSH_KEY` (or a `~/.git-credentials` PAT for HTTPS
> remotes). Local status monitoring works regardless. If you only need to *view* status remotely
> before login, no key is required.

> **Exposing over Tailscale.** `0.0.0.0` + the required password is the portable setup; Tailscale's
> WireGuard transport encrypts the connection end-to-end, so HTTP Basic needs no extra TLS. Tighten
> it further with the macOS firewall, Tailscale ACLs, or by keeping the bind at `127.0.0.1` and
> running `tailscale serve` instead.

After editing the code, reload the running server without a restart:

```sh
sh reload.sh            # default 127.0.0.1:8180
sh reload.sh 9000       # custom port
```

---

## Persistence

Tracked directories and settings live in SQLite at
`~/Library/Application Support/gitCtrl/gitctrl.db` (WAL, `synchronous=FULL`), so committed
changes survive a hard reboot. Schema changes are applied as additive migrations on startup —
upgrading the code never recreates or wipes the database.

Point at a different database (used by the test suite so it never touches your real data):

```sh
GITCTRL_DB=/tmp/throwaway.db .venv/bin/python server.py
```

---

## Configuration

| Where | What |
|---|---|
| `config.py` | Port (default **8180**), debounce window, fetch interval, timeouts, caps, default whitelist. |
| `GITCTRL_DB` env var | Override the database path. |
| `GITCTRL_HOST` env var | Bind host (e.g. `0.0.0.0` to expose). Non-loopback requires a password. |
| `GITCTRL_PASSWORD` env var | Web password for non-loopback access (or the `secret` file in the data dir). |
| `GITCTRL_SSH_KEY` / `GITCTRL_GIT_SSH_KEY` | Passphraseless SSH key for git ops before login (daemon mode). |
| Settings (UI) | System-wide whitelist of directory/file names (persisted). |
| `--host` / `--port` | CLI overrides for `server.py`. |

---

## Architecture

| File | Responsibility |
|---|---|
| `server.py` | FastAPI app: REST under `/api/*`, `/ws/status`, lifespan, `main()`. |
| `manager.py` | Registry, per-repo `asyncio.Lock`, refresh orchestration, periodic fetch, git actions. |
| `repo.py` | Builds the status payload for one repo (git → DB → UI). |
| `gitops.py` | Async wrappers around the `git` CLI (argv only, fail-fast network env) + pure parsers. |
| `watcher.py` | One `watchdog` observer, `.git/`-filtered, debounced, thread-safe loop bridge. |
| `db.py` | SQLite schema + CRUD (source-of-truth `repos` + rebuildable caches + `settings`). |
| `version_branch.py` | `version.txt` diff + branch-name suggestion (pure, unit-tested). |
| `events.py` | `StatusRing` WebSocket fan-out. |
| `platform_service.py` | The only OS-specific module (paths, git env). |
| `config.py` | Tunables. |
| `web/` | Vanilla-JS UI (no build step). |
| `service/` | launchd packaging (macOS) + a Windows placeholder. |

---

## REST API (selected)

| Method & path | Purpose |
|---|---|
| `GET /api/repos` | List tracked repos with status. |
| `POST /api/repos` | Add one (`mode`: `existing` / `add-origin` / `clone`). |
| `POST /api/repos/bulk` | Add several existing repos at once. |
| `POST /api/repos/{id}/refresh` · `/fetch` · `POST /api/fetch-all` | Refresh status / fetch. |
| `GET /api/repos/{id}/uncommitted` · `/diff` · `/tree` | Detail views. |
| `POST /api/repos/{id}/push` | Commit + push (current or new branch). |
| `POST /api/repos/{id}/sync` · `POST /api/sync-bulk` | Fast-forward sync. |
| `POST /api/repos/{id}/origin` | Set/edit the origin URL. |
| `GET /api/settings` · `PUT /api/settings/whitelist` | Read / update the whitelist. |
| `POST /api/reload` | Re-exec the server to pick up code changes. |
| `GET /ws/status` | Live status stream. |

---

## Security

The daemon runs git with your credentials and can browse your filesystem, so **by default it
binds to `127.0.0.1` only** and the LaunchAgent runs as your user to inherit your ssh-agent /
login keychain / `~/.gitconfig`.

If you expose it beyond loopback (`GITCTRL_HOST=0.0.0.0`, e.g. for Tailscale or behind a reverse
proxy), a **password is mandatory** — set `GITCTRL_PASSWORD` or create the `secret` file in the
data dir. With a password set:

- **Loopback** clients (`127.0.0.1` / `::1`) are never challenged — local use stays frictionless.
- **Every other** client must sign in at **`/login`** (any username, the configured password) and
  is then carried by a **session cookie** (`gitctrl_session`) — a stateless HMAC token signed from
  the password, valid 30 days, `HttpOnly` + `SameSite=Lax`, `Secure` when reached over HTTPS.
  Changing the password invalidates every outstanding session. `POST /logout` clears it.
- The cookie is enforced for the REST API, static files, **and** the `/ws/status` WebSocket
  (browsers send it on the same-origin upgrade). HTTP Basic credentials are still *accepted* for
  curl/scripts, but never *challenged*, so browsers never show a native popup.
- Starting with a non-loopback `--host`/`GITCTRL_HOST` and **no** password is **refused** at
  startup — unauthenticated network exposure can't happen by accident.

Run it only over a trusted transport — Tailscale/WireGuard, a VPN, or an HTTPS reverse proxy. The
cookie auth is designed to sit behind **nginx**: cookies pass through by default, so terminate TLS
and forward as usual (set `X-Forwarded-Proto $scheme` so the cookie is marked `Secure`, and add the
WebSocket upgrade headers for `/ws/status`). No `auth_basic` in nginx is needed.

---

## Requirements

- Python 3.9+
- The system `git` CLI (2.x)
- `fastapi`, `uvicorn[standard]`, `watchdog` (see `requirements.txt`)
