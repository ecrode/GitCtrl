"""Async wrappers around the system ``git`` CLI.

Design choices:
- Always invoke git with an argv list (never ``shell=True``) so branch names,
  paths and commit messages can't inject shell.
- Network operations (fetch/clone/push/ls-remote) run with a fail-fast env so
  git errors out instead of hanging on a credential prompt, while still using
  the user's ssh-agent / credential helpers.
- Pure parsing functions are separated from the async runners so they can be
  unit-tested without a real repository.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Optional

import config
import platform_service


class GitError(Exception):
    def __init__(self, args: tuple, rc: int, stderr: str) -> None:
        self.rc = rc
        self.stderr = stderr.strip()
        super().__init__(f"git {' '.join(args)} -> rc={rc}: {self.stderr}")


async def _run(path: Optional[str], *args: str, timeout: float = config.LOCAL_GIT_TIMEOUT,
               net: bool = False) -> tuple[int, str, str]:
    """Run a git command. Returns (rc, stdout, stderr). Does not raise on rc!=0."""
    argv = ["git"]
    if path is not None:
        argv += ["-C", path]
    argv += list(args)
    env = platform_service.default_git_env() if net else dict(os.environ)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,  # own process group so we can kill the tree on timeout
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        await proc.wait()
        raise GitError(args, -1, f"timed out after {timeout}s")
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def _run_ok(path: Optional[str], *args: str, **kw) -> str:
    """Run and raise GitError on non-zero exit; return stdout."""
    rc, out, err = await _run(path, *args, **kw)
    if rc != 0:
        raise GitError(args, rc, err)
    return out


# --- classification -------------------------------------------------------

async def is_work_tree(path: str) -> bool:
    rc, out, _ = await _run(path, "rev-parse", "--is-inside-work-tree")
    return rc == 0 and out.strip() == "true"


async def toplevel(path: str) -> Optional[str]:
    rc, out, _ = await _run(path, "rev-parse", "--show-toplevel")
    return out.strip() if rc == 0 else None


async def has_commits(path: str) -> bool:
    rc, _, _ = await _run(path, "rev-parse", "--verify", "HEAD")
    return rc == 0


async def origin_url(path: str) -> Optional[str]:
    rc, out, _ = await _run(path, "remote", "get-url", "origin")
    return out.strip() if rc == 0 else None


# --- status ---------------------------------------------------------------

def parse_status_v2(text: str) -> dict:
    """Parse ``git status --porcelain=v2 --branch`` output.

    Returns branch/upstream/ahead/behind plus counts and per-file detail lists.
    """
    res: dict = {
        "current_branch": None, "head_sha": None, "detached": False,
        "upstream": None, "ahead": 0, "behind": 0, "has_commits": True,
        "staged": [], "modified": [], "untracked": [], "unmerged": [],
    }
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith("# branch.oid "):
            oid = line[len("# branch.oid "):].strip()
            if oid == "(initial)":
                res["has_commits"] = False
                res["head_sha"] = None
            else:
                res["head_sha"] = oid
        elif line.startswith("# branch.head "):
            head = line[len("# branch.head "):].strip()
            if head == "(detached)":
                res["detached"] = True
            else:
                res["current_branch"] = head
        elif line.startswith("# branch.upstream "):
            res["upstream"] = line[len("# branch.upstream "):].strip()
        elif line.startswith("# branch.ab "):
            parts = line[len("# branch.ab "):].split()
            for p in parts:
                if p.startswith("+"):
                    res["ahead"] = int(p[1:])
                elif p.startswith("-"):
                    res["behind"] = int(p[1:])
        elif line[0] in ("1", "2") and line[1] == " ":
            # Ordinary entries have 8 leading fields before the path; rename/copy
            # ("2") entries add a rename-score field, so the path is field 9.
            renamed = line[0] == "2"
            split_at = 9 if renamed else 8
            fields = line.split(" ", split_at)
            xy = fields[1]
            x, y = xy[0], xy[1]
            kind = "renamed" if renamed else "changed"
            # For renames the path field is "<new>\t<orig>".
            path_field = fields[split_at] if len(fields) > split_at else ""
            path = path_field.split("\t", 1)[0]
            entry = {"path": path, "x": x, "y": y, "kind": kind}
            if x != ".":
                res["staged"].append(entry)
            if y != ".":
                res["modified"].append(entry)
        elif line[0] == "u" and line[1] == " ":
            fields = line.split(" ", 10)
            path = fields[10] if len(fields) > 10 else ""
            res["unmerged"].append({"path": path})
        elif line[0] == "?" and line[1] == " ":
            res["untracked"].append({"path": line[2:]})
    return res


async def status(path: str) -> dict:
    out = await _run_ok(path, "status", "--porcelain=v2", "--branch", "--untracked-files=all")
    return parse_status_v2(out)


def parse_numstat(text: str) -> list[dict]:
    """Parse ``git diff --numstat``. Drops entries with no real content change
    (e.g. filemode-only changes show as 0/0) so a no-op save isn't 'modified'."""
    out: list[dict] = []
    for line in text.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        a, d, path = parts[0], parts[1], parts[2]
        binary = (a == "-" or d == "-")
        added = 0 if binary else int(a)
        deleted = 0 if binary else int(d)
        if not binary and added == 0 and deleted == 0:
            continue  # filemode-only / no content change — not a real modification
        out.append({"path": path, "added": added, "deleted": deleted, "binary": binary})
    return out


