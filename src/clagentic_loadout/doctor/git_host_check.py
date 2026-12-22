"""doctor.git_host_check -- which git host credentialed Forgejo requests may go
to, and whether an address in use is outside it.

Reports the accepted destinations with the config key that supplied each. An
address in use (from the environment, or the http(s) origin remote of the
repository) that is outside them is a warning, not a failure: this check mints
nothing and sends nothing.
"""

from __future__ import annotations

import os
from pathlib import Path

from clagentic_loadout.doctor.checks import CheckResult
from clagentic_loadout.platform_detect import PLATFORM_FORGEJO, detect_platform_from_url
from clagentic_loadout.push.errors import RemoteResolutionError
from clagentic_loadout.push.git_coords import parse_forgejo_coords, read_remote_url_best_effort
from clagentic_loadout.transport.destination_rule import (
    accepted_destinations,
    is_accepted_destination,
    unreadable_keys,
)
from clagentic_loadout.transport.git_host_api import (
    DEFAULT_GIT_HOST_BASE_URL,
    resolve_git_host_base,
)
from clagentic_loadout.transport.provider_config import user_config_path

CHECK_NAME = "git_host_destination"


def _addresses_in_use(
    repo_root: str | Path | None, config_root: str | Path | None, env: dict[str, str]
) -> list[tuple[str, str]]:
    """(source, base url) of each Forgejo address this invocation would use."""
    found = []
    base = resolve_git_host_base(None, env=env, config_root=config_root)
    # The built-in default is what an unconfigured install resolves to, not an
    # address anyone chose.
    if base != DEFAULT_GIT_HOST_BASE_URL:
        found.append(("the resolved git-host base URL", base))
    remote = "" if repo_root is None else read_remote_url_best_effort(Path(repo_root))
    if remote and detect_platform_from_url(remote) == PLATFORM_FORGEJO:
        try:
            api_base, _owner, _repo = parse_forgejo_coords(remote)
        except RemoteResolutionError:
            return found
        found.append(("the origin remote", api_base))
    return found


def check_git_host_destination(
    *,
    repo_root: str | Path | None = None,
    config_root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> CheckResult:
    active_env = env if env is not None else dict(os.environ)
    accepted = accepted_destinations(config_root)
    outside = [
        source
        for source, base in _addresses_in_use(repo_root, config_root, active_env)
        if not is_accepted_destination(base, config_root=config_root)
    ]
    path = user_config_path(config_root)
    named = (
        ", ".join(f"{entry.address} ({entry.key})" for entry in accepted)
        if accepted
        else "none, so credentialed Forgejo calls are refused"
    )
    unreadable = unreadable_keys(config_root)
    for key in unreadable:
        named += f"; the value of {key} cannot be read, so it names no host"
    summary = f"configured git host: {named}; config file {path}"
    if outside:
        summary = (
            f"WARNING: {' and '.join(outside)} is outside the configured git host, so "
            f"credentialed calls to it are refused; {summary}"
        )
    return CheckResult(
        name=CHECK_NAME,
        ok=True,
        summary=summary,
        resolved={
            "config_path": str(path),
            "accepted": [
                {"host": entry.authority, "scheme": entry.scheme, "key": entry.key}
                for entry in accepted
            ],
            "outside": outside,
            "unreadable": list(unreadable),
        },
    )


__all__ = ["CHECK_NAME", "check_git_host_destination"]
