"""Hub-free unit tests. Run directly: ``python test_units.py``.

Covers the pure parsing/decision logic that doesn't need a real repository.
"""
from __future__ import annotations

import sys

import gitops
import version_branch as vb


_failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  ok: {msg}")
    else:
        print(f"  FAIL: {msg}")
        _failures.append(msg)


def test_status_clean_with_upstream() -> None:
    text = (
        "# branch.oid 1111111111111111111111111111111111111111\n"
        "# branch.head main\n"
        "# branch.upstream origin/main\n"
        "# branch.ab +2 -3\n"
    )
    r = gitops.parse_status_v2(text)
    check(r["current_branch"] == "main", "branch head parsed")
    check(r["upstream"] == "origin/main", "upstream parsed")
    check(r["ahead"] == 2 and r["behind"] == 3, "ahead/behind parsed")
    check(r["has_commits"] is True, "has commits")
    check(not r["detached"], "not detached")


def test_status_detached_initial_and_files() -> None:
    text = (
        "# branch.oid (initial)\n"
        "# branch.head (detached)\n"
        "1 M. N... 100644 100644 100644 aaa bbb staged_only.txt\n"
        "1 .M N... 100644 100644 100644 aaa bbb work_only.txt\n"
        "1 MM N... 100644 100644 100644 aaa bbb both.txt\n"
        "2 R. N... 100644 100644 100644 aaa bbb R100 new.txt\told.txt\n"
        "u UU N... 100644 100644 100644 100644 aaa bbb ccc conflict.txt\n"
        "? untracked.txt\n"
    )
    r = gitops.parse_status_v2(text)
    check(r["has_commits"] is False, "initial -> no commits")
    check(r["detached"] is True, "detached parsed")
    staged = {e["path"] for e in r["staged"]}
    modified = {e["path"] for e in r["modified"]}
    check(staged == {"staged_only.txt", "both.txt", "new.txt"}, f"staged set: {staged}")
    check(modified == {"work_only.txt", "both.txt"}, f"modified set: {modified}")
    check(len(r["unmerged"]) == 1 and r["unmerged"][0]["path"] == "conflict.txt", "unmerged parsed")
    check(len(r["untracked"]) == 1 and r["untracked"][0]["path"] == "untracked.txt", "untracked parsed")


def test_for_each_ref() -> None:
    text = (
        "refs/remotes/origin/main\tabc123\t1700000000\n"
        "refs/remotes/origin/feature/x\tdef456\t1700001000\n"
        "refs/remotes/origin/HEAD\tabc123\t1700000000\n"
    )
    rows = gitops.parse_for_each_ref(text, strip_prefix="refs/remotes/origin/")
    names = {r["name"] for r in rows}
    check(names == {"main", "feature/x"}, f"HEAD skipped, names={names}")
    check(rows[0]["committed_at"] == 1700000000.0, "committerdate parsed")


def test_rev_list_count() -> None:
    check(gitops.parse_rev_list_count("3\t5") == (3, 5), "tab-separated count")
    check(gitops.parse_rev_list_count("0 0") == (0, 0), "space-separated zero")
    check(gitops.parse_rev_list_count("garbage") == (0, 0), "malformed -> zero")


def test_sanitize_ref() -> None:
    check(vb.sanitize_ref("1.4.2") == "1.4.2", "plain version kept")
    check(vb.sanitize_ref("v 1.0 beta") == "v-1.0-beta", "spaces collapsed")
    check(vb.sanitize_ref("a~b^c:d?") == "a-b-c-d", "illegal chars replaced")
    check(vb.sanitize_ref("--lead--") == "lead", "leading/trailing dashes stripped")
    check(vb.sanitize_ref("x..y") == "x-y", "double-dot replaced")


def test_normalize_version() -> None:
    check(vb.normalize_version("  1.2.3 \n") == "1.2.3", "trim whitespace")
    check(vb.normalize_version("\n\n2.0\nextra") == "2.0", "first non-empty line")
    check(vb.normalize_version(None) is None, "none stays none")
    check(vb.normalize_version("﻿1.0") == "1.0", "BOM stripped")


def test_decide() -> None:
    # Default (no prefix): changed version -> just the version.
    r = vb.decide(v_work="1.4.2", v_head="1.4.1", detached=False,
                  current_branch="main", existing=set())
    check(r["suggested"] == "1.4.2" and r["reason"] == vb.REASON_VERSION_CHANGED,
          f"changed version -> {r}")

    r = vb.decide(v_work="1.0", v_head=None, detached=False,
                  current_branch="main", existing=set())
    check(r["reason"] == vb.REASON_VERSION_NEW and r["suggested"] == "1.0",
          f"new version file -> {r}")

    # Unchanged / no version -> current branch name (no work/ prefix).
    r = vb.decide(v_work="1.0", v_head="1.0", detached=False,
                  current_branch="main", existing=set())
    check(r["reason"] == vb.REASON_UNCHANGED and r["suggested"] == "main",
          f"unchanged -> {r}")

    r = vb.decide(v_work=None, v_head=None, detached=False,
                  current_branch="dev", existing=set())
    check(r["reason"] == vb.REASON_NO_VERSION and r["suggested"] == "dev",
          f"no version -> {r}")

    r = vb.decide(v_work="2.0", v_head="1.0", detached=True,
                  current_branch=None, existing=set())
    check(r["reason"] == vb.REASON_DETACHED, f"detached -> {r}")

    # An optional prefix still works and collisions disambiguate.
    r = vb.decide(v_work="1.4.2", v_head="1.4.1", detached=False,
                  current_branch="main", existing={"1.4.2"})
    check(r["suggested"] == "1.4.2-2", f"collision disambiguated -> {r}")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        print(f"\n{t.__name__}:")
        t()
    print()
    if _failures:
        print(f"{len(_failures)} FAILURE(S)")
        return 1
    print("all tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