async def changed_files(path: str) -> list[dict]:
    """Unstaged files with actual content changes (worktree vs index)."""
    rc, out, _ = await _run(path, "diff", "--numstat")
    if rc != 0:
        return []
    return parse_numstat(out)


async def diff_file(path: str, file: str, staged: bool = False) -> str:
    """Return the unified diff for a single file (unstaged, or staged)."""
    args = ["diff"]
    if staged:
        args.append("--cached")
    args += ["--", file]
    rc, out, err = await _run(path, *args)
    if rc != 0 and not out:
        raise GitError(("diff",), rc, err)
    return out


# --- branches & distances -------------------------------------------------

def parse_for_each_ref(text: str, strip_prefix: str = "") -> list[dict]:
    """Parse tab-separated ``for-each-ref`` lines: refname\tsha\tcommitterdate."""
    out: list[dict] = []
    for line in text.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        ref = parts[0]
        if ref.endswith("/HEAD"):
            continue
        name = ref[len(strip_prefix):] if strip_prefix and ref.startswith(strip_prefix) else ref
        committed = None
        if len(parts) > 2 and parts[2]:
            try:
                committed = float(parts[2])
            except ValueError:
                committed = None
        out.append({
            "ref": ref,
            "name": name,
            "sha": parts[1] if len(parts) > 1 else "",
            "committed_at": committed,
        })
    return out


async def remote_branches(path: str) -> list[dict]:
    out = await _run_ok(
        path, "for-each-ref",
        "--format=%(refname)\t%(objectname)\t%(committerdate:unix)",
        "refs/remotes/origin",
    )
    return parse_for_each_ref(out, strip_prefix="refs/remotes/origin/")


