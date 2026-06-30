"""RepoManager: in-memory registry, per-repo locking, refresh orchestration,
the watchdog wiring and the periodic background fetch loop.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Optional

import config
import db
import gitops
import repo as repo_ops


class RepoManager:
    def __init__(self, ring) -> None:
        self.ring = ring
        self._locks: dict[int, asyncio.Lock] = {}
        self.watcher = None
        self._fetch_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # --- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        from watcher import Watcher
        self.watcher = Watcher(self.request_refresh, self._loop)
        self.watcher.start()
        for row in await asyncio.to_thread(db.list_repos):
            if row["enabled"]:
                self.watcher.watch(row["id"], row["path"])
        # Initial status pass (no network), then fetch in the background.
        await self.refresh_all(fetch=False)
        self._fetch_task = asyncio.create_task(self._fetch_loop())

    async def stop(self) -> None:
        if self._fetch_task is not None:
            self._fetch_task.cancel()
            try:
                await self._fetch_task
            except asyncio.CancelledError:
                pass
            self._fetch_task = None
        if self.watcher is not None:
            self.watcher.stop()
            self.watcher = None

    def _lock_for(self, repo_id: int) -> asyncio.Lock:
        lock = self._locks.get(repo_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[repo_id] = lock
        return lock

    async def _broadcast(self, payload: dict) -> None:
        if payload:
            self.ring.publish(payload)

    # --- watcher callback -------------------------------------------------

    def request_refresh(self, repo_id: int) -> None:
        """Called (on the loop) by the watcher after its debounce window."""
        asyncio.create_task(self._safe_refresh(repo_id))

    async def _safe_refresh(self, repo_id: int) -> None:
        try:
            await self.refresh(repo_id, changed=True)
        except Exception:
            pass

    # --- refresh / fetch --------------------------------------------------

    async def refresh(self, repo_id: int, fetch: bool = False,
                      changed: bool = False) -> Optional[dict]:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            return None
        async with self._lock_for(repo_id):
            if fetch:
                await asyncio.to_thread(db.update_state, repo_id, refreshing=1)
                await self._broadcast(await repo_ops.build_payload(repo_id))
                try:
                    payload = await repo_ops.do_fetch(row)
                finally:
                    await asyncio.to_thread(db.update_state, repo_id, refreshing=0)
                payload = await repo_ops.build_payload(repo_id)
            else:
                payload = await repo_ops.refresh_status(row, mark_changed=changed)
        await self._broadcast(payload)
        return payload

    async def refresh_all(self, fetch: bool = False) -> list[dict]:
        rows = await asyncio.to_thread(db.list_repos)
        sem = asyncio.Semaphore(config.MAX_CONCURRENT_GIT)

        async def one(row):
            if fetch and not row["enabled"]:
                return await repo_ops.build_payload(row["id"])
            async with sem:
                try:
                    return await self.refresh(row["id"], fetch=fetch)
                except Exception:
                    return await repo_ops.build_payload(row["id"])

        return [p for p in await asyncio.gather(*(one(r) for r in rows)) if p]

    async def _fetch_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(config.FETCH_INTERVAL_SECONDS)
                await self.refresh_all(fetch=True)
        except asyncio.CancelledError:
            pass

    # --- registry mutations ----------------------------------------------

    @staticmethod
    def _normalize(path: str) -> str:
        return str(Path(path).expanduser().resolve())

    async def _register(self, path: str) -> dict:
        label = Path(path).name or path
        repo_id = await asyncio.to_thread(db.add_repo, path, label)
        if self.watcher is not None:
            self.watcher.watch(repo_id, path)
        row = await asyncio.to_thread(db.get_repo, repo_id)
        await self.refresh(repo_id, fetch=False)
        # Kick off a fetch in the background so add() returns quickly.
        asyncio.create_task(self._safe_fetch(repo_id))
        return await repo_ops.build_payload(repo_id)

    async def _safe_fetch(self, repo_id: int) -> None:
        try:
            await self.refresh(repo_id, fetch=True)
        except Exception:
            pass

    async def add_existing(self, path: str) -> dict:
        path = self._normalize(path)
        if not Path(path).is_dir():
            raise ValueError(f"path does not exist: {path}")
        if not await gitops.is_work_tree(path):
            raise ValueError(f"not a git repository: {path}")
        if await asyncio.to_thread(db.get_repo_by_path, path):
            raise ValueError("directory is already tracked")
        return await self._register(path)

    async def add_with_origin(self, path: str, origin_url: str) -> dict:
        path = self._normalize(path)
        if not Path(path).is_dir():
            raise ValueError(f"path does not exist: {path}")
        if not await gitops.is_work_tree(path):
            raise ValueError(f"not a git repository: {path}")
        if await asyncio.to_thread(db.get_repo_by_path, path):
            raise ValueError("directory is already tracked")
        if await gitops.origin_url(path) is not None:
            await gitops.remote_set_url(path, origin_url)
        else:
            await gitops.remote_add(path, origin_url)
        return await self._register(path)

    async def clone(self, path: str, origin_url: str) -> dict:
        path = self._normalize(path)
        target = Path(path)
        if target.exists() and any(target.iterdir()):
            raise ValueError("target directory is not empty")
        if await asyncio.to_thread(db.get_repo_by_path, path):
            raise ValueError("directory is already tracked")
        await gitops.clone(origin_url, path)
        return await self._register(path)

    async def remove(self, repo_id: int) -> None:
        if self.watcher is not None:
            self.watcher.unwatch(repo_id)
        await asyncio.to_thread(db.remove_repo, repo_id)
        self._locks.pop(repo_id, None)

    async def update(self, repo_id: int, **fields) -> Optional[dict]:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            return None
        await asyncio.to_thread(db.update_repo, repo_id, **fields)
        if "enabled" in fields and self.watcher is not None:
            new_row = await asyncio.to_thread(db.get_repo, repo_id)
            if new_row["enabled"]:
                self.watcher.watch(repo_id, new_row["path"])
            else:
                self.watcher.unwatch(repo_id)
        return await repo_ops.build_payload(repo_id)

    # --- git actions ------------------------------------------------------

    async def push(self, repo_id: int, *, commit_message: Optional[str],
                   new_branch: bool, branch_name: Optional[str]) -> dict:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        path = row["path"]
        async with self._lock_for(repo_id):
            dirty = await gitops.is_dirty(path)
            # All working changes must be committed before pushing.
            if dirty and not commit_message:
                raise ValueError("There are uncommitted changes — enter a commit "
                                 "message so they are committed before pushing.")
            if new_branch:
                if not branch_name:
                    raise ValueError("branch_name required for a new branch")
                if not await gitops.check_ref_format(branch_name):
                    raise ValueError(f"invalid branch name: {branch_name}")
                # Switch to the new branch FIRST so the commit lands there (the
                # working tree comes along), leaving the current branch untouched.
                await gitops.create_branch(path, branch_name)
            if dirty:
                await gitops.commit_all(path, commit_message)
            if new_branch:
                await gitops.push_set_upstream(path, branch_name)
            else:
                await gitops.push_current(path)
            payload = await repo_ops.refresh_status(row)
        await self._broadcast(payload)
        return payload

    async def set_origin(self, repo_id: int, url: str) -> dict:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        url = url.strip()
        if not url:
            raise ValueError("origin URL is required")
        path = row["path"]
        async with self._lock_for(repo_id):
            if await gitops.origin_url(path) is not None:
                await gitops.remote_set_url(path, url)
            else:
                await gitops.remote_add(path, url)
            payload = await repo_ops.refresh_status(row)
        await self._broadcast(payload)
        # Pick up branches from the new origin in the background.
        asyncio.create_task(self._safe_fetch(repo_id))
        return payload

    async def sync(self, repo_id: int, branch: str) -> dict:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        path = row["path"]
        async with self._lock_for(repo_id):
            if await gitops.is_dirty(path):
                raise PermissionError("working tree is dirty; commit, stash or discard first")
            await gitops.sync_to_branch(path, branch)
            payload = await repo_ops.refresh_status(row)
        await self._broadcast(payload)
        return payload

    async def suggested_branch(self, repo_id: int) -> dict:
        import version_branch
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        st = await gitops.status(row["path"])
        return await version_branch.suggest(row["path"], st)

    async def tree(self, repo_id: int, subpath: str) -> list[dict]:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        return await gitops.ignored_tree(row["path"], subpath)

    async def browse(self, path: str) -> dict:
        """List sub-directories of a path for the directory-picker UI."""
        return await asyncio.to_thread(self._browse_sync, path)

    @staticmethod
    def _browse_sync(path: str) -> dict:
        from pathlib import Path as _P
        base = _P(path).expanduser() if path else _P.home()
        try:
            base = base.resolve()
        except OSError:
            raise ValueError("invalid path")
        if not base.is_dir():
            raise ValueError(f"not a directory: {base}")
        import os as _os
        entries = []
        try:
            for e in _os.scandir(base):
                if e.name.startswith("."):
                    continue
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                full = base / e.name
                try:
                    mtime = e.stat(follow_symlinks=False).st_mtime
                except OSError:
                    mtime = 0
                entries.append({
                    "name": e.name,
                    "path": str(full),
                    "is_git": (full / ".git").exists(),
                    "mtime": mtime,
                })
        except PermissionError:
            raise ValueError(f"permission denied: {base}")
        entries.sort(key=lambda x: x["name"].lower())
        parent = str(base.parent) if base.parent != base else None
        return {"path": str(base), "parent": parent,
                "home": str(_P.home()), "entries": entries}

    async def uncommitted(self, repo_id: int) -> dict:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        st = await gitops.status(row["path"])
        changed = await gitops.changed_files(row["path"])  # real content changes
        untracked = [u for u in st["untracked"] if not gitops._is_whitelisted(u["path"])]
        cap = config.DETAIL_CAP
        return {
            "staged": st["staged"][:cap],
            "modified": changed[:cap],
            "untracked": untracked[:cap],
            "unmerged": st["unmerged"][:cap],
            "truncated": (len(changed) > cap or len(untracked) > cap
                          or len(st["staged"]) > cap),
        }

    async def file_diff(self, repo_id: int, file: str, staged: bool = False) -> str:
        row = await asyncio.to_thread(db.get_repo, repo_id)
        if row is None:
            raise ValueError("unknown repo")
        return await gitops.diff_file(row["path"], file, staged)
