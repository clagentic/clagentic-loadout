"""repo_test.stop_cmd — ``clagentic-loadout test stop``.

Ends a detached run that is still running: its supervisor and the test command's own
process group, which is a session of its own and so is not reached by ending the
supervisor's. The run then reads ``stopped``, with the time and the stopping user.

Only a process that is verified as the run's is signalled. The supervisor is checked
by its recorded identity (pid, start ticks, boot id: ``repo_test.liveness``); the
command only by the identity its supervisor recorded in ``command-process.json``, and it
must also lead its own process group, so a recycled pid is never signalled. No process
is looked up by pid alone. When the supervisor is alive and the record is absent or
names a process that has exited, stop waits within the settle window for a live record;
if none appears the supervisor
is ended and stop reports that the command could not be identified. Each process is
ended with everything it started (``process_tree.end_process_tree``); a process that
daemonised, sharing no session or group with the tree, is not reached.

A run that is queued behind another run's lock has no command: its own wait record
(``wait.json``, ``queued``) shows no spawn was reached, so ending the supervisor ends
all it has and the run reads ``stopped``. An interrupted run (its supervisor gone) whose
recorded command is still alive has that command's group ended, and its record says so;
it keeps the state ``interrupted``.

A run that is not running (complete, unrunnable, timed out or already stopped, or
interrupted with no live command) is reported as it stands and nothing is changed or
signalled. Only the user that owns the run's directory may stop it.
"""

from __future__ import annotations

import json
import os
import pwd
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clagentic_loadout.process_tree import end_process_tree
from clagentic_loadout.repo_test import exits, liveness, store
from clagentic_loadout.repo_test.store import RunRecord, StoreError

# How long to wait for the signalled processes to be gone before saying they are not.
_SETTLE_SECONDS = 5.0
_POLL_SECONDS = 0.05


