"""review.review_queue — a first-come host queue for review runs and other heavy work.

``loadout-review run`` takes a place before it reads the pull request and keeps it until
its outcome is known; ``loadout-review queue run`` takes one for any command. The queue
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
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from clagentic_loadout import artifact_store
from clagentic_loadout.process_tree import end_process_tree, raise_on_termination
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
#: The signals to the `queue run` wrapper that end its command.
_ENDING_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
_COMMAND_POLL_SECONDS = 0.1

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
) -> None:
    """Wait for a slot and leave its lock in *held*, which the caller releases when its
    work is done. Returns at once, holding nothing, when the queue is off or cannot be
    used. *say* gets a status and a text while waiting. Raises StillQueued when the
    per-call limit passes, and SlotLimitError or LockWaitBudgetError for a malformed
    setting."""
    slots, _ = limit(config_root=config_root)
    if not slots:
        return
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
        say("unavailable", f"cannot use the review queue directory {str(directory)!r}: {exc}; running without a place")
    finally:
        locks.drop_ticket(ticket)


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
        help="Show the host queue of review runs, or run a command in it.",
        description="Without a subcommand: print one JSON object with the queue's limit and its "
        "source, each holder and each waiter in order. Reads only.",
    )
    nested = queue.add_subparsers(dest="queue_command")
    run = nested.add_parser(
        "run",
        help="Run a command once it has a place in the queue.",
        description="Wait for a place, run COMMAND with this process's standard input, output and "
        "error, and hold the place until it ends. With the queue off or unusable the command runs "
        "at once. SIGTERM, SIGHUP and SIGINT end the command and everything it started; a SIGKILL "
        "of this wrapper leaves the command running without its place.",
        epilog="Exit codes: 120 still queued when the per-call wait limit passed (the command was "
        "not started and the place is kept); 121 the command itself exited with a code from 120 to "
        "124 (the code is on standard error); 122 the command could not be started; 123 and 124 are "
        "reserved. Every other code is the command's own; 128+N when signal N ended it.",
    )
    run.add_argument("--label", default=None, help="Name shown in the queue (default: the command's file name).")
    run.add_argument(
        "--key",
        default=None,
        help="Finds a kept place again (default: made from the current directory and the command).",
    )
    run.add_argument("command_argv", nargs=argparse.REMAINDER, metavar="-- COMMAND [ARG...]")


@contextlib.contextmanager
def _signals_recorded(received: list[int]) -> Iterator[None]:
    """Record an ending signal instead of acting on it, so that none can interrupt
    the start of the command or the ending of its process tree."""
    def handler(signum: int, _frame: object) -> None:
        received.append(signum)

    previous = {number: signal.signal(number, handler) for number in _ENDING_SIGNALS}
    try:
        yield
    finally:
        for number, old in previous.items():
            signal.signal(number, signal.SIG_DFL if old is None else old)


@contextlib.contextmanager
def _interrupt_exits() -> Iterator[None]:
    """SIGINT ends a waiting wrapper like the other ending signals, with no traceback."""
    def handler(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)


def _run_to_end(argv: Sequence[str], say: Say) -> int:
    """The exit status of *argv*, 128+N when signal N ended it or this wrapper.
    Raises OSError when it cannot be started."""
    received: list[int] = []
    with _signals_recorded(received):
        # A session of its own keeps everything it starts findable, also after an
        # intermediate parent has exited.
        process = subprocess.Popen(list(argv), start_new_session=True)
        while not received:
            try:
                code = process.wait(timeout=_COMMAND_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                continue
            return code if code >= 0 else 128 - code
        if not end_process_tree(process.pid):
            say("warning", "some processes of the command could not be ended")
        process.wait()
        return 128 + received[0]


def run_queued(
    argv: Sequence[str],
    *,
    label: str | None,
    key: str | None,
    say: Say,
    config_root: str | Path | None = None,
) -> int:
    """Take a place, run *argv*, release the place. Returns the command's exit status;
    raises StillQueued or a setting error before it starts, and OSError when it cannot
    be started."""
    held = locks.Held()
    cwd = ""
    # A removed working directory is no reason not to run the command.
    with contextlib.suppress(OSError):
        cwd = os.getcwd()
    found_by = place_key("command", key) if key else place_key("command", cwd, *argv)
    try:
        with raise_on_termination(), _interrupt_exits():
            take_place(
                held,
                key=found_by,
                shown={"label": label or Path(argv[0]).name},
                say=say,
                config_root=config_root,
            )
        return _run_to_end(argv, say)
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
    "limit",
    "place_key",
    "print_queue",
    "queue_directory",
    "read_queue",
    "run_queued",
    "take_place",
]
