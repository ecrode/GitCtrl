# Windows service packaging (future)

Windows support is not implemented yet. The application code is OS-agnostic —
all platform-specific bits live in `platform_service.py` (data/log directories,
git environment). To add Windows:

1. Fill in the Windows branches already stubbed in `platform_service.py`
   (`%LOCALAPPDATA%\gitCtrl` for data/logs).
2. Package the daemon as a service using one of:
   - **WinSW** or **NSSM** — wrap `.venv\Scripts\python.exe server.py` as a
     Windows service (auto-start, restart on failure).
   - **Task Scheduler** — a logon-triggered task running the same command, which
     (like the macOS LaunchAgent) runs as the user so git reuses the user's
     credential manager / SSH keys.
3. Reuse `requirements.txt` and `server.py` unchanged.

No code is needed here for the macOS milestone.
