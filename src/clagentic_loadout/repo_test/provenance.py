"""repo_test.provenance — what a test run ran against.

Recorded with every run: the repository (top-level path, name and remote), the
HEAD commit, whether the tree had uncommitted changes, and the base commit when
one was given. Every field is best effort and never fails the run: a repository
outside a git work tree, an unreadable remote or a git failure leaves the
affected fields null. The remote is recorded as parsed parts (host, port, owner, name);
if it cannot be parsed it is recorded as null, never as URL text.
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
# A record with no ``schema`` key, or 1 or 2, is an older form; readers accept all
# of them and old records are never rewritten.
PROVENANCE_SCHEMA = 3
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


def remote_parts(url: str | None) -> dict[str, str | int | None] | None:
    """The host, port (null when the URL names none), owner and name *url* names, or None
    when it is not an accepted remote shape. Only parsed parts leave this function,
    never any of the URL text, so a credential in the userinfo, query or fragment
    cannot be recorded. An owner of several path segments is recorded only as
    ``owner_digest`` (``owner`` null), since any segment could carry a credential."""
    identity = parse_remote_parts(url)
    if identity is None:
        return None
    parts: dict[str, str | int | None] = {"host": identity.host}
    # Always present, null for none: an absent key marks a record from before ports.
    parts["port"] = identity.port
    if identity.owner_digest is not None:
        parts["owner_digest"] = identity.owner_digest
    parts["owner"] = identity.owner
    parts["name"] = identity.name
    return parts


def resolve_commit(root: Path, revision: str) -> str | None:
    """The full commit SHA *revision* names in the repository at *root*, or None.
    A revision that starts with ``-`` is never passed to git."""
    if not revision or revision.startswith("-"):
        return None
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    return sha if sha and FULL_SHA_RE.match(sha) else None


def toplevel(root: Path) -> str | None:
    """The resolved top-level path of the git work tree holding *root*, or None
    when *root* is not inside one."""
    top = _git(root, "rev-parse", "--show-toplevel")
    return str(Path(top).resolve()) if top else None


def collect(root: Path, base_sha: str | None = None) -> dict[str, Any]:
    """The provenance record for a run in the directory *root*."""
    top = _git(root, "rev-parse", "--show-toplevel")
    repo_path = Path(top).resolve() if top else root.resolve()
    head = _git(root, "rev-parse", "HEAD") if top else None
    status = _git(root, "status", "--porcelain") if top else None
    remote = _git(root, "remote", "get-url", "origin") if top else None
    return {
        "schema": PROVENANCE_SCHEMA,
        "repo": {
            "path": str(repo_path),
            "name": repo_path.name,
            "remote": remote_parts(remote),
            "is_git": bool(top),
        },
        "head_sha": head if head and FULL_SHA_RE.match(head) else None,
        "dirty": (status != "") if status is not None else None,
        "base_sha": base_sha,
    }


__all__ = ["PROVENANCE_SCHEMA", "collect", "remote_parts", "resolve_commit", "toplevel"]
