"""workfile.config -- the ``workfiles`` section of the user-level config file.

    workfiles:
      dir: <absolute path>     # where the files are kept
      default_days: 7          # the life of a put without --days
      max_days: 30             # the longest life
      max_total_mb: 100        # all live files together, 1 MB = 1048576 bytes

Only the user's own file is read. It is read strictly: a limit that cannot be
read is reported, never replaced by a looser default.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.artifact_store import StoreKind, resolve_root
from clagentic_loadout.transport.provider_config import (
    UserConfigError,
    load_user_config_strict,
    user_config_path,
)

CONFIG_SECTION = "workfiles"
KEY_DIR = "dir"
KEY_DEFAULT_DAYS = "default_days"
KEY_MAX_DAYS = "max_days"
KEY_MAX_TOTAL_MB = "max_total_mb"
CONFIG_SECRET_KEYS = (
    {
        "section": CONFIG_SECTION,
        "reason": "a directory path and three numbers; no key holds a secret",
    },
)

DIR_ENV_VAR = "CLAGENTIC_LOADOUT_WORKFILES_DIR"
STORE_KIND = StoreKind("working files", DIR_ENV_VAR, CONFIG_SECTION, KEY_DIR, "workfiles")

_DEFAULTS = {KEY_DEFAULT_DAYS: 7, KEY_MAX_DAYS: 30, KEY_MAX_TOTAL_MB: 100}
#: Upper bound of a number in the section: every end stays a date that can be
#: printed, and no setting amounts to "for ever".
_LARGEST = {KEY_DEFAULT_DAYS: 36500, KEY_MAX_DAYS: 36500, KEY_MAX_TOTAL_MB: 1 << 30}
BYTES_PER_MB = 1024 * 1024


class ConfigInvalidError(ValueError):
    """The user config file or its ``workfiles`` section cannot be used."""


@dataclass(frozen=True)
class Settings:
    root: Path
    default_days: int
    max_days: int
    max_total_mb: int

    @property
    def max_total_bytes(self) -> int:
        return self.max_total_mb * BYTES_PER_MB


def load(env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None) -> Settings:
    """The settings in force. Raises ConfigInvalidError. Nothing is created."""
    try:
        raw = load_user_config_strict(config_root)
    except UserConfigError as exc:
        raise ConfigInvalidError(str(exc)) from exc
    where = str(user_config_path(config_root))
    section = (raw or {}).get(CONFIG_SECTION)
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise ConfigInvalidError(f"{where}: {CONFIG_SECTION} must be a mapping")
    unknown = sorted(str(key) for key in set(section) - {KEY_DIR, *_DEFAULTS})
    if unknown:
        raise ConfigInvalidError(f"{where}: {CONFIG_SECTION} has unknown keys {unknown}")
    numbers = {}
    for key, default in _DEFAULTS.items():
        value = section.get(key, default)
        if type(value) is not int or not 1 <= value <= _LARGEST[key]:
            raise ConfigInvalidError(
                f"{where}: {CONFIG_SECTION}.{key} must be a whole number from 1 to "
                f"{_LARGEST[key]}, found {value!r}"
            )
        numbers[key] = value
    directory = section.get(KEY_DIR)
    if directory is not None and not (isinstance(directory, str) and directory.strip()):
        raise ConfigInvalidError(f"{where}: {CONFIG_SECTION}.{KEY_DIR} must be a non-empty string")
    root = resolve_root(STORE_KIND, env, config_root=config_root)
    # A relative place would be another store in every directory a call starts in.
    if not root.is_absolute():
        raise ConfigInvalidError(
            f"the {STORE_KIND.label} directory {str(root)!r} is not an absolute path; set "
            f"{DIR_ENV_VAR} or {CONFIG_SECTION}.{KEY_DIR} to one"
        )
    return Settings(root, **numbers)
