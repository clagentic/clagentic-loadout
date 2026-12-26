"""origin -- what a checkout's origin is, its refs, and the credential its host
may be given.

The URL is read from the checkout; every call that goes out is made from an
empty repository of this module's own, so nothing the checkout configures (an
ssh command, a helper, an upload-pack program) is in force. A token is resolved
only for a host this package may send one to.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.git_origin import host_of, parse_origin_url
from clagentic_loadout.merge.pre_check_env import without_git_location
from clagentic_loadout.platform_detect import (
    DEFAULT_GITHUB_HOSTNAME,
    PLATFORM_FORGEJO,
    PLATFORM_GITHUB,
)
from clagentic_loadout.push.git_hermeticity import neutralize_ambient_git_env
from clagentic_loadout.push.git_push import git_ls_remote_with_token
from clagentic_loadout.transport.destination_rule import require_credentialed_url
from clagentic_loadout.unshipped.git_read import Checkout, GitReadError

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


def token_may_travel(url: str) -> bool:
    """False for a destination that takes no token: a local path, ssh, or a host
    or scheme the destination rule refuses."""
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    if scheme not in ("http", "https"):
        return False
    try:
        require_credentialed_url(url)
    except Exception:  # any refusal means the same: send nothing
        return False
    return True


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
    secret, no_secret = None, ""
    if token_may_travel(url):
        try:
            secret = token()
        except OriginError as exc:
            no_secret = f" ({exc})"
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
            raise OriginError(f"ls-remote of origin was not made: {type(exc).__name__}{no_secret}") from exc
    if done.returncode != 0:
        explanation = getattr(done, "explanation", "")
        raise OriginError(
            f"ls-remote of origin failed with exit {done.returncode}{no_secret}"
            + (f": {explanation}" if explanation else "")
        )
    return parse_ls_remote(done.stdout)
