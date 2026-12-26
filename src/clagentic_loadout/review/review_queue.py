"""review.review_queue — a first-come host queue for review runs and other heavy work.

``loadout-review run`` takes a place before it reads the pull request and keeps it until
its outcome is known; ``loadout-review queue hold`` takes one for another program, which
does its own work while the place is held: nothing here starts a command. The queue
is off unless a limit is set. It is the slot, ticket and holder code of
``repo_test.locks`` in a directory and with a limit of its own.

A run waits and is never refused: a queue that cannot be created or written is said on
standard error and the work runs without a place.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import secrets
import select
import signal
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from clagentic_loadout import artifact_store
from clagentic_loadout.process_tree import raise_on_termination
from clagentic_loadout.repo_test import liveness, locks
from clagentic_loadout.review.atomic_io import ensure_private_dir
from clagentic_loadout.transport.provider_config import load_user_config_section

MAX_CONCURRENT_ENV_VAR = "CLAGENTIC_LOADOUT_REVIEW_MAX_CONCURRENT_RUNS"
CALL_SECONDS_ENV_VAR = "CLAGENTIC_LOADOUT_REVIEW_QUEUE_CALL_SECONDS"
QUEUE_DIR_ENV_VAR = "CLAGENTIC_LOADOUT_REVIEW_QUEUE_DIR"
CONFIG_SECTION = "review"
CONFIG_KEY_MAX_CONCURRENT = "max_concurrent_runs"
CONFIG_KEY_CALL_SECONDS = "queue_call_seconds"
CONFIG_KEY_QUEUE_DIR = "queue_dir"
#: How long the place of a call that ended queued stays taken for the next call.
KEEP_SECONDS = 120

_STORE = artifact_store.StoreKind(
    "review queue", QUEUE_DIR_ENV_VAR, CONFIG_SECTION, CONFIG_KEY_QUEUE_DIR, "review-queue"
)
_SHOWN_KEYS = ("run_id", "repo", "pull_request", "label", "started_at")

SettingError = (locks.SlotLimitError, locks.LockWaitBudgetError)
Say = Callable[[str, str], None]


class StillQueued(Exception):
    """The per-call wait limit passed before this call's turn."""

    def __init__(self, position: int, holders: list[dict[str, str]], waited: float, kept: bool) -> None:
        self.position = position
        self.holders = holders
        self.waited = waited
        self.kept = kept
        super().__init__(
            f"queued at position {position} behind {describe(holders)}; "
            + (
                f"the identical command keeps the place when run again within {KEEP_SECONDS} seconds"
                if kept
                else "the place could not be kept, so the next call joins the queue again"
            )
        )


def describe(holders: Sequence[Mapping[str, str]]) -> str:
    return ",".join(holder["run_id"] for holder in holders) or "unknown"


def limit(env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None) -> tuple[int, str]:
    """(slots, source); 0 slots means there is no queue. The user-level config only:
    a reviewed repository must not be able to set it."""
    environ = os.environ if env is None else env
    raw = environ.get(MAX_CONCURRENT_ENV_VAR, "").strip()
    if raw:
        return locks.parse_limit(raw, f"the {MAX_CONCURRENT_ENV_VAR} environment variable"), "environment"
    section = load_user_config_section(CONFIG_SECTION, config_root=config_root)
    if CONFIG_KEY_MAX_CONCURRENT in section:
        where = f"the {CONFIG_SECTION}.{CONFIG_KEY_MAX_CONCURRENT} key of the user config"
        return locks.parse_limit(section[CONFIG_KEY_MAX_CONCURRENT], where), "config"
    return 0, "default"


