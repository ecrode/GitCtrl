"""version.txt comparison + new-branch-name suggestion.

The pure functions (``normalize_version``, ``sanitize_ref``, ``decide``) take
plain values so they can be unit-tested without a repository. ``suggest`` is the
async entry point that gathers git state and applies them.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

import config
import gitops

# Reasons surfaced to the UI for an explanatory hint.
REASON_VERSION_CHANGED = "version-changed"
REASON_VERSION_NEW = "version-new"
REASON_UNCHANGED = "unchanged"
REASON_NO_VERSION = "no-version-file"
REASON_DETACHED = "detached"


def normalize_version(raw: Optional[str]) -> Optional[str]:
    """Trim BOM/whitespace and take the first non-empty line."""
    if raw is None:
        return None
    raw = raw.lstrip("﻿")
    for line in raw.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def sanitize_ref(text: str) -> str:
    """Turn an arbitrary version string into a git-ref-safe fragment."""
    # Replace characters illegal in ref names (and whitespace) with '-'.
    text = re.sub(r"[\x00-\x20~^:?*\[\\\s]", "-", text)
    text = text.replace("..", "-").replace("@{", "-")
    text = re.sub(r"-+", "-", text).strip("-./")
    if text.endswith(".lock"):
        text = text[: -len(".lock")]
    return text


def disambiguate(name: str, existing: set[str]) -> str:
    if name not in existing:
        return name
    i = 2
    while f"{name}-{i}" in existing:
        i += 1
    return f"{name}-{i}"


def decide(*, v_work: Optional[str], v_head: Optional[str], detached: bool,
           current_branch: Optional[str], existing: set[str],
           prefix: str = config.VERSION_BRANCH_PREFIX) -> dict:
    """Return {'suggested': str, 'reason': str} for the new-branch field."""
    # When the version changed, suggest the version (optionally prefixed).
    # Otherwise fall back to the current branch name itself — no work/ prefix.
    if not detached and v_work is not None:
        differs = v_head is None or v_work != v_head
        if differs:
            frag = sanitize_ref(v_work)
            if frag:
                suggested = disambiguate(f"{prefix}{frag}", existing)
                reason = REASON_VERSION_NEW if v_head is None else REASON_VERSION_CHANGED
                return {"suggested": suggested, "reason": reason}

    if detached:
        return {"suggested": sanitize_ref(current_branch or "detached"),
                "reason": REASON_DETACHED}
    reason = REASON_UNCHANGED if v_work is not None else REASON_NO_VERSION
    return {"suggested": current_branch or "", "reason": reason}


async def suggest(path: str, status: dict) -> dict:
    """Async entry: read working-tree + committed version.txt, then decide.

    ``status`` is a parsed status dict (see gitops.parse_status_v2).
    """
    detached = status.get("detached", False)
    current_branch = status.get("current_branch")

    v_work_raw: Optional[str] = None
    vfile = Path(path) / "version.txt"
    try:
        if vfile.is_file():
            v_work_raw = vfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        v_work_raw = None
    v_work = normalize_version(v_work_raw)

    v_head = None
    if status.get("has_commits", True) and not detached:
        ref = "HEAD"
        if config.VERSION_COMPARE_AGAINST_UPSTREAM and status.get("upstream"):
            ref = status["upstream"]
        v_head = normalize_version(await gitops.show_file_at(path, ref, "version.txt"))

    existing: set[str] = set(await gitops.local_branches(path))
    try:
        existing |= {b["name"] for b in await gitops.remote_branches(path)}
    except gitops.GitError:
        pass

    result = decide(v_work=v_work, v_head=v_head, detached=detached,
                    current_branch=current_branch, existing=existing)

    # Validate the candidate; fall back to the current branch name if git rejects
    # it (or leave blank for the user to fill in).
    if result["suggested"] and not await gitops.check_ref_format(result["suggested"]):
        result["suggested"] = current_branch or ""
    return result