class StopRefused(Exception):
    """The run cannot be stopped. Carries the verb's exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class StopOutcome:
    run: RunRecord
    # True when this call ended the run; False when it was not running to begin with.
    ended_now: bool


def stopping_user() -> str:
    uid = os.getuid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def _leads_own_group(pid: int) -> bool:
    try:
        return os.getpgid(pid) == pid
    except OSError:
        return False


def _recorded_command(run_dir: Path) -> Mapping[str, Any] | None:
    try:
        data = json.loads((run_dir / store.COMMAND_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _command_groups(run_dir: Path, supervisor: Mapping[str, Any], deadline: float) -> list[Mapping[str, Any]]:
    """The identity the supervisor recorded for its command, when that process is still
    live and leads its own process group. The record names the last command the
    supervisor started, including a prepare step that has since exited, so a record
    that is not live is treated as not yet written for the current command: while the
    supervisor is verified alive, wait for a live record until *deadline*."""
    recorded = _recorded_command(run_dir)
    while not _is_live_group_leader(recorded) and liveness.is_alive(supervisor) and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
        recorded = _recorded_command(run_dir)
    return [recorded] if recorded is not None and _is_live_group_leader(recorded) else []


def _is_live_group_leader(recorded: Mapping[str, Any] | None) -> bool:
    if recorded is None:
        return False
    pid = recorded.get("pid")
    return isinstance(pid, int) and liveness.is_alive(recorded) and _leads_own_group(pid)


def _end_group(identity: Mapping[str, Any]) -> None:
    """End the process *identity* names and everything it started, if it is still
    that process: a pid that no longer matches its recorded identity may belong to
    an unrelated process and is never signalled. A process that is not this user's
    to signal is left alive and the caller's check that the run's processes are gone
    refuses the stop."""
    if not liveness.is_alive(identity):
        return
    end_process_tree(identity["pid"])


def _gone(identities: list[Mapping[str, Any]]) -> bool:
    return not any(liveness.is_alive(identity) for identity in identities)


def _require_owner(run_id: str, run_dir: Path) -> None:
    try:
        owner = run_dir.stat().st_uid
    except OSError as exc:
        raise StopRefused(f"run {run_id}: cannot inspect {str(run_dir)!r}: {exc}", exits.EXIT_BAD_RUN_ID) from exc
    if owner != os.getuid():
        raise StopRefused(
            f"run {run_id} was started by another user (uid {owner}); only that user can stop it",
            exits.EXIT_REPO_MISMATCH,
        )


def _end_survivor(run: RunRecord, run_dir: Path) -> StopOutcome:
    """An interrupted run (its supervisor is gone) whose recorded command is still
    alive: end that command's group and say so in the record. The command is found only
    by the identity its supervisor recorded, never by pid. An interrupted run with no
    live command is reported as it stands and nothing is changed."""
    identity = _recorded_command(run_dir)
    if identity is None or not _is_live_group_leader(identity):
        return StopOutcome(run, False)
    run_id = run.run_id
    _require_owner(run_id, run_dir)
    _end_group(identity)
    deadline = time.monotonic() + _SETTLE_SECONDS
    while not _gone([identity]) and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
    if not _gone([identity]):
        raise StopRefused(
            f"run {run_id}: its surviving command was signalled but is still running after "
            f"{_SETTLE_SECONDS:g} seconds",
            exits.EXIT_REPO_MISMATCH,
        )
    process = run.provenance.get(store.PROCESS_KEY)
    try:
        ended = store.record_survivor_end(
            run_dir, run_id, process if isinstance(process, dict) else {}, identity["pid"], stopping_user()
        )
    except (OSError, StoreError) as exc:
        raise StopRefused(
            f"run {run_id}: its surviving command was ended but the record could not be written: {exc}",
            exits.EXIT_STORE_WRITE,
        ) from exc
    return StopOutcome(ended, True)


def stop_run(root: Path, run_id: str) -> StopOutcome:
    """Stop the run *run_id* under *root* if it is running. Raises StopRefused when the
    run is unknown, is another user's, cannot be ended, or its end cannot be recorded."""
    try:
        run = store.load_run(root, run_id, persist_interrupted=False)
    except StoreError as exc:
        raise StopRefused(str(exc), exits.EXIT_BAD_RUN_ID) from exc
    if run.state not in (store.STATE_RUNNING, store.STATE_INTERRUPTED):
        return StopOutcome(run, False)
    run_dir = root / run_id
    if run.state == store.STATE_INTERRUPTED:
        return _end_survivor(run, run_dir)
    _require_owner(run_id, run_dir)
    process = run.provenance.get(store.PROCESS_KEY)
    supervisor = process if isinstance(process, dict) else {}
    supervisor_pid = supervisor.get("pid")
    if not isinstance(supervisor_pid, int):
        raise StopRefused(f"run {run_id} records no process to stop", exits.EXIT_REPO_MISMATCH)

    # The command is found by its recorded identity, waiting for the record while the
    # supervisor is alive. The supervisor goes first so it cannot record a result of its
    # own for a command that is being ended; the record is read once more after it is
    # gone, in case it was written in between.
    was_alive = liveness.is_alive(supervisor)
    # A run queued behind a lock has no command to wait for: its own wait record shows
    # no spawn was reached, so ending the supervisor ends everything it has.
    queued = was_alive and store.command_never_started(run_dir)
    if queued:
        _end_group(supervisor)
        # A spawn between the check and the kill left a record; end that command too.
        recorded = _recorded_command(run_dir)
        commands = [recorded] if _is_live_group_leader(recorded) and recorded is not None else []
    else:
        deadline = time.monotonic() + _SETTLE_SECONDS
        commands = _command_groups(run_dir, supervisor, deadline)
        _end_group(supervisor)
        if not commands:
            commands = _command_groups(run_dir, supervisor, deadline)
    for command in commands:
        _end_group(command)

    gone = [supervisor, *commands]
    deadline = time.monotonic() + _SETTLE_SECONDS
    while not _gone(gone) and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
    if not _gone(gone):
        raise StopRefused(
            f"run {run_id}: its processes were signalled but are still running after "
            f"{_SETTLE_SECONDS:g} seconds",
            exits.EXIT_REPO_MISMATCH,
        )

    if was_alive and not commands and not (queued and store.command_never_started(run_dir)):
        wait = store.read_wait(run_dir)
        phase = wait["phase"] if wait is not None else "not recorded"
        raise StopRefused(
            f"run {run_id}: its supervisor was ended but it never recorded a live command, "
            "so the command could not be identified; only what the supervisor itself started was ended "
            f"(the run's phase was {phase}, so a command it spawned may still be running unseen)",
            exits.EXIT_REPO_MISMATCH,
        )

    user = stopping_user()
    extra: dict[str, Any] = {}
    # The command is gone, so the run's scratch directory can go too.
    scratch = store.reap_scratch(run_dir)
    if scratch is not None:
        extra["scratch"] = scratch
    try:
        ended = store.record_end(
            run_dir,
            run_id,
            supervisor,
            store.STATE_STOPPED,
            f"stopped by {user} with `test stop`",
            stopped_by=user,
            stopped_at=datetime.now(timezone.utc).isoformat(),
            **extra,
        )
    except (OSError, StoreError) as exc:
        raise StopRefused(
            f"run {run_id} was ended but its record could not be written: {exc}", exits.EXIT_STORE_WRITE
        ) from exc
    return StopOutcome(ended, ended.state == store.STATE_STOPPED)


__all__ = ["StopOutcome", "StopRefused", "stop_run", "stopping_user"]
