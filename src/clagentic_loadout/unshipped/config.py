"""The `unshipped` section of the user-level config file.

    unshipped:
      repos:
        <short name>:
          path: <the checkout>
          version_command: [<argv>, ...]   # optional

The version command is read from the user's own file only, never from anything
a repository holds: a repository must not be able to name a command that a
reading role then runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.transport.provider_config import (
    UserConfigError,
    load_user_config_strict,
    user_config_path,
)

CONFIG_SECTION = "unshipped"
KEY_REPOS = "repos"
KEY_PATH = "path"
KEY_VERSION_COMMAND = "version_command"
CONFIG_SECRET_KEYS = (
    {
        "section": CONFIG_SECTION,
        "reason": "version command argv after argv[0] can carry a secret",
        "argv_paths": (f"{KEY_REPOS}.*.{KEY_VERSION_COMMAND}",),
    },
)


class ConfigInvalidError(ValueError):
    """The user-level config file or its `unshipped` section cannot be used."""


@dataclass(frozen=True)
class RepoSpec:
    name: str
    path: Path
    version_command: tuple[str, ...] = ()


def _repo_spec(name: object, entry: object, where: str) -> RepoSpec:
    label = f"{where}: {CONFIG_SECTION}.{KEY_REPOS}.{name}"
    if not isinstance(name, str) or not isinstance(entry, dict):
        raise ConfigInvalidError(f"{label} must be a mapping with a {KEY_PATH}")
    unknown = sorted(str(key) for key in set(entry) - {KEY_PATH, KEY_VERSION_COMMAND})
    if unknown:
        raise ConfigInvalidError(f"{label} has unknown keys {unknown}")
    path = entry.get(KEY_PATH)
    if not isinstance(path, str) or not path:
        raise ConfigInvalidError(f"{label}.{KEY_PATH} must be a non-empty string")
    command = entry.get(KEY_VERSION_COMMAND, [])
    if not isinstance(command, list) or not all(isinstance(a, str) and a for a in command):
        # The value is not echoed: an argument can carry a secret.
        raise ConfigInvalidError(f"{label}.{KEY_VERSION_COMMAND} must be a list of non-empty strings")
    return RepoSpec(name, Path(path).expanduser(), tuple(command))


def load_repos(config_root: str | Path | None = None) -> tuple[RepoSpec, ...]:
    """Every configured repository, in file order; empty when there is no file
    or no section.

    Raises ConfigInvalidError."""
    try:
        raw = load_user_config_strict(config_root)
    except UserConfigError as exc:
        raise ConfigInvalidError(str(exc)) from exc
    where = str(user_config_path(config_root))
    if raw is None or CONFIG_SECTION not in raw:
        return ()
    section = raw[CONFIG_SECTION]
    repos = section.get(KEY_REPOS) if isinstance(section, dict) else None
    if not isinstance(repos, dict) or set(section) - {KEY_REPOS}:
        raise ConfigInvalidError(f"{where}: {CONFIG_SECTION} must hold one mapping, {KEY_REPOS}")
    return tuple(_repo_spec(name, entry, where) for name, entry in repos.items())
