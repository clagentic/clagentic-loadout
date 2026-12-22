"""transport.destination_rule -- credentialed requests go to the configured git
host.

The one rule every Forgejo verb and the shared sender apply. A destination is
accepted when its host and port match an entry of the USER-LEVEL config file:

  - `forgejo.base_url`, or `git_host.base_url` when `forgejo` has none;
  - any entry of `read_host_guard.allowed_hosts` or
    `push_host_guard.allowed_hosts`.

An entry written with a scheme accepts that scheme only, with the scheme's
default port the same written or not. An entry written without one accepts
either scheme and matches the port exactly as written.

A command-line option, an environment variable and a git remote can supply an
address; none of them adds to the accepted set. The two allowed-host lists keep
their own narrowing behaviour in their own guards.

Enforced at two points:

  - `require_configured_git_host`, called by each verb on its Forgejo path
    before a token is minted;
  - `require_credentialed_destination`, called by the shared sender on the
    request it is about to send with a token, so a caller that skipped the
    first cannot send one.

GitHub requests go to GitHub's own fixed hosts and are accepted by the sender
without consulting the config file.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NamedTuple

from clagentic_loadout.platform_detect import DEFAULT_GITHUB_HOSTNAME
from clagentic_loadout.transport.host_guard_resolve import (
    PUSH_HOST_CONFIG_KEY,
    PUSH_HOST_CONFIG_SECTION,
    load_configured_hosts,
)
from clagentic_loadout.transport.host_match import host_matches
from clagentic_loadout.transport.provider_config import load_user_config_section, user_config_path
from clagentic_loadout.transport.read_host_guard import (
    READ_HOST_CONFIG_KEY,
    READ_HOST_CONFIG_SECTION,
)

#: User-level config section naming the Forgejo base URL, its pre-rename name,
#: and the key inside either.
GIT_HOST_CONFIG_SECTION = "forgejo"
LEGACY_GIT_HOST_CONFIG_SECTION = "git_host"
GIT_HOST_CONFIG_KEY_BASE_URL = "base_url"

#: The value a refusal shows as an example of the key to set.
EXAMPLE_BASE_URL = "https://git.example.com"

_DEFAULT_PORTS = {"http": "80", "https": "443"}

_UNPRINTABLE = "<unreadable address>"
_PRINTABLE_AUTHORITY_RE = re.compile(r"\A[A-Za-z0-9._\-\[\]:]+\Z")
_GITHUB_AUTHORITY_RE = re.compile(
    rf"\A([a-z0-9\-]+\.)*{re.escape(DEFAULT_GITHUB_HOSTNAME)}(:[0-9]+)?\Z"
)


class DestinationRefusedError(Exception):
    """A credentialed request names a destination the user-level config does not.
    The message carries the config file path, the key and an example value, and
    never a token or the credentials part of a URL."""


class AcceptedDestination(NamedTuple):
    """One accepted `host[:port]`, the `section.key` that supplied it, and the
    scheme the entry was written with ("" when written without one)."""

    authority: str
    key: str
    scheme: str = ""

    @property
    def address(self) -> str:
        """The entry as a person reads it, with its scheme when it has one."""
        return f"{self.scheme}://{self.authority}" if self.scheme else self.authority


class _MalformedList(Exception):
    """A malformed allowed-host list adds nothing to the accepted set; the guard
    that owns the list reports the malformation itself."""

    def __init__(self, config_path: Path, *, received: object, detail: str | None = None) -> None:
        super().__init__(str(config_path))


def _configured_destination(value: str, key: str) -> AcceptedDestination:
    """The destination a config value names, without credentials; an empty
    authority when it cannot be parsed."""
    try:
        parts = urllib.parse.urlsplit(value if "//" in value else f"//{value}")
    except ValueError:
        return AcceptedDestination("", key)
    return AcceptedDestination(parts.netloc.rpartition("@")[2], key, parts.scheme)


def configured_git_host(config_root: str | Path | None = None) -> AcceptedDestination | None:
    """The git host the user-level config names, or None."""
    for section in (GIT_HOST_CONFIG_SECTION, LEGACY_GIT_HOST_CONFIG_SECTION):
        value = load_user_config_section(section, config_root=config_root).get(
            GIT_HOST_CONFIG_KEY_BASE_URL
        )
        if isinstance(value, str) and value:
            return _configured_destination(value, f"{section}.{GIT_HOST_CONFIG_KEY_BASE_URL}")
    return None


def accepted_destinations(
    config_root: str | Path | None = None,
) -> tuple[AcceptedDestination, ...]:
    """Every destination a credentialed request may go to."""
    host = configured_git_host(config_root)
    found = [] if host is None else [host]
    for section, key in (
        (READ_HOST_CONFIG_SECTION, READ_HOST_CONFIG_KEY),
        (PUSH_HOST_CONFIG_SECTION, PUSH_HOST_CONFIG_KEY),
    ):
        try:
            entries = load_configured_hosts(
                config_root=config_root,
                config_section=section,
                config_key=key,
                invalid_config_error=_MalformedList,
            )
        except _MalformedList:
            entries = None
        found.extend(
            _configured_destination(entry, f"{section}.{key}") for entry in sorted(entries or ())
        )
    return tuple(entry for entry in found if entry.authority)


def _dialled_authority(url: str) -> tuple[str, str] | None:
    """(scheme, authority) the HTTP client would connect to for *url*, or None.

    Read through `urllib.request.Request`, which unquotes the authority before
    connecting, so what is judged is what is dialled."""
    try:
        request = urllib.request.Request(url)
    except ValueError:
        return None
    authority = request.host
    if request.type not in ("http", "https") or not authority:
        return None
    if "/" in authority or "@" in authority:
        return None
    return request.type, authority


def _entry_accepts(entry: AcceptedDestination, scheme: str, authority: str) -> bool:
    if not entry.scheme:
        return host_matches(authority, entry.authority)
    if entry.scheme != scheme:
        return False
    default = f":{_DEFAULT_PORTS[scheme]}"
    return host_matches(authority.removesuffix(default), entry.authority.removesuffix(default))


def is_accepted_destination(url: str, *, config_root: str | Path | None = None) -> bool:
    """True when an accepted entry covers *url*'s scheme, host and port."""
    dialled = _dialled_authority(url)
    if dialled is None:
        return False
    return any(_entry_accepts(entry, *dialled) for entry in accepted_destinations(config_root))


