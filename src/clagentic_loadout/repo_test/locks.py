"""repo_test.locks — advisory locks that keep concurrent test runs from breaking each
other, and the per-checkout record that lets a repository skip its prepare step.

Two bounds, both advisory ``flock`` files under ``<reports root>/.locks`` (a name
that never matches a run id, so the readers of the store skip it):

* one lock per checkout, keyed by the resolved repository root, held from the start
  of the prepare step until the test command ends. A second run in the same checkout
  waits for it.
* ``N`` slots per host, taken by full runs only, so overlapping full suites in
  different checkouts do not starve each other. ``N`` is
  ``CLAGENTIC_LOADOUT_TEST_MAX_CONCURRENT_FULL``, else the user config key
  ``test.max_concurrent_full``, else ``DEFAULT_MAX_CONCURRENT_FULL``; ``0`` means no
  bound.

Waiting never refuses: a run that cannot get a lock keeps trying until its own
timeout, and then ends as ``timed_out`` like any run that passes its limit. An
``flock`` belongs to the open file, so the kernel releases it when the process ends,
by any route, including a kill.

``.prepared`` beside it holds, per checkout, the digest of the declared
``test.prepare_when`` inputs as they were when a prepare last succeeded.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clagentic_loadout.review.atomic_io import ensure_private_dir, write_json_atomic
from clagentic_loadout.transport.provider_config import load_user_config_section

MAX_CONCURRENT_FULL_ENV_VAR = "CLAGENTIC_LOADOUT_TEST_MAX_CONCURRENT_FULL"
CONFIG_KEY_MAX_CONCURRENT_FULL = "max_concurrent_full"
# Full suites are the heavy runs and the overlap that broke timing-sensitive tests was
# three or more at once; two keeps one suite running while another starts, and a host
# that wants more (or none) says so.
DEFAULT_MAX_CONCURRENT_FULL = 2
_MAX_SLOTS = 1024

LOCKS_DIR = ".locks"
PREPARED_DIR = ".prepared"
_POLL_SECONDS = 0.05


class LockError(Exception):
    """A lock file could not be opened or created."""


class LockWaitTimeout(Exception):
    """The wait for a lock passed the run's timeout. ``scope`` is ``checkout`` or ``host``."""

    def __init__(self, scope: str, waited: float) -> None:
        super().__init__(f"{scope} lock not obtained after {waited:.1f} seconds")
        self.scope = scope
        self.waited = waited


class SlotLimitError(ValueError):
    """The configured host bound is not a whole number of zero or more. The message
    names the value and where it came from."""


@dataclass
class Held:
    """The locks one run holds. ``release`` is idempotent."""

    fds: list[int] = field(default_factory=list)

    def add(self, fd: int) -> None:
        self.fds.append(fd)

    def release(self) -> None:
        while self.fds:
            fd = self.fds.pop()
            try:
                os.close(fd)
            except OSError:
                pass


def host_limit(
    env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None
) -> tuple[int, str]:
    """(slots, source) for full runs on this host; 0 slots means unbounded. Raises
    SlotLimitError naming the value and its source when the setting is malformed."""
    environ = os.environ if env is None else env
    raw = environ.get(MAX_CONCURRENT_FULL_ENV_VAR, "").strip()
    if raw:
        return _parse_limit(raw, f"the {MAX_CONCURRENT_FULL_ENV_VAR} environment variable"), "environment"
    section = load_user_config_section("test", config_root=config_root)
    if CONFIG_KEY_MAX_CONCURRENT_FULL in section:
        value = section[CONFIG_KEY_MAX_CONCURRENT_FULL]
        where = f"the test.{CONFIG_KEY_MAX_CONCURRENT_FULL} key of the user config"
        return _parse_limit(value, where), "config"
    return DEFAULT_MAX_CONCURRENT_FULL, "default"


def _parse_limit(value: Any, where: str) -> int:
    text = value.strip() if isinstance(value, str) else value
    if isinstance(text, bool) or not (
        (isinstance(text, int)) or (isinstance(text, str) and text.isascii() and text.isdigit())
    ):
        raise SlotLimitError(
            f"{value!r} from {where} is not a whole number of zero or more (0 means no bound)"
        )
    number = int(text)
    if number < 0 or number > _MAX_SLOTS:
        raise SlotLimitError(
            f"{value!r} from {where} is outside 0 to {_MAX_SLOTS} (0 means no bound)"
        )
    return number