async def local_branches(path: str) -> list[str]:
    out = await _run_ok(path, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return [l for l in out.splitlines() if l]


def parse_rev_list_count(text: str) -> tuple[int, int]:
    """Parse ``rev-list --left-right --count A...B`` -> (left, right)."""
    parts = text.split()
    if len(parts) != 2:
        return (0, 0)
    return (int(parts[0]), int(parts[1]))


async def ahead_behind(path: str, ref: str) -> tuple[int, int]:
    """Distance of HEAD relative to ``ref``: returns (behind, ahead).

    left = commits in ref not in HEAD (HEAD is behind by this many);
    right = commits in HEAD not in ref (HEAD is ahead by this many).
    """
    rc, out, _ = await _run(path, "rev-list", "--left-right", "--count", f"{ref}...HEAD")
    if rc != 0:
        return (0, 0)
    return parse_rev_list_count(out)


# --- ignored files --------------------------------------------------------

def _is_whitelisted(rel_path: str) -> bool:
    """Whether any component of a relative path is a whitelisted directory."""
    parts = rel_path.strip("/").split("/")
    return any(p in config.WHITELIST_DIRS for p in parts)


async def ignored_count(path: str) -> int:
    """Count individual ignored files, excluding whitelisted directories."""
    rc, out, _ = await _run(path, "ls-files", "--others", "--ignored", "--exclude-standard")
    if rc != 0:
        return 0
    n = 0
    for line in out.splitlines():
        if _is_whitelisted(line):
            continue
        n += 1
        if n >= config.IGNORED_COUNT_CAP:
            break
    return n


async def check_ignore(path: str, rel_paths: list[str]) -> set[str]:
    """Return the subset of rel_paths that git considers ignored."""
    if not rel_paths:
        return set()
    proc_input = "\n".join(rel_paths)
    argv = ["git", "-C", path, "check-ignore", "--stdin"]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(
        proc.communicate(proc_input.encode("utf-8")), timeout=config.LOCAL_GIT_TIMEOUT
    )
    # rc 0 = some matched, 1 = none matched, 128 = error.
    if proc.returncode == 128:
        raise GitError(("check-ignore",), 128, err.decode("utf-8", "replace"))
    return {l for l in out.decode("utf-8", "replace").splitlines() if l}


async def dir_has_ignored(path: str, rel_dir: str) -> bool:
    """Whether a (non-ignored) directory contains any ignored descendant."""
    spec = rel_dir.rstrip("/") + "/"
    rc, out, _ = await _run(
        path, "ls-files", "--others", "--ignored", "--exclude-standard",
        "--directory", "--", spec,
    )
    if rc != 0:
        return False
    self_entry = spec.rstrip("/")
    for line in out.splitlines():
        l = line.strip()
        if not l:
            continue
        # Skip the directory's own collapsed entry (git emits it when the dir has
        # no tracked files) and any whitelisted name.
        if l.rstrip("/") == self_entry:
            continue
        if not _is_whitelisted(l):
            return True
    return False


async def ignored_tree(repo_path: str, subpath: str = "") -> list[dict]:
    """List immediate children of ``subpath`` annotated with ignore state.

    state in {"clean", "ignored", "partial", "whitelisted"}:
      ignored     = file or fully-ignored directory  (red in UI)
      partial     = directory not itself ignored but containing ignored files (pink)
      whitelisted = a whitelisted dir (e.g. build/, .vscode/) or anything inside
                    one — not counted, shown blue
      clean       = none of the above
    """
    root = Path(repo_path).resolve()
    target = (root / subpath).resolve()
    # Prevent traversal outside the repo.
    if target != root and root not in target.parents:
        raise ValueError("subpath escapes repository")
    if not target.is_dir():
        raise ValueError("not a directory")

    children = []
    rel_to_state: dict[str, dict] = {}
    for entry in os.scandir(target):
        if subpath == "" and entry.name == ".git":
            continue
        is_dir = entry.is_dir(follow_symlinks=False)
        rel = str(Path(target.relative_to(root)) / entry.name) if subpath else entry.name
        rel = rel.replace(os.sep, "/")
        item = {"name": entry.name, "type": "dir" if is_dir else "file",
                "rel": rel, "state": "clean"}
        children.append(item)
        rel_to_state[rel] = item

    # If we're already inside a whitelisted directory, everything here is allowed.
    inside_whitelist = _is_whitelisted(subpath)

    ignored = await check_ignore(repo_path, list(rel_to_state.keys()))
    for rel, item in rel_to_state.items():
        if inside_whitelist or item["name"] in config.WHITELIST_DIRS:
            # Matches a whitelisted name — directory OR file (e.g. .DS_Store).
            item["state"] = "whitelisted"
        elif rel in ignored:
            item["state"] = "ignored"

    # For non-ignored directories, detect "partial" (contains ignored files).
    pending = [item for item in children if item["type"] == "dir" and item["state"] == "clean"]
    results = await asyncio.gather(*(dir_has_ignored(repo_path, it["rel"]) for it in pending))
    for it, has in zip(pending, results):
        if has:
            it["state"] = "partial"

    children.sort(key=lambda c: (c["type"] != "dir", c["name"].lower()))
    if len(children) > config.DETAIL_CAP:
        children = children[: config.DETAIL_CAP]
    return children


# --- mutations ------------------------------------------------------------

async def fetch(path: str) -> None:
    await _run_ok(path, "fetch", "--prune", "origin", timeout=config.NET_GIT_TIMEOUT, net=True)


async def ls_remote_heads(url: str) -> str:
    return await _run_ok(None, "ls-remote", "--heads", url,
                         timeout=config.NET_GIT_TIMEOUT, net=True)


async def clone(url: str, target: str) -> None:
    await _run_ok(None, "clone", url, target, timeout=config.NET_GIT_TIMEOUT, net=True)


async def remote_add(path: str, url: str) -> None:
    await _run_ok(path, "remote", "add", "origin", url)


async def remote_set_url(path: str, url: str) -> None:
    await _run_ok(path, "remote", "set-url", "origin", url)


async def commit_all(path: str, message: str) -> bool:
    """Stage everything and commit. Returns False if there was nothing to commit."""
    await _run_ok(path, "add", "-A")
    rc, out, err = await _run(path, "commit", "-m", message)
    if rc == 0:
        return True
    combined = (out + err).lower()
    if "nothing to commit" in combined or "no changes added" in combined:
        return False
    raise GitError(("commit",), rc, err or out)


async def current_upstream(path: str) -> Optional[str]:
    rc, out, _ = await _run(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    return out.strip() if rc == 0 else None


async def push_current(path: str) -> str:
    """Push HEAD to its upstream, setting upstream if none exists."""
    if await current_upstream(path) is not None:
        return await _run_ok(path, "push", "origin", "HEAD",
                             timeout=config.NET_GIT_TIMEOUT, net=True)
    branch = await _run_ok(path, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch.strip()
    return await _run_ok(path, "push", "-u", "origin", branch,
                         timeout=config.NET_GIT_TIMEOUT, net=True)


async def create_branch(path: str, branch: str) -> None:
    """Create and switch to a new branch (carrying the working tree along)."""
    await _run_ok(path, "switch", "-c", branch)


async def push_set_upstream(path: str, branch: str) -> str:
    return await _run_ok(path, "push", "-u", "origin", branch,
                         timeout=config.NET_GIT_TIMEOUT, net=True)


async def is_dirty(path: str) -> bool:
    rc, out, _ = await _run(path, "status", "--porcelain")
    return bool(out.strip())


async def local_branch_exists(path: str, branch: str) -> bool:
    rc, _, _ = await _run(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    return rc == 0


async def sync_to_branch(path: str, branch: str) -> None:
    """Switch to ``branch`` and fast-forward it to origin/<branch>.

    Refuses to merge anything that isn't a fast-forward.
    """
    if await local_branch_exists(path, branch):
        await _run_ok(path, "switch", branch)
    else:
        await _run_ok(path, "switch", "-c", branch, "--track", f"origin/{branch}")
    rc, out, err = await _run(path, "merge", "--ff-only", f"origin/{branch}")
    if rc != 0:
        raise GitError(("merge", "--ff-only"), rc, err or out)


# --- version.txt helpers --------------------------------------------------

async def show_file_at(path: str, ref: str, file: str) -> Optional[str]:
    rc, out, _ = await _run(path, "show", f"{ref}:{file}")
    return out if rc == 0 else None


async def check_ref_format(branch: str) -> bool:
    rc, _, _ = await _run(None, "check-ref-format", "--branch", branch)
    return rc == 0
