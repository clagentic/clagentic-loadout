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

Host slots are granted first-come: a full run takes a numbered ticket in the host queue
and tries the slots only when no live ticket is older than its own. A ticket whose
process has died is skipped and removed, and a run removes its own when it takes a slot,
runs out its wait budget or exits. A run of a version without tickets takes none and
may still pass the queue.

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

The slot, ticket, holder and polling code serves any queue described by a
``HostQueue``; the two above are the test runs' own. A waiter of another queue may
give up its call and keep its place: its ticket then names no process and stays live
until a stated time (``keep_ticket``), and the next call with the same key takes it over.

``prepared`` inside that directory holds, per checkout, the digest of the declared
``test.prepare_when`` inputs as they were when a prepare last succeeded.
"""

from __future__ import annotations

import contextlib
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
# The host queue: one ticket per waiting full run, numbered in arrival order, in a
# subdirectory of the locks sibling.
QUEUE_DIR = "host-queue"
TICKET_PREFIX = "ticket-"
TICKET_SUFFIX = ".json"
# The pause between two passes of a waiter starts short, for a lock that comes free soon
# after the run arrives, and doubles up to the cap. Every pass reads every waiter's
# ticket, so at a short fixed pause a queue spends CPU on nothing but waiting; a wait
# that has lasted seconds usually lasts minutes, and one second is little beside that.
_POLL_SECONDS = 0.05
_POLL_CAP_SECONDS = 1.0
# What a non-blocking flock reports when another holder has the lock; EACCES is how
# some platforms say it.
_CONTENTION_ERRNOS = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)
# The ticket fields that name the process waiting on it, and the ones that stay with a
# place from one call to the next.
_IDENTITY_KEYS = ("pid", "start_ticks", "boot_id")
_PLACE_KEYS = ("run_id", "joined_at")
_KEY_KEEP_UNTIL = "keep_until"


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


@dataclass(frozen=True)
class HostQueue:
    """One first-come queue for a bounded number of host slots: the *directory* of its
    lock files, the prefix of their names, the name of the ticket subdirectory, the
    holder fields a reader may show, and whether a holder record is stamped with the
    time its slot was taken."""

    directory: Path
    slot_prefix: str
    queue_dir: str = QUEUE_DIR
    shown_keys: tuple[str, ...] = HOLDER_SHOWN_KEYS
    stamp_start: bool = False

    @property
    def tickets(self) -> Path:
        return self.directory / self.queue_dir

    @property
    def mutex(self) -> Path:
        # Serialises only the numbering of tickets.
        return self.directory / f"{self.queue_dir}.mutex"

    def slot_paths(self, slots: int) -> list[Path]:
        return [self.directory / f"{self.slot_prefix}-{index}.lock" for index in range(slots)]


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
        return parse_limit(raw, f"the {MAX_CONCURRENT_FULL_ENV_VAR} environment variable"), "environment"
    section = load_user_config_section("test", config_root=config_root)
    if CONFIG_KEY_MAX_CONCURRENT_FULL in section:
        value = section[CONFIG_KEY_MAX_CONCURRENT_FULL]
        where = f"the test.{CONFIG_KEY_MAX_CONCURRENT_FULL} key of the user config"
        return parse_limit(value, where), "config"
    return DEFAULT_MAX_CONCURRENT_FULL, "default"


def parse_limit(value: Any, where: str) -> int:
    """A number of slots from a setting's *value*; *where* names the setting in the
    SlotLimitError raised when it is malformed."""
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
        return parse_budget(raw, f"the {LOCK_WAIT_ENV_VAR} environment variable"), "environment"
    section = load_user_config_section("test", config_root=config_root)
    if CONFIG_KEY_LOCK_WAIT in section:
        where = f"the test.{CONFIG_KEY_LOCK_WAIT} key of the user config"
        return parse_budget(section[CONFIG_KEY_LOCK_WAIT], where), "config"
    return None, "default"


def parse_budget(value: Any, where: str) -> float | None:
    """A number of seconds from a setting's *value*, None for 0 (no bound); *where*
    names the setting in the LockWaitBudgetError raised when it is malformed."""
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


def live_holder_records(
    locks_held: list[Path], shown_keys: tuple[str, ...] = HOLDER_SHOWN_KEYS
) -> list[dict[str, str]]:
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
        holders.append({key: recorded[key] for key in shown_keys if isinstance(recorded.get(key), str)})
    return holders


def live_holders(locks_held: list[Path]) -> list[str]:
    """The run ids that hold any of *locks_held*; see ``live_holder_records``."""
    return [item["run_id"] for item in live_holder_records(locks_held)]


def _ticket_seq(path: Path) -> int:
    digits = path.name[len(TICKET_PREFIX) : -len(TICKET_SUFFIX)]
    return int(digits) if digits.isascii() and digits.isdigit() else -1


def read_tickets(queue: Path) -> list[tuple[Path, dict[str, Any] | None]]:
    """Every numbered ticket of the ticket directory *queue*, oldest first, with its
    record (None when it cannot be read as one). Reads only."""
    try:
        names = [
            path
            for path in queue.iterdir()
            if path.name.startswith(TICKET_PREFIX) and path.name.endswith(TICKET_SUFFIX) and _ticket_seq(path) >= 0
        ]
    except OSError:
        return []
    tickets: list[tuple[Path, dict[str, Any] | None]] = []
    for path in sorted(names, key=_ticket_seq):
        try:
            recorded = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            recorded = None
        tickets.append((path, recorded if isinstance(recorded, dict) else None))
    return tickets


def _is_live_ticket(record: Mapping[str, Any] | None) -> bool:
    """Whether a ticket still holds a place: its process is alive, or the time it is
    kept until has not passed."""
    if record is None:
        return False
    until = record.get(_KEY_KEEP_UNTIL)
    if isinstance(until, (int, float)) and until > time.time():
        return True
    return liveness.is_alive(record)


def live_tickets(queue: Path) -> list[tuple[Path, dict[str, Any]]]:
    """The tickets that hold a place, oldest first. Reads only."""
    return [(path, record) for path, record in read_tickets(queue) if record is not None and _is_live_ticket(record)]


def _live_tickets(queue: Path) -> list[tuple[Path, dict[str, Any]]]:
    """``live_tickets``, removing the rest, so a killed waiter never holds up the ones
    behind it."""
    live: list[tuple[Path, dict[str, Any]]] = []
    for path, record in read_tickets(queue):
        if record is not None and _is_live_ticket(record):
            live.append((path, record))
        else:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
    return live


def ticket_run_id(record: Mapping[str, Any]) -> str:
    run_id = record.get("run_id")
    return run_id if isinstance(run_id, str) else f"pid-{record.get('pid')}"


def take_ticket(
    queue: HostQueue, fields: Mapping[str, Any], *, reuse_key: str | None = None
) -> tuple[Path, dict[str, Any]]:
    """Join *queue*: write a ticket holding *fields*, numbered after every ticket
    already there, under a short blocking lock so two arrivals never share a number.
    With *reuse_key*, a kept ticket whose ``key`` is that is taken over instead, with
    its number, run id and first waiting time. Returns the ticket and its record.
    Raises OSError when the queue cannot be written."""
    ensure_private_dir(queue.tickets)
    identity = liveness.capture_identity(os.getpid())
    record: dict[str, Any] = {**fields, **identity}
    mutex = os.open(queue.mutex, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(mutex, fcntl.LOCK_EX)
        live = _live_tickets(queue.tickets)
        newest = max((_ticket_seq(path) for path, _ in live), default=0)
        ticket = queue.tickets / f"{TICKET_PREFIX}{newest + 1:020d}{TICKET_SUFFIX}"
        for path, kept in live:
            if reuse_key is not None and _KEY_KEEP_UNTIL in kept and kept.get("key") == reuse_key:
                ticket = path
                record.update({key: kept[key] for key in _PLACE_KEYS if key in kept})
                break
        write_json_atomic(ticket, record)
        return ticket, record
    finally:
        os.close(mutex)


def keep_ticket(ticket: Path, record: Mapping[str, Any], seconds: float) -> bool:
    """Keep the place of *ticket* for *seconds* after this process ends: the record
    then names no process. False when it cannot be written."""
    kept = {key: value for key, value in record.items() if key not in _IDENTITY_KEYS}
    kept[_KEY_KEEP_UNTIL] = time.time() + seconds
    try:
        write_json_atomic(ticket, kept)
    except OSError:
        return False
    return True


def drop_ticket(ticket: Path | None) -> None:
    if ticket is not None:
        with contextlib.suppress(OSError):
            ticket.unlink(missing_ok=True)


def _runs_ahead(ticket: Path) -> list[str] | None:
    """The run ids of the live waiters queued before *ticket*, oldest first; None when
    the ticket is no longer there (the waiter then goes without a place)."""
    live = _live_tickets(ticket.parent)
    for index, (path, _) in enumerate(live):
        if path == ticket:
            return [ticket_run_id(record) for _, record in live[:index]]
    return None


def _acquire(
    paths: list[Path],
    scope: str,
    deadline: float | None,
    holder: Mapping[str, Any] | None = None,
    on_wait: Callable[[str, list[dict[str, str]], list[str] | None], None] | None = None,
    ticket: Path | None = None,
    shown_keys: tuple[str, ...] = HOLDER_SHOWN_KEYS,
    stamp_start: bool = False,
) -> tuple[int, Path, float]:
    """Take the first free lock of *paths*, looking again after a pause that grows while
    the wait lasts, until it is free or *deadline* (monotonic) passes, and record
    *holder* beside it. With a *ticket* a waiter tries the locks only when no live waiter
    is queued ahead of it, so locks go in arrival order. *on_wait* is called with the
    scope, the holders of the locks and the run ids queued ahead (None without a ticket)
    each time that set changes while waiting (holders empty when no live holder is
    recorded). Returns (descriptor, lock path, seconds waited)."""
    started = time.monotonic()
    announced: tuple[list[dict[str, str]], list[str] | None] | None = None
    seen: list[dict[str, str]] = []
    pause = _POLL_SECONDS
    while True:
        ahead = _runs_ahead(ticket) if ticket is not None else None
        if not ahead:
            for path in paths:
                fd = _try_lock(path)
                if fd is not None:
                    if holder is not None:
                        stamp = {"started_at": datetime.now(timezone.utc).isoformat()} if stamp_start else {}
                        _write_holder(path, {**holder, **stamp})
                    return fd, path, time.monotonic() - started
        seen = live_holder_records(paths, shown_keys)
        if on_wait is not None and (seen, ahead) != announced:
            announced = (seen, ahead)
            on_wait(scope, seen, ahead)
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            raise LockWaitTimeout(scope, now - started, seen)
        # Never past the deadline: a wait ends at its budget, not at the next pass.
        time.sleep(pause if deadline is None else min(pause, deadline - now))
        pause = min(pause * 2, _POLL_CAP_SECONDS)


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
    on_wait: Callable[[str, list[dict[str, str]], list[str] | None], None] | None = None,
) -> float:
    """Take the lock of the checkout at *root*; returns the seconds waited."""
    path = _lock_dir(reports) / f"checkout-{checkout_key(root)}.lock"
    fd, locked, waited = _acquire([path], "checkout", deadline, holder, on_wait)
    _take(held, fd, locked, holder)
    return waited


def acquire_slot(
    held: Held,
    queue: HostQueue,
    slots: int,
    deadline: float | None,
    *,
    ticket: Path | None,
    holder: Mapping[str, Any] | None = None,
    on_wait: Callable[[str, list[dict[str, str]], list[str] | None], None] | None = None,
) -> float:
    """Take one of *slots* slots of *queue* behind the waiters queued before *ticket*
    (None: without a place); returns the seconds waited. The ticket stays the
    caller's to drop or keep."""
    fd, locked, waited = _acquire(
        queue.slot_paths(slots), "host", deadline, holder, on_wait, ticket, queue.shown_keys, queue.stamp_start
    )
    _take(held, fd, locked, holder)
    return waited


