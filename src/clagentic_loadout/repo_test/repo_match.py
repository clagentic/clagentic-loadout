"""repo_test.repo_match — whether a recorded repository is the one a caller names.

Shared by ``test run --expect-repo`` and ``test report --repo`` so both sides
apply one rule: a name matches a recorded path, name, ``owner/name`` or ``host/owner/name`` of the
remote (``host:port/owner/name`` when it has a port), or a remote URL or
``host/owner/name`` string that parses to the same host, port, owner and name (the owner
is compared by digest, so a single-segment owner is also named by ``owner/name`` and a
nested owner only by the URL or host form); a filesystem
path matches when it resolves to the recorded path. A record written before the
remote was recorded as parsed parts holds ``remote_url`` text and still matches.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from clagentic_loadout.repo_test.remote_parts import (
    RemoteIdentity,
    identity_from_record,
    parse_remote_parts,
    same_remote,
)

SHA_ARG_RE = re.compile(r"\A[0-9a-fA-F]{7,40}\Z")


def recorded_remote(repo: Mapping[str, Any]) -> RemoteIdentity | None:
    """The (host, port, owner, name) a recorded repository's remote names, or None.

    Reads the parsed ``remote`` object of a schema 2 or 3 record (a schema 2 record
    has no port); a record written before that field existed carries ``remote_url``
    text, which is parsed here so every form yields one identity."""
    remote = repo.get("remote")
    if isinstance(remote, Mapping):
        return identity_from_record(remote)
    legacy = repo.get("remote_url")
    if isinstance(legacy, str):
        return parse_remote_parts(legacy)
    return None


def legacy_remote_text(repo: Mapping[str, Any]) -> str | None:
    """The ``remote_url`` text of a record written before remotes were recorded as
    parsed parts, or None."""
    legacy = repo.get("remote_url")
    return legacy if isinstance(legacy, str) and legacy else None


def _wanted_identity(wanted: str) -> RemoteIdentity | None:
    """The identity a ``--repo`` value names: a remote URL, or ``host[:port]/owner/name``."""
    if "://" in wanted or "@" in wanted:
        return parse_remote_parts(wanted)
    # Without a scheme or userinfo, ``host:8443/o/r`` names a port, not an SCP path.
    return parse_remote_parts(f"https://{wanted}") or parse_remote_parts(wanted)


def repo_matches(repo: Mapping[str, Any], wanted: str) -> bool:
    """True when *wanted* names the recorded repository *repo*."""
    identities: set[Any] = {repo.get("path"), repo.get("name")}
    legacy = legacy_remote_text(repo)
    if legacy is not None:
        identities.add(legacy)
        identities.add(legacy.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1])
    identity = recorded_remote(repo)
    if identity is not None:
        identities.add(identity.name)
        if identity.owner is not None:
            identities.update({f"{identity.owner}/{identity.name}", identity.label})
        # The full identity: a port is part of it, so host:8443/o/r is not host/o/r. An
        # owner is compared by digest, so a URL, host/owner/name or a bare owner/name
        # (on the recorded host) names it; a nested owner needs the URL or host form.
        named = _wanted_identity(wanted)
        if named is None and wanted.count("/") == 1 and "://" not in wanted and "@" not in wanted:
            named = parse_remote_parts(f"https://{identity.host}/{wanted}")
            named = named._replace(port=identity.port) if named is not None else None
        if named is not None and same_remote(named, identity):
            return True
    if wanted in identities:
        return True
    try:
        return str(Path(wanted).resolve()) == repo.get("path")
    except OSError:
        return False


def repo_label(repo: Mapping[str, Any] | None) -> str:
    """A short identity of a recorded repository for messages: name and path."""
    if not repo:
        return "unknown repository"
    name, path = repo.get("name"), repo.get("path")
    if name and path:
        return f"{name} ({path})"
    return str(name or path or "unknown repository")


__all__ = ["SHA_ARG_RE", "legacy_remote_text", "recorded_remote", "repo_label", "repo_matches"]
