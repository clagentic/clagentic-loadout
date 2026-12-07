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

from collections.abc import Mapping
from typing import NamedTuple
from urllib.parse import urlsplit

# One source for the scheme and segment rules, so the two parsers cannot drift.
from clagentic_loadout.git_origin import _SCP_RE, _SEGMENT_RE, _URL_SCHEMES

_AZURE_GIT_SEGMENT = "_git"


class RemoteIdentity(NamedTuple):
    """Lowercased host, port (None when the URL names none), the owner path (every
    segment but the last, joined with ``/``) and the name (``.git`` removed)."""

    host: str
    port: int | None
    owner: str
    name: str

    @property
    def label(self) -> str:
        host = self.host if self.port is None else f"{self.host}:{self.port}"
        return f"{host}/{self.owner}/{self.name}"


def _segment_ok(segment: str) -> bool:
    return segment == _AZURE_GIT_SEGMENT or _SEGMENT_RE.match(segment) is not None


def _owner_and_name(path: str) -> tuple[str, str] | None:
    segments = path.strip("/").split("/")
    if len(segments) < 2:
        return None
    if segments[-1].endswith(".git"):
        segments[-1] = segments[-1][: -len(".git")]
    if not all(_segment_ok(segment) for segment in segments):
        return None
    return "/".join(segments[:-1]), segments[-1]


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
        if parts.scheme.lower() not in _URL_SCHEMES or not hostname:
            return None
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
    return RemoteIdentity(host, port, pair[0], pair[1])


def identity_from_record(remote: object) -> RemoteIdentity | None:
    """The identity of a recorded ``remote`` parts object (schema 2 or 3), or None
    when it is not one. A record without ``port`` names no port."""
    if not isinstance(remote, Mapping):
        return None
    host, owner, name = remote.get("host"), remote.get("owner"), remote.get("name")
    if not all(isinstance(part, str) and part for part in (host, owner, name)):
        return None
    port = remote.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
        return None
    return RemoteIdentity(host, port, owner, name)  # type: ignore[arg-type]


__all__ = ["RemoteIdentity", "identity_from_record", "parse_remote_parts"]
