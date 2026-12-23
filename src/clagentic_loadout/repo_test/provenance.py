"""repo_test.provenance — what a test run ran against.

Recorded with every run: the repository (top-level path, name and remote), the
HEAD commit, whether the tree had uncommitted changes, and the base commit when
one was given. Every field is best effort and never fails the run: a repository
outside a git work tree, an unreadable remote or a git failure leaves the
affected fields null. The remote is recorded as parsed parts (host, port, owner digest,
name); if it cannot be parsed it is recorded as null, never as URL text.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from clagentic_loadout.child_sandbox import resolve_tool, tool_env
from clagentic_loadout.repo_test.remote_parts import parse_remote_parts
from clagentic_loadout.sha import FULL_SHA_RE

# Version 2 records the remote as parsed parts (``repo.remote``) in place of
# ``repo.remote_url`` text. Version 3 adds ``port`` and allows a nested ``owner``.
# Version 4 records the owner only as ``owner_digest`` over its exact bytes.
# A record with no ``schema`` key, or 1 to 3, is an older form; readers accept all
# of them and old records are never rewritten.
PROVENANCE_SCHEMA = 4
_GIT_TIMEOUT_SECONDS = 30


def _git(root: Path, *args: str) -> str | None:
    """Run git for provenance as unsandboxed code: git comes from the fixed tool
    search with the tool allow list as its environment (never the caller's PATH or
    loader variables), and the repository's own ``core.fsmonitor`` command, which
    the repository can set, is switched off."""
    git = resolve_tool("git")
    if git is None:
        return None
    try:
        done = subprocess.run(
            [git, "-c", "core.fsmonitor=false", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            env=tool_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def remote_parts(url: str | None) -> dict[str, str | int | bool | None] | None:
    """The host, port (null when the URL names none), owner and name *url* names, or None
    when it is not an accepted remote shape. Only parsed parts leave this function,
    never any of the URL text, so a credential in the userinfo, query or fragment
    cannot be recorded. The owner is always recorded as ``owner_digest`` (the sha256
    of its exact bytes) with ``owner`` null, whatever its shape, since any path segment
    could carry a credential; ``owner_digest_lower`` is the sha256 of the lowercased
    owner, recorded for matching against older records."""
    identity = parse_remote_parts(url)
    if identity is None:
        return None
    parts: dict[str, str | int | bool | None] = {"host": identity.host}
    # Always present, null for none: an absent key marks a record from before ports.
    parts["port"] = identity.port
    parts["owner_digest"] = identity.owner_digest
    # Absent on a record that hashed the lowercased owner, so readers tell the two apart.
    parts["owner_digest_exact"] = True
    # Also a digest, so a schema 3 record that hashed the lowercased owner still matches.
    parts["owner_digest_lower"] = identity.owner_digest_lower
    parts["owner"] = None
    parts["name"] = identity.name
    return parts


def resolve_commit(root: Path, revision: str) -> str | None:
    """The full commit SHA *revision* names in the repository at *root*, or None.
    A revision that starts with ``-`` is never passed to git."""
    if not revision or revision.startswith("-"):
        return None
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    return sha if sha and FULL_SHA_RE.match(sha) else None


def current_head(root: Path) -> str | None:
    """The full SHA of HEAD in the work tree at *root*, or None when it cannot be read."""
    head = _git(root, "rev-parse", "HEAD")
    return head if head and FULL_SHA_RE.match(head) else None


def tree_state(root: Path) -> tuple[str | None, bool | None]:
    """(head, dirty) of the work tree at *root*: the full SHA of HEAD and whether it
    has uncommitted changes or untracked, unignored files. None for what cannot be
    read."""
    # Asked for explicitly: the repository's own status.showUntrackedFiles would hide untracked
    # files, and its submodule.<name>.ignore or diff.ignoreSubmodules a changed submodule.
    status = _git(root, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")
    return current_head(root), None if status is None else status != ""


def toplevel(root: Path) -> str | None:
    """The resolved top-level path of the git work tree holding *root*, or None
    when *root* is not inside one."""
    top = _git(root, "rev-parse", "--show-toplevel")
    return str(Path(top).resolve()) if top else None


def collect(root: Path, base_sha: str | None = None) -> dict[str, Any]:
    """The provenance record for a run in the directory *root*."""
    top = _git(root, "rev-parse", "--show-toplevel")
    repo_path = Path(top).resolve() if top else root.resolve()
    head, dirty = tree_state(root) if top else (None, None)
    remote = _git(root, "remote", "get-url", "origin") if top else None
    return {
        "schema": PROVENANCE_SCHEMA,
        "repo": {
            "path": str(repo_path),
            "name": repo_path.name,
            "remote": remote_parts(remote),
            "is_git": bool(top),
        },
        "head_sha": head,
        "dirty": dirty,
        "base_sha": base_sha,
    }


__all__ = [
    "PROVENANCE_SCHEMA",
    "collect",
    "current_head",
    "remote_parts",
    "resolve_commit",
    "toplevel",
    "tree_state",
]
