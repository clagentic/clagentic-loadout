"""repo_test.locks — advisory locks that keep concurrent test runs from breaking each
other, and the per-checkout record that lets a repository skip its prepare step.

Two bounds, both advisory ``flock`` files in ``<reports root>-locks``, a sibling of
the reports root so the run store holds runs only:

* one lock per checkout, keyed by the resolved repository root, held from the start
  of the prepare step until the test command ends. A second run in the same checkout
  waits for it.
* ``N`` slots per host, taken by full runs only, so overlapping full suites in
  different checkouts do not starve each other. ``N`` is
  ``CLAGENTIC_LOADOUT_TEST_MAX_CONCURRENT_FULL``, else the user config key
  ``test.max_concurrent_full``, else ``DEFAULT_MAX_CONCURRENT_FULL``; ``0`` means no
  bound.

Waiting never refuses: a run that cannot get a lock keeps trying, queued, and the wait
is not charged to the run's own timeout, which bounds only its prepare step and its
command. The wait has a budget of its own, ``CLAGENTIC_LOADOUT_TEST_LOCK_WAIT_SECONDS``,
else the user config key ``test.lock_wait_seconds``, else no bound: every holder is
bounded by its own run timeout and an ``flock`` belongs to the open file, so the kernel
releases it when the process ends, by any route, including a kill. A run whose wait
passes a configured budget never started, and the caller records that as such, not as
``timed_out``.

Beside each lock file is a ``.holder`` record naming the run that holds it (run id,
pid, start identity, repo, checkout root and start time). It is written after the lock
is taken, removed on release, and read only by a run that just failed to take the
lock; a record whose process is not alive names nobody.

``prepared`` inside that directory holds, per checkout, the digest of the declared
``test.prepare_when`` inputs as they were when a prepare last succeeded.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clagentic_loadout.repo_test import liveness
from clagentic_loadout.review.atomic_io import ensure_private_dir, write_json_atomic
from clagentic_loadout.transport.provider_config import load_user_config_section

MAX_CONCURRENT_FULL_ENV_VAR = "CLAGENTIC_LOADOUT_TEST_MAX_CONCURRENT_FULL"
CONFIG_KEY_MAX_CONCURRENT_FULL = "max_concurrent_full"
# Full suites are the heavy runs and the overlap that broke timing-sensitive tests was
# three or more at once; two keeps one suite running while another starts, and a host
# that wants more (or none) says so.
DEFAULT_MAX_CONCURRENT_FULL = 2
_MAX_SLOTS = 1024

LOCK_WAIT_ENV_VAR = "CLAGENTIC_LOADOUT_TEST_LOCK_WAIT_SECONDS"
CONFIG_KEY_LOCK_WAIT = "lock_wait_seconds"
# The holder fields a waiter may show: text only, so a hand-edited record cannot put
# anything else in a report.
HOLDER_SHOWN_KEYS = ("run_id", "repo", "root", "started_at")

# Appended to the reports root's own name, so the locks resolve wherever the reports
# root does (environment, user config, default) yet the store holds runs only.
LOCKS_DIR_SUFFIX = "-locks"
# A subdirectory of the locks sibling: the prepare records are not runs either.
PREPARED_DIR = "prepared"
# Written beside each lock file once it is taken: the run that holds it, so a run
# that waits can say which run it waits on.
HOLDER_SUFFIX = ".holder"
_POLL_SECONDS = 0.05
# What a non-blocking flock reports when another holder has the lock; EACCES is how
# some platforms say it.
_CONTENTION_ERRNOS = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)


class LockError(Exception):
    """A lock file could not be opened, created or locked for a reason other than
    another holder."""


class LockWaitTimeout(Exception):
    """The wait for a lock passed the configured lock wait budget. ``scope`` is
    ``checkout`` or ``host``; ``holders`` are the holders last seen."""

    def __init__(self, scope: str, waited: float, holders: list[dict[str, str]] | None = None) -> None:
        super().__init__(f"{scope} lock not obtained after {waited:.1f} seconds")
        self.scope = scope
        self.waited = waited
        self.holders = holders or []


class SlotLimitError(ValueError):
    """The configured host bound is not a whole number of zero or more. The message
    names the value and where it came from."""


class LockWaitBudgetError(ValueError):
    """The configured lock wait budget is not a number of seconds of zero or more. The
    message names the value and where it came from."""


@dataclass
class Held:
    """The locks one run holds. ``release`` is idempotent."""

    fds: list[int] = field(default_factory=list)
    # The holder files this run wrote, with its run id, removed again on release.
    holders: list[tuple[Path, str]] = field(default_factory=list)

    def add(self, fd: int, holder_file: Path | None = None, run_id: str | None = None) -> None:
        self.fds.append(fd)
        if holder_file is not None and run_id is not None:
            self.holders.append((holder_file, run_id))

    def release(self) -> None:
        # Holder files go first, while the lock is still held, so a record never
        # outlives the lock it describes by more than a crash leaves behind.
        while self.holders:
            path, run_id = self.holders.pop()
            _forget_holder(path, run_id)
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


def lock_wait_budget(
    env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None
) -> tuple[float | None, str]:
    """(seconds, source) a run may wait for its locks; None seconds means no bound.
    Raises LockWaitBudgetError naming the value and its source when malformed."""
    environ = os.environ if env is None else env
    raw = environ.get(LOCK_WAIT_ENV_VAR, "").strip()
    if raw:
        return _parse_budget(raw, f"the {LOCK_WAIT_ENV_VAR} environment variable"), "environment"
    section = load_user_config_section("test", config_root=config_root)
    if CONFIG_KEY_LOCK_WAIT in section:
        where = f"the test.{CONFIG_KEY_LOCK_WAIT} key of the user config"
        return _parse_budget(section[CONFIG_KEY_LOCK_WAIT], where), "config"
    return None, "default"


def _parse_budget(value: Any, where: str) -> float | None:
    text = value.strip() if isinstance(value, str) else value
    number: float | None = None
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        number = float(text)
    elif isinstance(text, str) and text.isascii():
        try:
            number = float(text)
        except ValueError:
            number = None
    # nan and inf parse as floats but are not budgets.
    if number is None or number != number or number in (float("inf"), float("-inf")) or number < 0:
        raise LockWaitBudgetError(
            f"{value!r} from {where} is not a number of seconds of zero or more (0 means no bound)"
        )
    return number or None


def checkout_key(root: Path) -> str:
    return hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:32]


def _locks_path(reports: Path) -> Path:
    return reports.parent / f"{reports.name}{LOCKS_DIR_SUFFIX}"


def _lock_dir(reports: Path) -> Path:
    path = _locks_path(reports)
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
    except OSError as exc:
        os.close(fd)
        if exc.errno in _CONTENTION_ERRNOS:
            return None
        # Waiting cannot cure a lock that this filesystem or descriptor does not support.
        name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
        raise LockError(f"cannot lock {str(path)!r}: {exc.strerror or exc} ({name})") from exc
    return fd


def _holder_path(lock: Path) -> Path:
    return lock.with_suffix(HOLDER_SUFFIX)


def _write_holder(lock: Path, holder: Mapping[str, Any]) -> bool:
    """Record who holds *lock*, after the lock is taken. Best effort: a waiter then
    names no holder, which it reports as unknown."""
    try:
        write_json_atomic(_holder_path(lock), dict(holder))
    except OSError:
        return False
    return True


def _forget_holder(path: Path, run_id: str) -> None:
    """Remove the holder file at *path* if it still names *run_id*."""
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(recorded, dict) and recorded.get("run_id") == run_id:
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def live_holder_records(locks_held: list[Path]) -> list[dict[str, str]]:
    """The holders of any of *locks_held*, read from their holder files: each is the
    run id with the repo, checkout root and start time the record carries (a record
    of an older version has the run id alone). A record whose process is not alive is
    stale and names nobody; the caller read it right after a failed lock attempt, so a
    live record is the holder's."""
    holders: list[dict[str, str]] = []
    for lock in locks_held:
        try:
            recorded = json.loads(_holder_path(lock).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        run_id = recorded.get("run_id") if isinstance(recorded, dict) else None
        if not (isinstance(run_id, str) and liveness.is_alive(recorded)):
            continue
        if any(item["run_id"] == run_id for item in holders):
            continue
        holders.append({key: recorded[key] for key in HOLDER_SHOWN_KEYS if isinstance(recorded.get(key), str)})
    return holders


def live_holders(locks_held: list[Path]) -> list[str]:
    """The run ids that hold any of *locks_held*; see ``live_holder_records``."""
    return [item["run_id"] for item in live_holder_records(locks_held)]


def _acquire(
    paths: list[Path],
    scope: str,
    deadline: float | None,
    holder: Mapping[str, Any] | None = None,
    on_wait: Callable[[str, list[dict[str, str]]], None] | None = None,
) -> tuple[int, Path, float]:
    """Take the first free lock of *paths*, polling until it is free or *deadline*
    (monotonic) passes, and record *holder* beside it. *on_wait* is called with the
    scope and the holders of the locks each time that set changes while waiting
    (empty when no live holder is recorded). Returns (descriptor, lock path, seconds
    waited)."""
    started = time.monotonic()
    announced: list[dict[str, str]] | None = None
    seen: list[dict[str, str]] = []
    while True:
        for path in paths:
            fd = _try_lock(path)
            if fd is not None:
                if holder is not None:
                    _write_holder(path, holder)
                return fd, path, time.monotonic() - started
        seen = live_holder_records(paths)
        if on_wait is not None and seen != announced:
            announced = seen
            on_wait(scope, seen)
        if deadline is not None and time.monotonic() >= deadline:
            raise LockWaitTimeout(scope, time.monotonic() - started, seen)
        time.sleep(_POLL_SECONDS)


def _take(held: Held, fd: int, path: Path, holder: Mapping[str, Any] | None) -> None:
    run_id = holder.get("run_id") if holder is not None else None
    held.add(fd, _holder_path(path), run_id if isinstance(run_id, str) else None)


def acquire_checkout(
    held: Held,
    reports: Path,
    root: Path,
    deadline: float | None,
    *,
    holder: Mapping[str, Any] | None = None,
    on_wait: Callable[[str, list[dict[str, str]]], None] | None = None,
) -> float:
    """Take the lock of the checkout at *root*; returns the seconds waited."""
    path = _lock_dir(reports) / f"checkout-{checkout_key(root)}.lock"
    fd, locked, waited = _acquire([path], "checkout", deadline, holder, on_wait)
    _take(held, fd, locked, holder)
    return waited


def acquire_host_slot(
    held: Held,
    reports: Path,
    slots: int,
    deadline: float | None,
    *,
    holder: Mapping[str, Any] | None = None,
    on_wait: Callable[[str, list[dict[str, str]]], None] | None = None,
) -> float:
    """Take one of *slots* host slots; returns the seconds waited."""
    directory = _lock_dir(reports)
    paths = [directory / f"host-full-{index}.lock" for index in range(slots)]
    fd, locked, waited = _acquire(paths, "host", deadline, holder, on_wait)
    _take(held, fd, locked, holder)
    return waited


def prepared_path(reports: Path, root: Path) -> Path:
    return _locks_path(reports) / PREPARED_DIR / f"{checkout_key(root)}.json"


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
    path = prepared_path(reports, root)
    # A record that cannot be rewritten or removed cannot be forgotten after a failed
    # prepare, so it is never trusted.
    if not os.access(path.parent, os.W_OK | os.X_OK):
        return None
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, dict) or recorded.get("digest") != current:
        return None
    return "the declared test.prepare_when inputs are unchanged since the last successful prepare in this checkout"


