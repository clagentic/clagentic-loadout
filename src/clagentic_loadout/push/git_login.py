"""push.git_login -- the logins a credentialed git call of `push.git_push` answers.

git asks for every login through GIT_ASKPASS, naming the address that asks.
The script built here answers for the approved addresses only and leaves a note
when it declines, so that a failure can say what happened without reading git's
text.

A proxy written with a user name and no password is handed to git with an empty
password, so that git does not ask for one.
"""

from __future__ import annotations

import itertools
import os
import re
import shlex
import subprocess
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

from clagentic_loadout.push.git_hermeticity import RepoLocalConfigHazardError

USERNAME = "x-access-token"

_DEFAULT_PORTS = {"http": 80, "https": 443}

#: (the quote before the address, what ends the prompt): git's wording, then the
#: one a program started by a pre-push hook uses, as Git LFS does.
_WORDINGS = (("'", "': "), ('"', '"'))

#: The proxy variables git reads. It does not read HTTP_PROXY.
_PROXY_VARIABLES = ("http_proxy", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")

#: git's own words for an answer of 407, from a request or a CONNECT.
_PROXY_STATUS_RE = re.compile(r"(?:returned error:|response|HTTP code|HTTP) 407\b")

_DECLINED = (
    "A proxy or another host asked for a login and got none. A remote whose host sends git "
    "to another name or port needs the new address; a proxy that wants a login needs its "
    "password."
)
_PROXY_WANTS_PASSWORD = (
    "The proxy wants its password: write both the user name and the password in the proxy "
    "address."
)


#: Filled with the form of a config key, never the key: it can hold an address.
_LIKE_THE_GIT_HOST = (
    "the {} in this checkout's config has a user name but no password, and the address of "
    "the git host. Give the proxy its password, its port, or another host name. This step "
    "sent nothing."
)


class ProxyPasswordRefusedError(RepoLocalConfigHazardError):
    """The checkout's proxy has no password and cannot be given an empty one."""


class Login:
    """What the credentialed git calls of one operation met at login."""

    def __init__(self) -> None:
        self.emptied_proxy_password = False
        self._declined = False
        self._note: Path | None = None

    def watch(self, note: Path) -> None:
        """Take *note* as the file the current call's script writes on declining."""
        self._note = note

    def keep(self) -> None:
        """Remember the current call's note; called before its file is removed."""
        self._declined = self.declined
        self._note = None

    @property
    def declined(self) -> bool:
        return self._declined or (self._note is not None and self._note.exists())

    def explanation(self, stderr: str) -> str:
        """Fixed text naming no address, or "" when a login is not why git failed."""
        if self.declined:
            return _DECLINED
        if self.emptied_proxy_password and _PROXY_STATUS_RE.search(stderr):
            return _PROXY_WANTS_PASSWORD
        return ""


def _split(address: str) -> tuple[str, str, str | None, str]:
    """(scheme with its `://`, what follows it, user information or None, host and
    port), split as git does: the address ends at the first `/`, `?` or `#`, and
    the user information before its first `@`."""
    scheme, separator, rest = address.partition("://")
    if not separator:
        scheme, rest = "", address
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    userinfo, at, host_port = authority.partition("@")
    if not at:
        userinfo, host_port = None, authority
    return f"{scheme}{separator}", rest, userinfo, host_port


def with_empty_password(proxy: str) -> str | None:
    """*proxy* with an empty password, or None unless it has a user name (which
    may be empty) and no password."""
    scheme, rest, userinfo, _ = _split(proxy)
    if userinfo is None or ":" in userinfo:
        return None
    return f"{scheme}{userinfo}:{rest[len(userinfo):]}"


def empty_proxy_passwords(env: dict) -> bool:
    """Give each proxy variable of *env* that lacks a password an empty one;
    True when any was changed."""
    changed = False
    for name in _PROXY_VARIABLES:
        proxy = with_empty_password(env.get(name, ""))
        if proxy is not None:
            env[name] = proxy
            changed = True
    return changed


def _answered_as(proxy: str, urls: Sequence[str]) -> bool:
    """True when *proxy* has no password and the script would answer its prompt."""
    if with_empty_password(proxy) is None:
        return False
    scheme, _, _, host_port = _split(proxy)
    # git takes a proxy without a scheme as http, and asks under that scheme only.
    named = _prompted(f"{scheme.lower() or 'http://'}{host_port}")[:1]
    approved = [(s, {h.lower() for h in hosts}) for url in urls for s, hosts in _prompted(url)]
    return any(
        mine == s and {f.lower() for f in forms} & hosts
        for mine, forms in named
        for s, hosts in approved
    )


def checkout_proxy_arguments(
    env: dict, git_cwd: Path | None, remote: str, urls: Sequence[str], login: Login
) -> list[str]:
    """The git options that give the checkout's proxy for *remote* an empty
    password, when it has a user name only; [] otherwise.

    remote.<name>.proxy on the command line wins over every proxy key of the
    checkout. It is one value for the whole command, so addresses that resolve to
    different proxies are refused, as is a name `-c` cannot carry. A proxy in any
    key that the script would answer as an approved address is refused first."""

    def configured(*args: str) -> str | None:
        found = subprocess.run(
            ["git", "config", "-z", *args],
            capture_output=True,
            env=env,
            cwd=str(git_cwd) if git_cwd is not None else None,
        )
        # Not text mode: a carriage return in a key or value stays one.
        return os.fsdecode(found.stdout).removesuffix("\0") if found.returncode == 0 else None

    every = configured("--get-regexp", r"^(http|remote)\.(.*\.)?proxy$") or ""
    for found, _, proxy in (entry.partition("\n") for entry in every.split("\0")):
        if _answered_as(proxy, urls):
            form = "http.<url>.proxy" if found.startswith("http.") else "remote.<name>.proxy"
            form = "http.proxy" if found == "http.proxy" else form
            raise ProxyPasswordRefusedError(_LIKE_THE_GIT_HOST.format(form))

    # A git config key, passed as one argument.
    key = ".".join(("remote", remote, "proxy"))
    own = configured("--get", key)
    if own is not None:
        proxies = {own}
    else:
        # git looks an address up with its closing slash.
        proxies = {
            configured("--get-urlmatch", "http.proxy", f"{url.rstrip('/')}/")
            for url in urls
            if _split(url)[0].lower() in ("http://", "https://")
        }
    completed = [with_empty_password(proxy) for proxy in proxies if proxy]
    if not any(completed):
        return []
    if len(proxies) > 1 or "=" in remote or any(p.count("@") > 1 for p in proxies if p):
        raise ProxyPasswordRefusedError(
            "the proxy in this checkout's config has a user name but no password; git "
            "cannot ask for one here. Write both, or neither. This step sent nothing."
        )
    login.emptied_proxy_password = True
    # A negotiating push starts a fetch that names the address, not the remote. Without
    # this, its declined prompt would be taken as the reason for a later failure.
    return ["-c", "=".join((key, completed[0])), "-c", "push.negotiate=false"]


def _host_forms(host: str, port: str | None, default: int) -> set[str]:
    """The ways git can write a host and port in a prompt: the host as written or
    percent-encoded, the port as written or as a plain number, and the default
    port written out or left out."""
    decoded = urllib.parse.unquote(host)
    encoded = urllib.parse.quote(decoded, safe=":[]").replace("_", "%5F").replace("~", "%7E")
    ports = {""} if port is None else {f":{port}"}
    if not port or int(port) == default:
        ports |= {"", f":{default}"}
    else:
        ports.add(f":{int(port)}")
    return {f"{name}{suffix}" for name in (host, decoded, encoded) for suffix in ports}


def _prompted(address: str) -> list[tuple[str, set[str]]]:
    """(scheme, host forms) of each prompt git may make for *address*.
    An http address on the default port is also answered as https on its default
    port, never the other way."""
    scheme, _, _, host_port = _split(address)
    default = _DEFAULT_PORTS.get(scheme.removesuffix("://"))
    if default is None:
        return []
    host, port = re.fullmatch(r"(.*?)(?::(\d*))?", host_port).groups()
    schemes = [(scheme, _host_forms(host, port, default))]
    if scheme == "http://" and (not port or int(port) == default):
        schemes.append(("https://", _host_forms(host, None, _DEFAULT_PORTS["https"])))
    return schemes


def _any_case(text: str) -> str:
    """A shell pattern for *text* in any case of its letters, the rest literal."""
    return "".join(
        f"[{char.lower()}{char.upper()}]" if char.isascii() and char.isalpha() else shlex.quote(char)
        for char in text
    )


def _at_user_patterns(address: str) -> set[str]:
    """Shell patterns of the password prompts that name the user of *address*
    unencoded, when that name holds an @ and no `/`, `?` or `#`. The name is
    matched whole and literally."""
    _, _, userinfo, _ = _split(address)
    user = urllib.parse.unquote((userinfo or "").partition(":")[0])
    if "@" not in user or any(char in user for char in "/?#"):
        return set()
    return {
        shlex.quote(f"Password for {quote}{scheme}{user}@") + _any_case(host) + shlex.quote(ending)
        for scheme, hosts in _prompted(address)
        for host, (quote, ending) in itertools.product(hosts, _WORDINGS)
    }


def make_askpass_script(
    token_path: str, addresses: Sequence[str] = (), note_path: str | None = None
) -> str:
    """Build the GIT_ASKPASS shell script text.

    The script reads the token from *token_path* at call time rather than
    embedding the value inline, so the token is never present in the script
    file's own text, in process argv, or in any human-readable env dump of
    the parent process. git invokes the script once per credential prompt,
    passing the prompt string as $1. A prompt that names one of *addresses* (an
    http(s) URL each), in one of the two wordings, is answered: a username prompt
    with a fixed placeholder username, a password prompt, whatever user name it
    holds, with the token file's contents. A user name holding an @ is answered
    unencoded only when it is the one of an address. Every other prompt is
    declined, and *note_path* is then created.
    """
    usernames: set[str] = set()
    passwords: set[str] = set()
    for address in addresses:
        for scheme, hosts in _prompted(address):
            for host, (quote, ending) in itertools.product(hosts, _WORDINGS):
                named = _any_case(host) + shlex.quote(ending)
                usernames.add(shlex.quote(f"Username for {quote}{scheme}") + named)
                for user in ("", "*@"):
                    passwords.add(shlex.quote(f"Password for {quote}{scheme}") + user + named)
    note = f": > {shlex.quote(note_path)}; " if note_path else ""
    decline = f"{note}exit 1"
    # A path, a second `@`, a `?` or a `#` is no approved address, whatever follows.
    lines = ["#!/bin/sh", 'case "$1" in']
    exact = set().union(*(_at_user_patterns(address) for address in addresses))
    if exact:
        lines.append(f"  {' | '.join(sorted(exact))}) cat {shlex.quote(token_path)} ;;")
    lines.append(f"  *://*/* | *@*@* | *'?'* | *'#'*) {decline} ;;")
    if usernames:
        lines.append(f"  {' | '.join(sorted(usernames))}) echo {USERNAME} ;;")
    if passwords:
        lines.append(f"  {' | '.join(sorted(passwords))}) cat {shlex.quote(token_path)} ;;")
    lines += [f"  *) {decline} ;;", "esac", ""]
    return "\n".join(lines)


__all__ = [
    "Login",
    "ProxyPasswordRefusedError",
    "USERNAME",
    "checkout_proxy_arguments",
    "empty_proxy_passwords",
    "make_askpass_script",
    "with_empty_password",
]