def checkout_key(root: Path) -> str:
    return hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:32]


def _lock_dir(reports: Path) -> Path:
    path = reports / LOCKS_DIR
    try:
        ensure_private_dir(path)
    except OSError as exc:
        raise LockError(f"cannot create the lock directory {str(path)!r}: {exc}") from exc
    return path


def _try_lock(path: Path) -> int | None:
    """The descriptor of *path* when its exclusive lock was taken, else None."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise LockError(f"cannot open the lock file {str(path)!r}: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _acquire(paths: list[Path], scope: str, deadline: float | None) -> tuple[int, float]:
    """Take the first free lock of *paths*, polling until it is free or *deadline*
    (monotonic) passes. Returns (descriptor, seconds waited)."""
    started = time.monotonic()
    while True:
        for path in paths:
            fd = _try_lock(path)
            if fd is not None:
                return fd, time.monotonic() - started
        if deadline is not None and time.monotonic() >= deadline:
            raise LockWaitTimeout(scope, time.monotonic() - started)
        time.sleep(_POLL_SECONDS)


def acquire_checkout(
    held: Held, reports: Path, root: Path, deadline: float | None
) -> float:
    """Take the lock of the checkout at *root*; returns the seconds waited."""
    path = _lock_dir(reports) / f"checkout-{checkout_key(root)}.lock"
    fd, waited = _acquire([path], "checkout", deadline)
    held.add(fd)
    return waited


def acquire_host_slot(held: Held, reports: Path, slots: int, deadline: float | None) -> float:
    """Take one of *slots* host slots; returns the seconds waited."""
    directory = _lock_dir(reports)
    fd, waited = _acquire([directory / f"host-full-{index}.lock" for index in range(slots)], "host", deadline)
    held.add(fd)
    return waited


def prepared_path(reports: Path, root: Path) -> Path:
    return reports / PREPARED_DIR / f"{checkout_key(root)}.json"


def inputs_digest(root: Path, inputs: tuple[str, ...], prepare: tuple[str, ...]) -> str | None:
    """A digest of the content of *inputs* (repo-relative files) and of the *prepare*
    argv, or None when any input is missing, is not a regular file, or resolves
    outside *root*: then nothing can be said to be unchanged."""
    resolved_root = root.resolve()
    digest = hashlib.sha256()
    digest.update(json.dumps(list(prepare)).encode("utf-8"))
    for rel in sorted(inputs):
        target = (root / rel).resolve()
        try:
            target.relative_to(resolved_root)
            if not target.is_file():
                return None
            content = hashlib.sha256(target.read_bytes()).hexdigest()
        except (ValueError, OSError):
            return None
        digest.update(b"\0" + rel.encode("utf-8") + b"\0" + content.encode("ascii"))
    return digest.hexdigest()


def skip_reason(reports: Path, root: Path, current: str | None) -> str | None:
    """Why prepare may be skipped, or None when it must run: *current* is the digest
    the last successful prepare of this checkout recorded."""
    if current is None:
        return None
    try:
        recorded = json.loads(prepared_path(reports, root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, dict) or recorded.get("digest") != current:
        return None
    return "the declared test.prepare_when inputs are unchanged since the last successful prepare in this checkout"


def record_prepared(reports: Path, root: Path, digest: str | None) -> None:
    """Remember *digest* for the checkout after a successful prepare; a None digest
    (an input is missing) forgets it. A store that cannot be written only costs the
    next run its skip."""
    path = prepared_path(reports, root)
    try:
        if digest is None:
            path.unlink(missing_ok=True)
            return
        ensure_private_dir(path.parent)
        write_json_atomic(
            path,
            {"digest": digest, "recorded_at": datetime.now(timezone.utc).isoformat(), "root": str(root)},
        )
    except OSError:
        return


__all__ = [
    "CONFIG_KEY_MAX_CONCURRENT_FULL",
    "DEFAULT_MAX_CONCURRENT_FULL",
    "Held",
    "LockError",
    "LockWaitTimeout",
    "MAX_CONCURRENT_FULL_ENV_VAR",
    "SlotLimitError",
    "acquire_checkout",
    "acquire_host_slot",
    "host_limit",
    "inputs_digest",
    "record_prepared",
    "skip_reason",
]