def queue_holder_records(queue: HostQueue) -> list[dict[str, str]]:
    """The live holders of any slot of *queue*, whatever limit they took it under.
    Reads only."""
    return live_holder_records(sorted(queue.directory.glob(f"{queue.slot_prefix}-*.lock")), queue.shown_keys)


def acquire_host_slot(
    held: Held,
    reports: Path,
    slots: int,
    deadline: float | None,
    *,
    holder: Mapping[str, Any] | None = None,
    on_wait: Callable[[str, list[dict[str, str]], list[str] | None], None] | None = None,
) -> float:
    """Take one of *slots* host slots, in arrival order across every checkout and
    repository on the host; returns the seconds waited. The run queues behind the
    waiters already there, and its ticket is gone again however the wait ends."""
    queue = HostQueue(_lock_dir(reports), "host-full")
    run_id = holder.get("run_id") if holder is not None else None
    ticket = None
    # A queue that cannot be written: the run waits without a place, as a version
    # without tickets does, rather than being refused.
    with contextlib.suppress(OSError):
        ticket, _ = take_ticket(queue, {"run_id": run_id} if isinstance(run_id, str) else {})
    try:
        return acquire_slot(held, queue, slots, deadline, ticket=ticket, holder=holder, on_wait=on_wait)
    finally:
        drop_ticket(ticket)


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
    "HostQueue",
    "LOCK_WAIT_ENV_VAR",
    "LockError",
    "LockWaitBudgetError",
    "LockWaitTimeout",
    "MAX_CONCURRENT_FULL_ENV_VAR",
    "SlotLimitError",
    "acquire_checkout",
    "acquire_host_slot",
    "acquire_slot",
    "drop_ticket",
    "forget_prepared",
    "host_limit",
    "inputs_digest",
    "keep_ticket",
    "live_holder_records",
    "live_holders",
    "live_tickets",
    "lock_wait_budget",
    "parse_budget",
    "parse_limit",
    "queue_holder_records",
    "read_tickets",
    "record_prepared",
    "skip_reason",
    "take_ticket",
    "ticket_run_id",
]
