"""repo_test.config_env — the user config key ``test.env``: variables for the test
command of one repository, for the kinds of run an entry names.

Every entry is checked on every run, so a malformed one is never dropped silently.
No message holds a value of ``set``: a value may be a secret.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from clagentic_loadout.child_sandbox import parse_env_override
from clagentic_loadout.repo_test.repo_match import repo_matches
from clagentic_loadout.repo_test.spec import MODE_FILES, MODE_FULL, MODE_IMPACTED, TIER_NAME_RE
from clagentic_loadout.transport.provider_config import load_user_config_section

CONFIG_KEY_ENV = "env"
_ENTRY_KEYS = ("repo", "runs", "set")
# A mode word in `runs` always means the mode, never a tier of the same name.
_MODE_WORDS = (MODE_FULL, MODE_IMPACTED, MODE_FILES)
# A name is shown only when it has this shape, so text such as `NAME=value` typed as a
# name is not echoed.
_SHOWN_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


class ConfigEnvError(ValueError):
    """``test.env`` is malformed. The message names the key path."""


def _checked_variable(where: str, name: Any, value: Any) -> None:
    shown = f" {name!r}" if isinstance(name, str) and _SHOWN_NAME_RE.match(name) else ""
    if not isinstance(value, str):
        raise ConfigEnvError(f"{where}: the value of the variable{shown} is not a text; quote it")
    valid = isinstance(name, str) and "=" not in name
    if valid:
        try:
            parse_env_override(f"{name}={value}")
        except ValueError:
            valid = False
    if not valid:
        raise ConfigEnvError(
            f"{where}: the variable{shown} is refused, as --env refuses it: a name is upper-case letters, "
            "digits and '_', not PATH, TMPDIR, HOME or LD_*, and a value holds no NUL character"
        )


def _checked_entry(where: str, entry: Any) -> tuple[str, list[str], dict[str, str]]:
    if not isinstance(entry, dict):
        raise ConfigEnvError(f"{where} is not a mapping of {', '.join(_ENTRY_KEYS)}")
    for key in _ENTRY_KEYS:
        if key not in entry:
            raise ConfigEnvError(f"{where}.{key} is missing")
    for key in entry:
        if key not in _ENTRY_KEYS:
            raise ConfigEnvError(f"{where} has an unknown key {key!r}")
    repo, runs, variables = (entry[key] for key in _ENTRY_KEYS)
    if not isinstance(repo, str) or not repo:
        raise ConfigEnvError(f"{where}.repo is not a non-empty text")
    if not isinstance(runs, list) or not runs or not all(
        isinstance(run, str) and TIER_NAME_RE.match(run) for run in runs
    ):
        raise ConfigEnvError(f"{where}.runs is not a non-empty list of modes and tier names")
    if not isinstance(variables, dict) or not variables:
        raise ConfigEnvError(f"{where}.set is not a non-empty mapping of variable name to text")
    for name, value in variables.items():
        _checked_variable(f"{where}.set", name, value)
    return repo, runs, variables


def variables_for_run(
    repo: Mapping[str, Any], mode: str, tier: str | None, *, config_root: str | Path | None = None
) -> dict[str, str]:
    """The variables ``test.env`` sets for a run of *mode* (of the tier *tier*) in the
    recorded repository *repo*. Raises ConfigEnvError when the key is malformed or two
    matching entries set the same variable."""
    section = load_user_config_section("test", config_root=config_root)
    if CONFIG_KEY_ENV not in section:
        return {}
    path = f"test.{CONFIG_KEY_ENV}"
    entries = section[CONFIG_KEY_ENV]
    if not isinstance(entries, list):
        raise ConfigEnvError(f"{path} is not a list of entries")
    checked = [_checked_entry(f"{path}.{index}", entry) for index, entry in enumerate(entries)]
    found: dict[str, str] = {}
    set_by: dict[str, int] = {}
    for index, (wanted, runs, variables) in enumerate(checked):
        named = tier in runs and tier not in _MODE_WORDS if tier is not None else mode in runs
        if not named or not repo_matches(repo, wanted):
            continue
        for name, value in variables.items():
            if name in found:
                raise ConfigEnvError(f"{path}.{set_by[name]}.set and {path}.{index}.set both set {name!r} for this run")
            found[name] = value
            set_by[name] = index
    return found


__all__ = ["CONFIG_KEY_ENV", "ConfigEnvError", "variables_for_run"]
