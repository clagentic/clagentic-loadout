"""push.verify_config -- per-repo declaration of the verification commands
`loadout-push` runs before it opens or updates a PR.

Reads the SAME single sectioned per-repo config file every other `push:`
section owner resolves through (`repo_config.resolve_repo_config_path`); this
module owns the `push.verify` key: a list of `{name, argv, timeout_seconds}`
entries, each optionally `detached_recorded: true` (a `clagentic-loadout test run`
started as a recorded detached run; see push.detached_verify).

DEFAULT NO-OP: a repo with no file, no `push:` section, or an ABSENT `verify`
key (an explicit `verify: null` is malformed) gets an empty entry tuple, and the push path is byte-identical to a build
without this feature.

TRUST MODEL: this is REPO-LOCAL config, like `push.scratch_patterns`, but
unlike those it names commands that EXECUTE. That is acceptable here because
the commands run in the pushing checkout, as the pushing user, against that
same checkout's own content -- the party who can edit this file can already
run arbitrary code there (a Makefile, a git hook, a test file). It is not a
credential-minting or cross-repo surface, so unlike the user-level-only
`credentials:` tier it stays repo-local. Hardening that DOES apply: `argv` is
an argument LIST executed without a shell (no expansion, no pipes, no
injection through a branch name or PR title), and the child runs with an
ALLOWLISTED environment (push.verify_run.build_child_env): the minted push
credential is never added, and credential-shaped variables of the pushing
process are not inherited. An entry may name further variables to pass
through with `env_passthrough`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from clagentic_loadout.child_sandbox import ENV_NAME_RE, parse_cache_env, parse_env_passthrough
from clagentic_loadout.merge.post_merge import is_test_run
from clagentic_loadout.numeric_validation import is_finite_positive_number
from clagentic_loadout.repo_config import (
    DEFAULT_CONFIG_RELATIVE_PATH,
    resolve_repo_config_path,
)

CONFIG_SECTION_PUSH = "push"
CONFIG_KEY_VERIFY = "verify"
#: Per-entry opt-in: run the entry as a recorded detached test run (see
#: push.detached_verify) instead of waiting for it inside the push.
CONFIG_KEY_DETACHED_RECORDED = "detached_recorded"
#: Flags the detached form adds itself; an entry that already names one is ambiguous.
DETACHED_RESERVED_FLAGS = ("--detach", "--expect-head")
#: Secret-key disposition of `push:` for `config show`: a verify entry is a
#: command whose arguments can carry a secret; the other push keys are patterns,
#: flags and branch names.
CONFIG_SECRET_KEYS = (
    {
        "section": CONFIG_SECTION_PUSH,
        "argv_paths": (f"{CONFIG_KEY_VERIFY}.*.argv",),
        "reason": "verify command argv after argv[0] can carry a secret",
    },
)

#: Applied when an entry omits `timeout_seconds`. Generous on purpose: the
#: first consumers run real builds, and a too-tight silent default would turn
#: into spurious refusals.
DEFAULT_TIMEOUT_SECONDS = 600.0


class InvalidVerifyConfigError(ValueError):
    """Raised when `push.verify` is present but malformed."""


@dataclass(frozen=True)
class VerifyEntry:
    """One declared verification command."""

    name: str
    argv: tuple[str, ...]
    timeout_seconds: float
    #: Names of extra environment variables copied into the child's
    #: environment on top of the built-in allowlist (see push.verify_run).
    env_passthrough: tuple[str, ...] = ()
    #: True when the repository declares that this command needs the network. The
    #: sandboxed child has none otherwise (see ``child_sandbox``).
    network: bool = False
    #: Names of toolchain cache variables the launcher points at fresh per-run
    #: directories inside the sandbox's writable directory (``child_sandbox``).
    cache_env: tuple[str, ...] = ()
    #: True when the entry is a `clagentic-loadout test run` that loadout-push starts
    #: detached and reads back on a later call (push.detached_verify). Its queue time
    #: on the host lock is then outside `timeout_seconds`, which it does not use.
    detached_recorded: bool = False


_ENV_NAME_RE = ENV_NAME_RE


def parse_command_fields(raw: Mapping[str, object], name: str, where: str) -> VerifyEntry:
    """The command of one declared entry: its `argv`, `timeout_seconds`,
    `env_passthrough`, `network` and `cache_env`, validated. *name* is the entry's already-checked name and
    *where* the key path every error message leads with. Shared by every block
    that declares commands in this entry shape (`push.verify`, and the profile's
    `lint` and `build` blocks), so they cannot drift apart."""
    argv = raw.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) for a in argv)
        or not argv[0]
    ):
        raise InvalidVerifyConfigError(
            f"{where}.argv must be a non-empty list of strings (an argument "
            f"list, not a shell string), got {argv!r}."
        )

    timeout = raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if not is_finite_positive_number(timeout):
        raise InvalidVerifyConfigError(
            f"{where}.timeout_seconds must be a positive number, got {timeout!r}."
        )

    try:
        passthrough = parse_env_passthrough(raw.get("env_passthrough", []), f"{where}.env_passthrough")
    except ValueError as exc:
        raise InvalidVerifyConfigError(f"{exc}.") from exc

    network = raw.get("network", False)
    if not isinstance(network, bool):
        raise InvalidVerifyConfigError(f"{where}.network must be true or false, got {network!r}.")

    try:
        cache_env = parse_cache_env(raw.get("cache_env"), f"{where}.cache_env")
    except ValueError as exc:
        raise InvalidVerifyConfigError(f"{exc}.") from exc

    return VerifyEntry(
        name=name.strip(), argv=tuple(argv), timeout_seconds=float(timeout),
        env_passthrough=tuple(passthrough), network=network, cache_env=cache_env,
    )


def _parse_entry(raw: object, index: int, config_path: Path) -> VerifyEntry:
    where = f"{config_path}: {CONFIG_SECTION_PUSH}.{CONFIG_KEY_VERIFY}[{index}]"
    if not isinstance(raw, dict):
        raise InvalidVerifyConfigError(f"{where} must be a mapping, got {raw!r}.")

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise InvalidVerifyConfigError(f"{where}.name must be a non-empty string, got {name!r}.")

    entry = parse_command_fields(raw, name, where)
    detached = raw.get(CONFIG_KEY_DETACHED_RECORDED, False)
    if not isinstance(detached, bool):
        raise InvalidVerifyConfigError(
            f"{where} ({entry.name!r}): {CONFIG_KEY_DETACHED_RECORDED} must be true or false, "
            f"got {detached!r}."
        )
    if not detached:
        return entry
    if not is_test_run(entry.argv):
        raise InvalidVerifyConfigError(
            f"{where} ({entry.name!r}): {CONFIG_KEY_DETACHED_RECORDED} is only valid for an entry "
            f"whose argv is a `clagentic-loadout test run` command, got {describe_argv0(entry.argv)}."
        )
    named = [
        flag for flag in DETACHED_RESERVED_FLAGS
        if any(arg == flag or arg.startswith(f"{flag}=") for arg in entry.argv)
    ]
    if named:
        raise InvalidVerifyConfigError(
            f"{where} ({entry.name!r}): with {CONFIG_KEY_DETACHED_RECORDED} the argv must not name "
            f"{', '.join(named)}; loadout-push adds {' and '.join(DETACHED_RESERVED_FLAGS)} itself."
        )
    return replace(entry, detached_recorded=True)


def describe_argv0(argv: tuple[str, ...]) -> str:
    """The executable of *argv* for an error message; its arguments may carry a secret."""
    return repr(argv[0]) if argv else "an empty argv"


def load_verify_entries(
    repo_root: str | Path | None = None,
    *,
    config_relative_path: str = DEFAULT_CONFIG_RELATIVE_PATH,
) -> tuple[VerifyEntry, ...]:
    """Resolve the declared verification entries for a repo (empty tuple when
    none are configured).

    Raises:
        InvalidVerifyConfigError: the config file is unreadable YAML, or
            `push.verify` is not a list of well-formed entries with unique
            names.
    """
    if repo_root is None:
        return ()

    config_path = resolve_repo_config_path(repo_root, config_relative_path=config_relative_path)
    if not config_path.exists():
        return ()

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise InvalidVerifyConfigError(f"{config_path}: could not be read as YAML: {exc}.") from exc

    if not isinstance(raw, dict):
        return ()
    push_section = raw.get(CONFIG_SECTION_PUSH)
    if not isinstance(push_section, dict) or CONFIG_KEY_VERIFY not in push_section:
        return ()

    raw_entries = push_section[CONFIG_KEY_VERIFY]
    # An explicit `verify: null` is malformed, not "unconfigured": only an
    # absent key means not configured, so a half-edited config cannot silently
    # disable the checks.
    if not isinstance(raw_entries, list):
        raise InvalidVerifyConfigError(
            f"{config_path}: {CONFIG_SECTION_PUSH}.{CONFIG_KEY_VERIFY} must be a list, "
            f"got {raw_entries!r}."
        )

    entries = tuple(_parse_entry(item, i, config_path) for i, item in enumerate(raw_entries))
    names = [e.name for e in entries]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise InvalidVerifyConfigError(
            f"{config_path}: {CONFIG_SECTION_PUSH}.{CONFIG_KEY_VERIFY} names must be unique, "
            f"duplicated: {duplicates!r}."
        )
    return entries


__all__ = [
    "CONFIG_KEY_DETACHED_RECORDED",
    "CONFIG_KEY_VERIFY",
    "DETACHED_RESERVED_FLAGS",
    "CONFIG_SECTION_PUSH",
    "DEFAULT_TIMEOUT_SECONDS",
    "InvalidVerifyConfigError",
    "VerifyEntry",
    "load_verify_entries",
    "parse_command_fields",
]
