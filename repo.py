"""Per-repository operations: run git, update the cache, build UI payloads.

These functions do the git<->db work for one repo. Locking, the registry and
the background loops live in manager.py.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Optional

import db
import gitops


async def refresh_status(repo_row: dict, mark_changed: bool = False) -> dict:
    """Recompute local git status for a repo and persist it. Returns the payload.

    ``mark_changed`` is set when the refresh was triggered by a filesystem event,
    so "recently modified" sorting reflects real activity (not just the folder's
    own mtime, which doesn't bump on deep edits).
    """
    repo_id = repo_row["id"]
    path = repo_row["path"]
    fields: dict = {"last_status_at": time.time()}

    # Track directory modification time for sort-by-recent.
    if mark_changed:
        fields["modified_at"] = time.time()
    else:
        try:
            fields["modified_at"] = Path(path).stat().st_mtime
        except OSError:
            pass

    if not Path(path).exists() or not await gitops.is_work_tree(path):
        fields.update({"is_git": 0, "out_of_sync": 0})
        await asyncio.to_thread(db.update_state, repo_id, **fields)
        return await build_payload(repo_id)

    st = await gitops.status(path)
    # Base "modified" on real content changes (numstat), so a re-save with no
    # changes — or a filemode-only change — does not count as modified.
    changed = await gitops.changed_files(path)
    origin = await gitops.origin_url(path)
    ignored = await gitops.ignored_count(path)

    vfile = Path(path) / "version.txt"
    version_txt: Optional[str] = None
    try:
        if vfile.is_file():
            version_txt = vfile.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        version_txt = None

    # Exclude whitelisted directory names from the untracked count too.
    untracked_list = [u for u in st["untracked"] if not gitops._is_whitelisted(u["path"])]
    untracked = len(untracked_list)
    modified = len(changed)
    staged = len(st["staged"])
    dirty = bool(untracked or modified or staged or st["unmerged"])
    out_of_sync = dirty or st["ahead"] > 0 or st["behind"] > 0

    fields.update({
        "is_git": 1,
        "origin_url": origin,
        "current_branch": st["current_branch"],
        "head_sha": st["head_sha"],
        "detached": 1 if st["detached"] else 0,
        "upstream": st["upstream"],
        "ahead": st["ahead"],
        "behind": st["behind"],
        "untracked_count": untracked,
        "modified_count": modified,
        "staged_count": staged,
        "ignored_count": ignored,
        "out_of_sync": 1 if out_of_sync else 0,
        "has_commits": 1 if st["has_commits"] else 0,
        "version_txt": version_txt,
    })
    await asyncio.to_thread(db.update_state, repo_id, **fields)
    return await build_payload(repo_id)


async def do_fetch(repo_row: dict) -> dict:
    """Fetch from origin and recompute remote-branch distances. Returns the payload."""
    repo_id = repo_row["id"]
    path = repo_row["path"]

    if not await gitops.is_work_tree(path) or await gitops.origin_url(path) is None:
        await asyncio.to_thread(db.update_state, repo_id,
                                last_fetch_error="no origin", last_fetch_at=time.time())
        return await build_payload(repo_id)

    try:
        await gitops.fetch(path)
    except gitops.GitError as e:
        await asyncio.to_thread(db.update_state, repo_id,
                                last_fetch_error=e.stderr or str(e), last_fetch_at=time.time())
        return await build_payload(repo_id)

    branches = await gitops.remote_branches(path)
    upstream = await gitops.current_upstream(path)
    head_ok = await gitops.has_commits(path)
    st = await gitops.status(path)
    detached = st["detached"]

    for b in branches:
        if head_ok and not detached:
            left, right = await gitops.ahead_behind(path, b["ref"])
            b["ahead_of_head"] = left   # commits the branch has that HEAD lacks
            b["behind_head"] = right    # commits HEAD has that the branch lacks
        else:
            b["ahead_of_head"] = 1 if head_ok else 0
            b["behind_head"] = 0
        b["is_current"] = (upstream == f"origin/{b['name']}")

    await asyncio.to_thread(db.replace_remote_branches, repo_id, branches)
    await asyncio.to_thread(db.update_state, repo_id,
                            last_fetch_at=time.time(), last_fetch_error=None)
    # Recompute behind/ahead vs upstream too (a fetch may change it).
    await refresh_status(repo_row)
    return await build_payload(repo_id)


def _latest_branch(branches: list[dict]) -> Optional[str]:
    """The remote branch with the newest commit (used as the default sync target)."""
    dated = [b for b in branches if b.get("committed_at") is not None]
    if dated:
        return max(dated, key=lambda b: b["committed_at"])["name"]
    return branches[0]["name"] if branches else None


async def build_payload(repo_id: int) -> dict:
    repo_row = await asyncio.to_thread(db.get_repo, repo_id)
    if repo_row is None:
        return {}
    state = await asyncio.to_thread(db.get_state, repo_id) or {}
    branches = await asyncio.to_thread(db.get_remote_branches, repo_id)
    latest = _latest_branch(branches)
    has_updates = any(b.get("ahead_of_head", 0) > 0 for b in branches)

    return {
        "id": repo_id,
        "path": repo_row["path"],
        "label": repo_row["label"],
        "enabled": bool(repo_row["enabled"]),
        "notes": repo_row["notes"] or "",
        "added_at": repo_row["added_at"],
        "origin_url": state.get("origin_url"),
        "current_branch": state.get("current_branch"),
        "head_sha": state.get("head_sha"),
        "detached": bool(state.get("detached")),
        "upstream": state.get("upstream"),
        "ahead": state.get("ahead", 0),
        "behind": state.get("behind", 0),
        "untracked_count": state.get("untracked_count", 0),
        "modified_count": state.get("modified_count", 0),
        "staged_count": state.get("staged_count", 0),
        "ignored_count": state.get("ignored_count", 0),
        "out_of_sync": bool(state.get("out_of_sync")),
        "has_commits": bool(state.get("has_commits", 1)),
        "is_git": bool(state.get("is_git", 1)),
        "version_txt": state.get("version_txt"),
        "last_status_at": state.get("last_status_at"),
        "modified_at": state.get("modified_at"),
        "last_fetch_at": state.get("last_fetch_at"),
        "last_fetch_error": state.get("last_fetch_error"),
        "refreshing": bool(state.get("refreshing")),
        "latest_branch": latest,
        "has_remote_updates": has_updates,
        "remote_branches": [
            {
                "name": b["name"],
                "sha": b["sha"],
                "committed_at": b["committed_at"],
                "ahead_of_head": b["ahead_of_head"],
                "behind_head": b["behind_head"],
                "is_current": bool(b["is_current"]),
            }
            for b in branches
        ],
    }