def _printable(url: str) -> str:
    """scheme://host[:port] of *url*, or a placeholder when printing any part of
    it could print a credential."""
    try:
        parts = urllib.parse.urlsplit(url)
        netloc = parts.netloc.rpartition("@")[2]
        _ = urllib.parse.urlsplit(f"//{netloc}").port
    except ValueError:
        return _UNPRINTABLE
    if ("@" in url and "@" not in parts.netloc) or not _PRINTABLE_AUTHORITY_RE.match(netloc):
        return _UNPRINTABLE
    return f"{parts.scheme}://{netloc}" if parts.scheme else netloc


def _refusal(url: str, config_root: str | Path | None) -> str:
    path = user_config_path(config_root)
    missing = "" if path.exists() else " (this file does not exist)"
    accepted = accepted_destinations(config_root)
    named = (
        "it names " + ", ".join(f"{entry.address} ({entry.key})" for entry in accepted)
        if accepted
        else "it names no git host"
    )
    key = f"{GIT_HOST_CONFIG_SECTION}.{GIT_HOST_CONFIG_KEY_BASE_URL}"
    return (
        f"credentialed requests go to the configured git host, and {_printable(url)} is not "
        f"it. The user-level config file read is {path}{missing}; {named}. Set {key} in that "
        f"file, for example:\n"
        f"  {GIT_HOST_CONFIG_SECTION}:\n"
        f"    {GIT_HOST_CONFIG_KEY_BASE_URL}: {EXAMPLE_BASE_URL}"
    )


def require_configured_git_host(url: str, *, config_root: str | Path | None = None) -> None:
    """Raise DestinationRefusedError unless *url* is on an accepted destination.
    A verb calls this on its Forgejo path before it mints a token."""
    if not is_accepted_destination(url, config_root=config_root):
        raise DestinationRefusedError(_refusal(url, config_root))


def require_credentialed_destination(request: urllib.request.Request) -> None:
    """The sender's check on a request that carries a token: GitHub's hosts, or
    an accepted destination."""
    dialled = _dialled_authority(request.full_url)
    if dialled is not None and _GITHUB_AUTHORITY_RE.match(dialled[1].lower()):
        return
    require_configured_git_host(request.full_url)


__all__ = [
    "EXAMPLE_BASE_URL",
    "GIT_HOST_CONFIG_KEY_BASE_URL",
    "GIT_HOST_CONFIG_SECTION",
    "LEGACY_GIT_HOST_CONFIG_SECTION",
    "AcceptedDestination",
    "DestinationRefusedError",
    "accepted_destinations",
    "configured_git_host",
    "is_accepted_destination",
    "require_configured_git_host",
    "require_credentialed_destination",
]
