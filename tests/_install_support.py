"""Shared fixtures-as-functions for tests that run scripts/install.sh against a
copy of this checkout.

Installing straight from the live checkout makes a test depend on the checkout's
state: install.sh gives a dirty tree a fresh nonce release id, a build in place
writes build/ and *.egg-info into it (so two suites running in one checkout step on
each other), and untracked content (a nested worktree, scratch files) would be
copied into the installed release. Tests install from a copy built here that holds
the tracked files only."""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent

# Tracked top-level directories an installer source does not need.
_SKIPPED_TOP_LEVEL = frozenset({"tests", "docs"})


def tracked_paths(root: Path) -> list[str]:
    """The paths the git index of *root* lists, repo-relative. Raises when *root* is
    not a git work tree: a tracked-files copy has nothing to copy from otherwise."""
    done = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=False
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"cannot list the tracked files of {str(root)!r}: "
            f"{done.stderr.decode(errors='replace').strip()}"
        )
    return [entry for entry in done.stdout.decode().split("\0") if entry]


def copy_tracked(root: Path, dst: Path) -> Path:
    """Copy the tracked files of the work tree at *root* into *dst*, with their
    working-tree content, so an edit to a tracked file is tested and nothing
    untracked or ignored (nested worktrees, build output, scratch) comes along. A
    tracked path deleted in the work tree is skipped."""
    dst.mkdir(parents=True)
    for rel in tracked_paths(root):
        if rel.split("/", 1)[0] in _SKIPPED_TOP_LEVEL:
            continue
        source = root / rel
        if not (source.is_symlink() or source.is_file()):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
        else:
            shutil.copy2(source, target)
    return dst


def source_copy(tmp_path: Path, name: str = "src-copy") -> Path:
    """A tracked-files copy of this checkout with no .git, so each install gets a
    fresh timestamp-pid release id."""
    return copy_tracked(CHECKOUT, tmp_path / name)


def installable_source() -> Path:
    """A fresh writable tracked-files copy of this checkout, for a real pip install.

    pip builds a local directory in place and setuptools writes its metadata
    (build/, *.egg-info) into that directory, so a run whose filesystem is read-only
    outside its temp directory (the sandbox of `test run`) cannot install straight
    from the live checkout, and a build there would collide with any other run in
    it. Each call gets its own copy, so one install's build output never shows up
    in another caller's source. The copy lives under the temp directory and is
    removed at exit."""
    root = Path(tempfile.mkdtemp(prefix="loadout-src-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return copy_tracked(CHECKOUT, root / "checkout")


def git_source(tmp_path: Path, name: str) -> Path:
    """A source copy committed as a clean git work tree, so release ids are
    sha-based and independent of the live checkout's state."""
    src = source_copy(tmp_path, name)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q"], cwd=src, check=True)
    subprocess.run(["git", "add", "-A"], cwd=src, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=src, check=True)
    return src