def call_seconds(env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None) -> float | None:
    """How long one call may stay queued; None waits until its turn."""
    environ = os.environ if env is None else env
    raw = environ.get(CALL_SECONDS_ENV_VAR, "").strip()
    if raw:
        return locks.parse_budget(raw, f"the {CALL_SECONDS_ENV_VAR} environment variable")
    section = load_user_config_section(CONFIG_SECTION, config_root=config_root)
    if CONFIG_KEY_CALL_SECONDS in section:
        where = f"the {CONFIG_SECTION}.{CONFIG_KEY_CALL_SECONDS} key of the user config"
        return locks.parse_budget(section[CONFIG_KEY_CALL_SECONDS], where)
    return None


def queue_directory(env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None) -> Path:
    return artifact_store.resolve_root(_STORE, env, config_root=config_root)


def _queue(directory: Path) -> locks.HostQueue:
    return locks.HostQueue(directory, "slot", "queue", _SHOWN_KEYS, stamp_start=True)


def place_key(*parts: str | None) -> str:
    """The key a kept place is found again by."""
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def take_place(
    held: locks.Held,
    *,
    key: str,
    shown: Mapping[str, str],
    say: Say,
    config_root: str | Path | None = None,
) -> str | None:
    """Wait for a slot and leave its lock in *held*, which the caller releases when its
    work is done, and return None. Returns at once, holding nothing, when the queue is
    off or cannot be used, with the reason. *say* gets a status and a text while
    waiting. Raises StillQueued when the
    per-call limit passes, and SlotLimitError or LockWaitBudgetError for a malformed
    setting."""
    slots, _ = limit(config_root=config_root)
    if not slots:
        return "the review queue is off"
    budget = call_seconds(config_root=config_root)
    directory = queue_directory(config_root=config_root)
    queue = _queue(directory)
    ticket: Path | None = None
    position = 1

    def on_wait(_scope: str, holders: list[dict[str, str]], ahead: list[str] | None) -> None:
        nonlocal position
        position = len(ahead or ()) + 1
        say("queued", f"position={position} holders={describe(holders)}")

    try:
        ensure_private_dir(directory)
        fields = {
            **shown,
            "key": key,
            "run_id": f"review-{os.getpid()}-{secrets.token_hex(4)}",
            "joined_at": time.time(),
        }
        ticket, record = locks.take_ticket(queue, fields, reuse_key=key)
        holder = {**shown, "run_id": record["run_id"], **liveness.capture_identity(os.getpid())}
        try:
            locks.acquire_slot(
                held,
                queue,
                slots,
                None if budget is None else time.monotonic() + budget,
                ticket=ticket,
                holder=holder,
                on_wait=on_wait,
            )
        except locks.LockWaitTimeout as exc:
            kept = locks.keep_ticket(ticket, record, KEEP_SECONDS)
            if kept:
                ticket = None
            raise StillQueued(position, exc.holders, time.time() - record["joined_at"], kept) from None
    except (OSError, locks.LockError) as exc:
        reason = f"cannot use the review queue directory {str(directory)!r}: {exc}"
        say("unavailable", f"{reason}; running without a place")
        return reason
    finally:
        locks.drop_ticket(ticket)
    return None


def read_queue(*, config_root: str | Path | None = None) -> dict[str, Any]:
    """Who holds the slots and who waits. Changes nothing on disk."""
    slots, source = limit(config_root=config_root)
    directory = queue_directory(config_root=config_root)
    queue = _queue(directory)
    holders = locks.queue_holder_records(queue)
    holding = {holder["run_id"] for holder in holders}
    waiters: list[dict[str, Any]] = []
    for _, record in locks.live_tickets(queue.tickets):
        run_id = locks.ticket_run_id(record)
        if run_id in holding:
            continue
        joined = record.get("joined_at")
        waiters.append(
            {
                "position": len(waiters) + 1,
                "run_id": run_id,
                **{key: record[key] for key in ("repo", "pull_request", "label") if key in record},
                "seconds_waited": round(max(0.0, time.time() - joined), 1) if isinstance(joined, float) else None,
                "kept": "keep_until" in record,
            }
        )
    return {
        "limit": slots,
        "limit_source": source,
        "directory": str(directory),
        "holders": holders,
        "waiters": waiters,
    }


