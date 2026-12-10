"""credential_inputs -- refuse a caller-named input file that is a credential path.

A gate-store verb runs outside the role's shell sandbox, so a file it reads on the
caller's behalf is read with the verb's reach, not the sandbox's. The credential
paths of the session profile are what the role layers carry as
``sandbox.filesystem.denyRead``; an excluded verb must not read one of them because a
caller named it. This is the one place that check lives, keyed on the same list the
layers and ``child_sandbox.credential_masks`` use (``session.layer.credential_paths_for``).

Without a session profile there are no credential paths and nothing is refused. A
session profile that cannot be read refuses, because the paths to keep out are then
unknown and the risk is a read that escapes the sandbox.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from clagentic_loadout.session.config import SessionConfigError, load_session_profile
from clagentic_loadout.session.layer import credential_paths_for


class CredentialInputRefused(Exception):
    """A named input file is, or lies under, a credential path. Nothing was read."""


def _resolved(raw: str) -> str:
    return os.path.realpath(os.path.expanduser(raw))


def refuse_credential_inputs(
    paths: Iterable[str | os.PathLike[str] | None], *, config_root: str | Path | None = None
) -> None:
    """Raise `CredentialInputRefused` when any of *paths* resolves (symlinks followed)
    to a credential path of the session profile or to a file under one. ``None``
    entries are skipped; with no path named, the profile is not read."""
    named = [os.fspath(path) for path in paths if path is not None]
    if not named:
        return
    try:
        loaded = load_session_profile(config_root=config_root)
    except SessionConfigError as exc:
        raise CredentialInputRefused(
            f"the session profile is unreadable, so the credential paths are unknown: {exc}; "
            f"{', '.join(repr(name) for name in named)} was not read"
        ) from exc
    if loaded.profile is None:
        return
    masks = [_resolved(raw) for raw in credential_paths_for(loaded.profile)]
    for name in named:
        resolved = _resolved(name)
        for mask in masks:
            if resolved == mask or resolved.startswith(mask.rstrip("/") + "/"):
                raise CredentialInputRefused(
                    f"{name!r} is a credential path of the session profile"
                    + ("" if resolved == name else f" (resolves to {resolved!r})")
                    + "; it is not read"
                )


__all__ = ["CredentialInputRefused", "refuse_credential_inputs"]
