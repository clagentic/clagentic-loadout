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

An address is read one way, as the HTTP client dials it: an authority that is a
host name, an IPv4 address or a bracketed IPv6 address with an optional numeric
port. Any other address is not an accepted destination, and a configured value
that cannot be read that way names no host and is not printed.

A command-line option, an environment variable and a git remote can supply an
address; none of them adds to the accepted set. The two allowed-host lists keep
their own narrowing behaviour in their own guards.

Enforced at two points:

  - `require_configured_git_host`, called by each verb on its Forgejo path
    before a token is minted;
  - `require_credentialed_destination`, called by the shared sender on the
    request it is about to send with a token, so a caller that skipped the
    first cannot send one.

GitHub requests go to GitHub's own hosts, over https only, and are accepted by
the sender without consulting the config file.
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
#: The one shape of an authority that is compared, dialled or printed.
_AUTHORITY_RE = re.compile(
    r"\A(?:[A-Za-z0-9._\-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?\Z"
)
_GITHUB_AUTHORITY_RE = re.compile(
    rf"\A([a-z0-9\-]+\.)*{re.escape(DEFAULT_GITHUB_HOSTNAME)}(:[0-9]+)?\Z"
)


class DestinationRefusedError(Exception):
    """A credentialed request names a destination the user-level config does not.
    The message carries the config file path, the key and an example value, and
    never a token or the credentials part of a URL."""


class AcceptedDestination(NamedTuple):
    """One accepted `host[:port]`, the `section.key` that supplied it, and the
    scheme the entry was written with ("" when written without one). An empty
    authority is a configured value that cannot be read."""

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


def _userinfo_is_whole(value: str, authority: str) -> bool:
    """False when an "@" of *value* lies outside *authority*: where the
    credentials part ends is then in doubt."""
    return value.count("@") == authority.count("@")


def _configured_destination(value: str, key: str) -> AcceptedDestination:
    """The destination a config value names, without credentials; an empty
    authority when the value cannot be read."""
    value = value.strip()
    unreadable = AcceptedDestination("", key)
    if " " in value or not value.isprintable():
        return unreadable
    try:
        parts = urllib.parse.urlsplit(value if "//" in value else f"//{value}")
    except ValueError:
        return unreadable
    authority = parts.netloc.rpartition("@")[2]
    if not _userinfo_is_whole(value, parts.netloc) or not _AUTHORITY_RE.match(authority):
        return unreadable
    return AcceptedDestination(authority, key, parts.scheme)


def configured_git_host(config_root: str | Path | None = None) -> AcceptedDestination | None:
    """The git host the user-level config names, or None."""
    for section in (GIT_HOST_CONFIG_SECTION, LEGACY_GIT_HOST_CONFIG_SECTION):
        value = load_user_config_section(section, config_root=config_root).get(
            GIT_HOST_CONFIG_KEY_BASE_URL
        )
        if isinstance(value, str) and value:
            return _configured_destination(value, f"{section}.{GIT_HOST_CONFIG_KEY_BASE_URL}")
    return None


def _configured_entries(config_root: str | Path | None) -> list[AcceptedDestination]:
    """Every entry of the config file that names, or fails to name, a
    destination."""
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
    return found


def accepted_destinations(
    config_root: str | Path | None = None,
) -> tuple[AcceptedDestination, ...]:
    """Every destination a credentialed request may go to."""
    return tuple(entry for entry in _configured_entries(config_root) if entry.authority)


def unreadable_keys(config_root: str | Path | None = None) -> tuple[str, ...]:
    """Each `section.key` that holds a value which cannot be read."""
    return tuple(
        dict.fromkeys(
            entry.key for entry in _configured_entries(config_root) if not entry.authority
        )
    )


def _as_dialled(url: str) -> tuple[str, str] | None:
    """(scheme, authority) exactly as the HTTP client reads *url*, or None.

    Read through `urllib.request.Request`, which unquotes the authority before
    connecting, so what is judged is what is dialled."""
    try:
        request = urllib.request.Request(url)
    except ValueError:
        return None
    if request.type not in ("http", "https") or not request.host:
        return None
    return request.type, request.host


def _dialled_authority(url: str) -> tuple[str, str] | None:
    """(scheme, authority) the HTTP client would connect to for *url*, or None
    when the authority is not a plain host and optional port."""
    dialled = _as_dialled(url)
    if dialled is None or not _AUTHORITY_RE.match(dialled[1]):
        return None
    return dialled


def is_readable_address(url: str) -> bool:
    """True when *url* can be read as a destination at all."""
    return _dialled_authority(url) is not None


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
    dialled = _as_dialled(url)
    if dialled is None or not _userinfo_is_whole(url, dialled[1]):
        return _UNPRINTABLE
    authority = dialled[1].rpartition("@")[2]
    if not _AUTHORITY_RE.match(authority):
        return _UNPRINTABLE
    return f"{dialled[0]}://{authority}"


def _refusal(url: str, config_root: str | Path | None) -> str:
    path = user_config_path(config_root)
    missing = "" if path.exists() else " (this file does not exist)"
    accepted = accepted_destinations(config_root)
    named = (
        "it names " + ", ".join(f"{entry.address} ({entry.key})" for entry in accepted)
        if accepted
        else "it names no git host"
    )
    for unread in unreadable_keys(config_root):
        named += f"; the value of {unread} cannot be read, so it names no host"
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


def require_credentialed_url(url: str) -> None:
    """Raise DestinationRefusedError unless a token may be sent to *url*: a
    GitHub host over https, or an accepted destination."""
    dialled = _dialled_authority(url)
    if dialled is not None and _GITHUB_AUTHORITY_RE.match(dialled[1].lower()):
        if dialled[0] != "https":
            raise DestinationRefusedError(
                f"a request with a credential to GitHub is sent only over https, and "
                f"{_printable(url)} is not; use https."
            )
        return
    require_configured_git_host(url)


def require_credentialed_destination(request: urllib.request.Request) -> None:
    """The sender's check on a request that carries a token."""
    require_credentialed_url(request.full_url)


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
    "is_readable_address",
    "require_configured_git_host",
    "require_credentialed_destination",
    "require_credentialed_url",
    "unreadable_keys",
]
