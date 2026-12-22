"""The tree of a local test repository at one revision, for a fake host that
serves the policy reads `loadout-review post` makes through the host API."""

from __future__ import annotations

import subprocess
import urllib.parse
from pathlib import Path

__all__ = ["requested_ref", "tree_files"]


def requested_ref(url: str) -> str:
    """The revision a tree or contents request names."""
    parts = urllib.parse.urlparse(url)
    if "/git/trees/" in parts.path:
        return urllib.parse.unquote(parts.path.split("/git/trees/", 1)[1])
    return urllib.parse.parse_qs(parts.query)["ref"][0]


def tree_files(repo: Path, ref: str) -> dict[str, bytes] | None:
    """Every file of *repo* at *ref* (path -> bytes), or None when the
    repository cannot serve that revision."""

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)

    listed = git("ls-tree", "-r", "-z", "--name-only", ref)
    if listed.returncode != 0:
        return None
    names = [name for name in listed.stdout.decode("utf-8").split("\0") if name]
    return {name: git("show", f"{ref}:{name}").stdout for name in names}