def record_prepared(reports: Path, root: Path, digest: str | None) -> str | None:
    """Remember *digest* for the checkout after a successful prepare; a None digest
    (an input is missing) forgets it. A store that cannot be written only costs the
    next run its skip. Returns a problem text when a stale record could not be
    forgotten, else None."""
    path = prepared_path(reports, root)
    if digest is None:
        return forget_prepared(reports, root)
    try:
        ensure_private_dir(path.parent)
        write_json_atomic(
            path,
            {"digest": digest, "recorded_at": datetime.now(timezone.utc).isoformat(), "root": str(root)},
        )
    except OSError:
        return None
    return None


def forget_prepared(reports: Path, root: Path) -> str | None:
    """Make sure no digest is recorded for the checkout: remove the record, else
    overwrite it with one that matches nothing. Returns a problem text when the stale
    record survives both."""
    path = prepared_path(reports, root)
    try:
        path.unlink(missing_ok=True)
        return None
    except OSError as unlink_exc:
        try:
            write_json_atomic(path, {"digest": None, "root": str(root)})
            return None
        except OSError:
            return f"cannot forget the recorded prepare digest {str(path)!r}: {unlink_exc}"


__all__ = [
    "CONFIG_KEY_LOCK_WAIT",
    "CONFIG_KEY_MAX_CONCURRENT_FULL",
    "DEFAULT_MAX_CONCURRENT_FULL",
    "Held",
    "LOCK_WAIT_ENV_VAR",
    "LockError",
    "LockWaitBudgetError",
    "LockWaitTimeout",
    "MAX_CONCURRENT_FULL_ENV_VAR",
    "SlotLimitError",
    "acquire_checkout",
    "acquire_host_slot",
    "forget_prepared",
    "host_limit",
    "inputs_digest",
    "live_holder_records",
    "live_holders",
    "lock_wait_budget",
    "record_prepared",
    "skip_reason",
]
