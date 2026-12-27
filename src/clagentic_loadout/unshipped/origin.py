"""origin -- what a checkout's origin is, its refs, and the credential its host
may be given.

The URL is read from the checkout; every call that goes out is made from an
empty repository of this module's own, so nothing the checkout configures (an
ssh command, a helper, an upload-pack program) is in force. A token is resolved
only for a host this package may send one to. An origin that is a path on this
machine is not called: its refs are read in it, as a checkout's are, so no
upload-pack is started there.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from clagentic_loadout.git_origin import host_of, parse_origin_url
from clagentic_loadout.merge.pre_check_env import without_git_location
from clagentic_loadout.platform_detect import (
    DEFAULT_GITHUB_HOSTNAME,
    PLATFORM_FORGEJO,
    PLATFORM_GITHUB,
)
from clagentic_loadout.push.git_hermeticity import neutralize_ambient_git_env
from clagentic_loadout.push.git_push import git_ls_remote_with_token
from clagentic_loadout.push.push_redaction import redact_push_secrets, redact_remote_locations
from clagentic_loadout.transport.destination_rule import (
    DestinationRefusedError,
    require_credentialed_url,
)
from clagentic_loadout.unshipped.git_read import Checkout, GitReadError
from clagentic_loadout.unshipped.report import reason_of

LS_REMOTE_TIMEOUT_SECONDS = 60


class OriginError(Exception):
    """The origin, its refs or its credential cannot be had; the message is the
    reason a part reports. It never quotes the URL."""


@dataclass(frozen=True)
class Origin:
    url: str
    platform: str | None = None
    owner: str = ""
    name: str = ""

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class RemoteRefs:
    """``{ref: id}`` of the origin, and the branch its HEAD names."""

    refs: dict[str, str]
    default_branch: str = ""

    @property
    def default_tip(self) -> str:
        return self.refs.get("HEAD", "")


def read_origin(checkout: Checkout, *, forgejo_base: str) -> Origin:
    try:
        url = checkout.read("remote", "get-url", "origin").strip()
        if not url:
            raise OriginError("the checkout's origin has no URL")
        target = parse_origin_url(url)
        if target is None:
            # A path relative to the checkout means nothing outside it.
            if "://" not in url and ":" not in url:
                top = checkout.read("rev-parse", "--show-toplevel").strip()
                url = str((Path(top) / url).resolve())
            return Origin(url)
    except GitReadError as exc:
        raise OriginError(f"the checkout has no readable origin: {exc}") from exc
    if target.host == DEFAULT_GITHUB_HOSTNAME:
        platform = PLATFORM_GITHUB
    elif target.host == host_of(forgejo_base):
        platform = PLATFORM_FORGEJO
    else:
        platform = None
    return Origin(url, platform, target.owner, target.name)


def _scheme(url: str) -> str:
    return url.split("://", 1)[0].lower() if "://" in url else ""


def token_may_travel(url: str) -> bool:
    """False for a destination that takes no token: a local path, ssh, or a host
    or scheme the destination rule refuses."""
    if _scheme(url) not in ("http", "https"):
        return False
    try:
        require_credentialed_url(url)
    except DestinationRefusedError:
        return False
    return True


def _local_path(url: str) -> str | None:
    """The path on this machine *url* names, or None."""
    if _scheme(url) == "file":
        rest = url[len("file://") :]
        return unquote(rest[rest.find("/") :]) if "/" in rest else None
    return url if os.path.isabs(url) else None


def _read_local_refs(path: str) -> RemoteRefs:
    """What ls-remote would list for the repository at *path*, read without it."""
    unreadable = "the origin, a local path, is missing or is not a git repository git will read"
    directory = Path(path) if Path(path).is_dir() else Path(f"{path}.git")
    try:
        repository = Checkout(directory)
        git_dir = Path(repository.read("rev-parse", "--absolute-git-dir").strip()).resolve()
        # git searches upwards, and the origin is this path, not one above it.
        own = (directory.resolve(), (directory / ".git").resolve())
        if git_dir not in own and not (directory / ".git").is_file():
            raise OriginError(unreadable)
        listed = repository.read("for-each-ref", "--format=%(refname)%09%(objectname)%09%(*objectname)")
        refs = {}
        for line in listed.splitlines():
            ref, value, peeled = line.split("\t")
            refs[ref] = value
            # An annotated tag: a checkout may hold its commit and not the tag.
            if peeled:
                refs[f"{ref}^{{}}"] = peeled
        default = ""
        if repository.status("rev-parse", "--verify", "--quiet", "HEAD") == 0:
            refs["HEAD"] = repository.read("rev-parse", "--verify", "HEAD").strip()
            if repository.status("symbolic-ref", "--quiet", "HEAD") == 0:
                named = repository.read("symbolic-ref", "--quiet", "HEAD").strip()
                default = named.removeprefix("refs/heads/")
    except GitReadError as exc:
        # The reader's own message quotes the path, which is the origin's URL.
        raise OriginError(unreadable) from exc
    return RemoteRefs(refs, default)


def parse_ls_remote(text: str) -> RemoteRefs:
    refs: dict[str, str] = {}
    default = ""
    for line in text.splitlines():
        value, tab, ref = line.partition("\t")
        if not tab:
            continue
        if value.startswith("ref: "):
            if ref == "HEAD":
                default = value.removeprefix("ref: ").removeprefix("refs/heads/")
            continue
        refs[ref] = value
    return RemoteRefs(refs, default)


def list_remote_refs(url: str, token: Callable[[], str | None]) -> RemoteRefs:
    """Every ref of *url*. *token* is asked only when the destination may have
    one; when it gives none the read is made without.

    Raises OriginError."""
    local = _local_path(url)
    if local is not None:
        return _read_local_refs(local)
    secret, no_secret = None, ""
    if token_may_travel(url):
        try:
            secret = token()
        except OriginError as exc:
            no_secret = f" ({exc})"
    elif _scheme(url) in ("http", "https"):
        no_secret = (
            " (no token was sent: the destination rule accepts none for this origin's "
            "scheme and host)"
        )
    with tempfile.TemporaryDirectory(prefix="loadout-unshipped-") as neutral:
        try:
            subprocess.run(
                ["git", "init", "--quiet", "--bare", neutral],
                check=True,
                capture_output=True,
                env=neutralize_ambient_git_env(without_git_location(os.environ)),
            )
            done = git_ls_remote_with_token(
                url, None, secret, Path(neutral), timeout=LS_REMOTE_TIMEOUT_SECONDS
            )
        except subprocess.TimeoutExpired as exc:
            raise OriginError(
                f"ls-remote of origin did not answer in {LS_REMOTE_TIMEOUT_SECONDS} seconds{no_secret}"
            ) from exc
        except Exception as exc:  # every refusal of the hardened read is a reason
            said = redact_push_secrets(
                redact_remote_locations(reason_of(exc), (url,)),
                known_secrets=(secret,) if secret else (),
            )
            raise OriginError(f"ls-remote of origin was not made: {said}{no_secret}") from exc
    if done.returncode != 0:
        explanation = getattr(done, "explanation", "")
        raise OriginError(
            f"ls-remote of origin failed with exit {done.returncode}{no_secret}"
            + (f": {explanation}" if explanation else "")
        )
    return parse_ls_remote(done.stdout)
