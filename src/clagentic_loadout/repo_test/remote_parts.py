"""repo_test.remote_parts -- the identity a remote URL names, for provenance and
repository matching.

Separate from ``git_origin.parse_origin_url`` on purpose: that parser binds config
trees and accepts only ``host/owner/name``. This one also accepts a nested path
(a GitLab subgroup, an Azure DevOps ``_git`` path) and keeps the port, because a
test run's provenance must tell two remotes apart without ever recording URL text.

It keeps the scheme rules and the per-segment rule of ``parse_origin_url``; the one
addition is the literal ``_git`` segment of an Azure DevOps path. Userinfo, query
and fragment are never recorded: a URL carrying a query or fragment names nothing.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import NamedTuple
from urllib.parse import urlsplit

# One source for the scheme and segment rules, so the two parsers cannot drift.
from clagentic_loadout.git_origin import _SCP_RE, _SEGMENT_RE, _URL_SCHEMES

_AZURE_GIT_SEGMENT = "_git"
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


class RemoteIdentity(NamedTuple):
    """Lowercased host, port (None when the URL names none), the owner and the name
    (``.git`` removed).

    An owner of one segment is ``owner`` text. An owner of several segments (a GitLab
    subgroup, an Azure DevOps path) is never text: ``owner`` is None and
    ``owner_digest`` is the sha256 of its lowercased, ``/``-joined segments, because
    a path segment can carry a credential.

    ``port_known`` is False for a record written before ports were recorded: its port
    is unknown, not absent, so ``same_remote`` ignores the port on that side."""

    host: str
    port: int | None
    owner: str | None
    name: str
    owner_digest: str | None = None
    port_known: bool = True

    @property
    def label(self) -> str:
        host = self.host if self.port is None else f"{self.host}:{self.port}"
        if self.owner is None:
            return f"{host}/.../{self.name}"
        return f"{host}/{self.owner}/{self.name}"


def _segment_ok(segment: str) -> bool:
    return segment == _AZURE_GIT_SEGMENT or _SEGMENT_RE.match(segment) is not None


def _owner_and_name(path: str) -> tuple[str | None, str | None, str] | None:
    """(owner text, owner digest, name); exactly one of the first two is set."""
    segments = path.strip("/").split("/")
    if len(segments) < 2:
        return None
    if segments[-1].endswith(".git"):
        segments[-1] = segments[-1][: -len(".git")]
    if not all(_segment_ok(segment) for segment in segments):
        return None
    owner = segments[:-1]
    if len(owner) == 1:
        return owner[0], None, segments[-1]
    digest = hashlib.sha256("/".join(owner).lower().encode("utf-8")).hexdigest()
    return None, digest, segments[-1]


def parse_remote_parts(url: str | None) -> RemoteIdentity | None:
    """The identity *url* names, or None when it is not an accepted shape. Never raises."""
    text = (url or "").strip()
    if not text:
        return None
    port: int | None = None
    if "://" in text:
        try:
            parts = urlsplit(text)
            hostname = parts.hostname
            port = parts.port
        except ValueError:
            return None
        scheme = parts.scheme.lower()
        if scheme not in _URL_SCHEMES or not hostname:
            return None
        # The scheme's default port names the same remote as no port at all.
        if port == _DEFAULT_PORTS.get(scheme):
            port = None
        if parts.query or parts.fragment:
            return None
        pair = _owner_and_name(parts.path)
        host = hostname.lower()
    else:
        match = _SCP_RE.match(text)
        if match is None:
            return None
        pair = _owner_and_name(match.group("path"))
        host = match.group("host").lower()
    if pair is None:
        return None
    return RemoteIdentity(host, port, pair[0], pair[2], pair[1])


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def identity_from_record(remote: object) -> RemoteIdentity | None:
    """The identity of a recorded ``remote`` parts object (schema 2 or 3), or None
    when it is not one. A schema 3 record always carries ``port`` (null for none); a
    record without the key predates ports, so its port is unknown. A nested owner is
    recorded as ``owner_digest`` with a null ``owner``."""
    if not isinstance(remote, Mapping):
        return None
    host, owner, name = _text(remote.get("host")), _text(remote.get("owner")), _text(remote.get("name"))
    digest = _text(remote.get("owner_digest"))
    if host is None or name is None or (owner is None) == (digest is None):
        return None
    port = remote.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
        return None
    return RemoteIdentity(host, port, owner, name, digest, "port" in remote)


def same_remote(left: RemoteIdentity, right: RemoteIdentity) -> bool:
    """Whether two identities name one remote. Ports are compared only when both are
    known; an unknown port (a pre-schema-3 record) matches any port."""
    if left.port_known and right.port_known:
        return left == right
    return (left.host, left.owner, left.owner_digest, left.name) == (
        right.host,
        right.owner,
        right.owner_digest,
        right.name,
    )


__all__ = ["RemoteIdentity", "identity_from_record", "parse_remote_parts", "same_remote"]