def add_queue_parser(subparsers: argparse._SubParsersAction) -> None:
    queue = subparsers.add_parser(
        "queue",
        help="Show the host queue of review runs, or hold a place in it.",
        description="Without a subcommand: print one JSON object with the queue's limit and its "
        "source, each holder and each waiter in order. Reads only.",
    )
    nested = queue.add_subparsers(dest="queue_command")
    hold = nested.add_parser(
        "hold",
        help="Hold a place in the queue until standard input closes.",
        description="Wait for a place, print one JSON line saying the caller may go on, and hold "
        "the place until standard input closes. Start it with a pipe as standard input, wait for "
        "the line, do the work, close the pipe; the work's own children must not inherit the pipe, "
        "or the place is held until they end too. With the queue off or unusable the line comes at "
        'once, with "held": false and the reason. No command is started. SIGTERM, SIGHUP and SIGINT '
        "give the place back.",
        epilog="Exit codes: 0 the line was printed and the call ended; 3 a queue setting is "
        "malformed; 10 still queued when the per-call wait limit passed (no line saying to go on; "
        "the same call keeps the place); 128+N when signal N ended a call that was still waiting.",
    )
    hold.add_argument("--label", default=None, help="Name shown in the queue (default: hold).")
    hold.add_argument(
        "--key",
        default=None,
        help="Finds a kept place again (default: made from the current directory and the label).",
    )


@contextlib.contextmanager
def _interrupt_exits() -> Iterator[None]:
    """SIGINT ends a call like the other ending signals, with no traceback."""
    def handler(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)


def _wait_until_input_closes() -> None:
    """Return when standard input is at its end or unreadable; what arrives is dropped."""
    if sys.stdin is None:
        return
    with contextlib.suppress(OSError, ValueError):
        descriptor = sys.stdin.fileno()
        while True:
            # Also right for a descriptor that was handed over non-blocking.
            select.select([descriptor], [], [])
            if not os.read(descriptor, 65536):
                return


def hold_place(
    *, label: str | None, key: str | None, say: Say, config_root: str | Path | None = None
) -> None:
    """Take a place, say on standard output that the caller may go on, and keep the place
    until standard input closes. A termination signal after that returns; one during
    the wait raises SystemExit(128 + signal). Raises StillQueued or a setting error,
    having printed nothing."""
    held = locks.Held()
    cwd = ""
    # A removed working directory is no reason to refuse a place.
    with contextlib.suppress(OSError):
        cwd = os.getcwd()
    found_by = place_key("hold", key) if key else place_key("hold", cwd, label)
    may_go_on = False
    try:
        with raise_on_termination(), _interrupt_exits():
            reason = take_place(
                held,
                key=found_by,
                shown={"label": label or "hold"},
                say=say,
                config_root=config_root,
            )
            may_go_on = True
            line: dict[str, Any] = {"result": "go", "held": reason is None}
            if reason is not None:
                line["reason"] = reason
            # A caller that is gone reads nothing; its closed input ends the call.
            with contextlib.suppress(OSError):
                print(json.dumps(line), flush=True)
            _wait_until_input_closes()
    except SystemExit:
        if not may_go_on:
            raise
    finally:
        held.release()


def print_queue(*, config_root: str | Path | None = None) -> None:
    json.dump(read_queue(config_root=config_root), sys.stdout)
    sys.stdout.write("\n")


__all__ = [
    "CALL_SECONDS_ENV_VAR",
    "KEEP_SECONDS",
    "MAX_CONCURRENT_ENV_VAR",
    "QUEUE_DIR_ENV_VAR",
    "SettingError",
    "StillQueued",
    "add_queue_parser",
    "call_seconds",
    "describe",
    "hold_place",
    "limit",
    "place_key",
    "print_queue",
    "queue_directory",
    "read_queue",
    "take_place",
]
