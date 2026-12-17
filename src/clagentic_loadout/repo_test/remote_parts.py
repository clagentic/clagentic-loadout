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
from clagentic_loadout.git_origin import SCP_RE, SEGMENT_RE, URL_SCHEMES

_AZURE_GIT_SEGMENT = "_git"
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


class RemoteIdentity(NamedTuple):
    """Lowercased host, port (None when the URL names none), the owner and the name
    (``.git`` removed).

    The owner of a parsed URL is never text, whatever its shape (one segment, a
    GitLab subgroup, an Azure DevOps path): ``owner`` is None and ``owner_digest`` is
    the sha256 of its exact ``/``-joined bytes, because any path segment can carry a
    credential and a server may treat case as significant. ``owner`` text is held only
    by an identity read back from a record written before owners were digested.

    ``port_known`` is False for a record written before ports were recorded: its port
    is unknown, not absent, so ``same_remote`` ignores the port on that side.

    ``owner_digest_lower`` is the sha256 of the lowercased owner, recorded beside
    ``owner_digest`` so a record can be matched against a legacy record that hashed the
    lowercased owner; ``digest_lowercased`` marks that legacy form, where
    ``owner_digest`` itself is the lowercased digest. Both are digests, never text."""

    host: str
    port: int | None
    owner: str | None
    name: str
    owner_digest: str | None = None
    port_known: bool = True
    owner_digest_lower: str | None = None
    digest_lowercased: bool = False

    @property
    def label(self) -> str:
        host = self.host if self.port is None else f"{self.host}:{self.port}"
        if self.owner is None:
            return f"{host}/.../{self.name}"
        return f"{host}/{self.owner}/{self.name}"


def _segment_ok(segment: str) -> bool:
    return segment == _AZURE_GIT_SEGMENT or SEGMENT_RE.match(segment) is not None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _owner_and_name(path: str) -> tuple[str, str] | None:
    """(``/``-joined owner, name); the owner is digested by the caller, never kept."""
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
        scheme = parts.scheme.lower()
        if scheme not in URL_SCHEMES or not hostname:
            return None
        # The scheme's default port names the same remote as no port at all.
        if port == _DEFAULT_PORTS.get(scheme):
            port = None
        if parts.query or parts.fragment:
            return None
        pair = _owner_and_name(parts.path)
        host = hostname.lower()
    else:
        match = SCP_RE.match(text)
        if match is None:
            return None
        pair = _owner_and_name(match.group("path"))
        host = match.group("host").lower()
    if pair is None:
        return None
    owner, name = pair
    return RemoteIdentity(host, port, None, name, _sha256(owner), True, _sha256(owner.lower()))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def identity_from_record(remote: object) -> RemoteIdentity | None:
    """The identity of a recorded ``remote`` parts object (schema 2, 3 or 4), or None
    when it is not one. A schema 3 or 4 record always carries ``port`` (null for none);
    a record without the key predates ports, so its port is unknown. A current record
    holds ``owner_digest`` (exact bytes, marked ``owner_digest_exact``) and
    ``owner_digest_lower`` (lowercased bytes) with a null ``owner``; an older record
    holds ``owner`` text (one segment), or an ``owner_digest`` of the lowercased owner
    (several segments), which is read as its lowercased digest."""
    if not isinstance(remote, Mapping):
        return None
    host, owner, name = _text(remote.get("host")), _text(remote.get("owner")), _text(remote.get("name"))
    digest = _text(remote.get("owner_digest"))
    if host is None or name is None or (owner is None) == (digest is None):
        return None
    port = remote.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
        return None
    if digest is not None and remote.get("owner_digest_exact") is not True:
        # A legacy nested digest hashed the lowercased owner: it is the lowercased
        # digest, and the exact one is unknown.
        return RemoteIdentity(host, port, owner, name, digest, "port" in remote, digest, True)
    return RemoteIdentity(
        host, port, owner, name, digest, "port" in remote, _text(remote.get("owner_digest_lower")), False
    )


def _owner_keys(identity: RemoteIdentity) -> tuple[str | None, str | None]:
    """(exact-bytes digest, lowercased digest) of the owner; either is None when the
    identity cannot supply it. Legacy owner text yields both."""
    if identity.owner is not None:
        return _sha256(identity.owner), _sha256(identity.owner.lower())
    exact = None if identity.digest_lowercased else identity.owner_digest
    return exact, identity.owner_digest_lower


def _owners_match(left: RemoteIdentity, right: RemoteIdentity) -> bool:
    """Exact digests decide when both sides carry one, so case-distinct owners stay
    distinct. When either side is a legacy lowercased digest, the lowercased digests
    decide: that is the most a legacy record can say."""
    (left_exact, left_lower), (right_exact, right_lower) = _owner_keys(left), _owner_keys(right)
    if left_exact is not None and right_exact is not None:
        return left_exact == right_exact
    return left_lower is not None and left_lower == right_lower


def same_remote(left: RemoteIdentity, right: RemoteIdentity) -> bool:
    """Whether two identities name one remote. Ports are compared only when both are
    known; an unknown port (a pre-schema-3 record) matches any port."""
    if (left.host, left.name) != (right.host, right.name):
        return False
    if left.port_known and right.port_known and left.port != right.port:
        return False
    return _owners_match(left, right)


__all__ = ["RemoteIdentity", "identity_from_record", "parse_remote_parts", "same_remote"]
