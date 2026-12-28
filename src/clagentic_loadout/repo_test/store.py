"""repo_test.store — where test runs are kept, and how they are read back.

One run is one directory, named by its run id, under the reports root::

    <reports root>/<run id>/provenance.json   what was run, against which commit
    <reports root>/<run id>/result.json       state, counts and failing test ids
    <reports root>/<run id>/junit.xml         the runner's own report
    <reports root>/<run id>/output.log        the runner's combined output
    <reports root>/<run id>/go-test.jsonl     the command's standard output, under report_format go-test-json
    <reports root>/<run id>/prepare.log       the prepare step's output, when one is declared

``result.json`` is written last, so a directory without one is a run that has not
finished and is invisible to ``latest`` and ``--sha``. A detached run also records a
``process`` object in ``provenance.json`` (see ``repo_test.detach``); an explicit
run id then opens it as ``running`` while that process is alive, or as ``interrupted``
when it is gone and left no result. The interrupted read is persisted once, as a
``result.json`` written atomically, so every later read agrees; that one write also
removes the scratch directory the run recorded in ``scratch.json`` once its processes
are gone, and records ``scratch`` and ``interrupt_evidence`` (the supervisor's last
``heartbeat.json`` time, the log's last write time and the first-read time, which is
the record's ``finished_at``). A running record also says what the run is doing: ``phase`` (``queued`` while it waits
for a host slot or the checkout lock, ``starting`` before a command exists, ``command``
once one runs), ``waiting_on`` (the lock scope and the runs holding it, when queued) and
``processes`` (supervisor and command, each with pid and liveness); an interrupted
record carries ``processes`` too. They are read from ``wait.json``, ``command-process.json``
and the recorded identities. A run id is ``YYYYMMDDTHHMMSSZ-<pid>``;
a reader never joins an id it was given onto a path before the id has matched that
grammar, and it refuses a run directory that is a symlink or does not resolve
directly under the reports root. Apart from that one interrupted record, the read
functions here open nothing for write and create nothing.

The reports root is, in order: the ``CLAGENTIC_LOADOUT_TEST_REPORTS_DIR``
environment variable, the user-level ``test.reports_dir`` setting, then
``<user config root>/state/test-reports``.

A run can also end ``timed_out`` (its prepare step or command passed the effective
timeout; written by the run itself), ``not_started`` (its wait for a lock passed the
configured lock wait budget, so nothing ran; written by the run itself) or ``stopped``
(``clagentic-loadout test stop``; see ``repo_test.stop_cmd``). All are terminal and
carry no test results, so like ``interrupted`` they are never what ``latest`` or
``--sha`` selects.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from clagentic_loadout.repo_test import liveness
from clagentic_loadout.review.atomic_io import ensure_private_dir, write_json_atomic
from clagentic_loadout.transport.provider_config import (
    DEFAULT_USER_CONFIG_ROOT,
    load_user_config_section,
)

REPORTS_DIR_ENV_VAR = "CLAGENTIC_LOADOUT_TEST_REPORTS_DIR"
CONFIG_SECTION = "test"
CONFIG_KEY_REPORTS_DIR = "reports_dir"
#: Secret-key disposition of `test:` for `config show`.
CONFIG_SECRET_KEYS = ({"section": CONFIG_SECTION, "reason": "directory paths, limits and test variables; not for secrets"},)

RUN_ID_RE = re.compile(r"^(\d{8}T\d{6}Z)-(\d{1,10})\Z")
# A second run started in the same second by the same process takes the next
# second's id rather than colliding.
_ID_ATTEMPTS = 60

PROVENANCE_FILE = "provenance.json"
RESULT_FILE = "result.json"
JUNIT_FILE = "junit.xml"
LOG_FILE = "output.log"
STREAM_FILE = "go-test.jsonl"
PREPARE_LOG_FILE = "prepare.log"

STATE_COMPLETE = "complete"
STATE_UNRUNNABLE = "unrunnable"
STATE_RUNNING = "running"
STATE_INTERRUPTED = "interrupted"
STATE_TIMED_OUT = "timed_out"
STATE_STOPPED = "stopped"
# The run's wait for a lock passed the configured lock wait budget: no command ever ran.
STATE_NOT_STARTED = "not_started"
# States of a run that ended without test results of its own: `latest` and `--sha`
# never select one.
NO_RESULT_STATES = frozenset({STATE_INTERRUPTED, STATE_TIMED_OUT, STATE_STOPPED, STATE_NOT_STARTED})
# States after which a run never changes.
TERMINAL_STATES = frozenset({STATE_COMPLETE, STATE_UNRUNNABLE}) | NO_RESULT_STATES

PROCESS_KEY = "process"
# The identity of the test command a detached run started, written by its supervisor
# so `test stop` can reach the command's own session.
COMMAND_FILE = "command-process.json"
# The run's own writable scratch directory, recorded when the run starts so an
# interrupted read can remove it.
SCRATCH_FILE = "scratch.json"
# What a run that has not finished is doing: waiting for a lock (queued, naming the runs
# it waits on) or past its locks and about to spawn (starting). Written by the supervisor;
# the command record takes over once a command exists.
WAIT_FILE = "wait.json"
# The last time the run's supervisor was seen alive, rewritten every HEARTBEAT_SECONDS
# while it runs, so a supervisor killed without a trace still dates its death.
HEARTBEAT_FILE = "heartbeat.json"
HEARTBEAT_SECONDS = 5.0
PHASE_QUEUED = "queued"
PHASE_STARTING = "starting"
PHASE_COMMAND = "command"
# The command has ended and the supervisor is reading its report and recording the result.
PHASE_FINISHING = "finishing"
# What the processes object says of a command that never existed.
COMMAND_NOT_STARTED = "not started"
_RESULT_SCHEMA = 1

_MAX_RECORD_BYTES = 8 * 1024 * 1024

# The reason recorded when a scratch directory was kept because the test command was
# still alive; a later read matches it to know the reap is worth retrying.
_COMMAND_ALIVE_PROBLEM = "the run's test command is still running, so its scratch was left in place"
# The reason recorded when no command process was recorded: it may have spawned, so
# the scratch stays. Not retried, since there is no recorded process to confirm gone.
_COMMAND_UNRECORDED_PROBLEM = (
    "the run's test command process was not recorded, so its scratch was left in place"
)

# How far ahead of the reader's clock a run may be dated before it counts as
# future-dated: enough for clock drift between the hosts sharing a reports root.
FUTURE_TOLERANCE = timedelta(minutes=5)


class StoreError(Exception):
    """A run or the reports root could not be resolved or read. The message names
    the id or path and what was found."""


@dataclass(frozen=True)
class RunRecord:
    """One finished run, as read back."""

    run_id: str
    result: Mapping[str, Any]
    provenance: Mapping[str, Any]

    @property
    def state(self) -> str:
        return str(self.result.get("state", ""))

    @property
    def head_sha(self) -> str | None:
        value = self.provenance.get("head_sha")
        return value if isinstance(value, str) and value else None

    @property
    def dirty(self) -> bool | None:
        # The result says dirty when a tree prepared clean changed before the run ended.
        if self.result.get("dirty") is True:
            return True
        value = self.provenance.get("dirty")
        return value if isinstance(value, bool) else None

    @property
    def repo(self) -> Mapping[str, Any]:
        value = self.provenance.get("repo")
        return value if isinstance(value, dict) else {}


def reports_root(
    env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None
) -> Path:
    """The reports root. It is not created here."""
    environ = os.environ if env is None else env
    configured = environ.get(REPORTS_DIR_ENV_VAR, "").strip()
    if configured:
        return Path(configured).expanduser()
    section = load_user_config_section(CONFIG_SECTION, config_root=config_root)
    from_config = section.get(CONFIG_KEY_REPORTS_DIR)
    if isinstance(from_config, str) and from_config.strip():
        return Path(from_config.strip()).expanduser()
    root = Path(config_root) if config_root is not None else DEFAULT_USER_CONFIG_ROOT
    return root / "state" / "test-reports"


def new_run_id(now: datetime | None = None, pid: int | None = None) -> str:
    moment = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return f"{moment}-{os.getpid() if pid is None else pid}"


def create_run_dir(root: Path, now: datetime | None = None) -> tuple[str, Path]:
    """Create the private directory of a new run under *root* (made if missing) and
    return ``(run id, directory)``. The directory is made exclusively, so a second run
    started by one process in the same second takes the next second's id instead of
    sharing the first run's directory. The id keeps the ``YYYYMMDDTHHMMSSZ-<pid>``
    grammar. Raises OSError when it cannot be made."""
    ensure_private_dir(root)
    base = now or datetime.now(timezone.utc)
    for attempt in range(_ID_ATTEMPTS):
        if attempt:
            run_id = new_run_id(base + timedelta(seconds=attempt))
        else:
            # No argument when the clock is not pinned: a caller may replace new_run_id.
            run_id = new_run_id(now) if now is not None else new_run_id()
        run_dir = root / run_id
        try:
            run_dir.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return run_id, run_dir
    raise FileExistsError(f"no free run id under {str(root)!r} after {_ID_ATTEMPTS} attempts")


def run_sort_key(run_id: str) -> tuple[str, int]:
    """Orders run ids oldest first: by timestamp, then by process id."""
    match = RUN_ID_RE.match(run_id)
    if match is None:
        raise StoreError(f"{run_id!r} is not a run id")
    return match.group(1), int(match.group(2))


def run_id_time(run_id: str) -> datetime:
    """The UTC moment a run id encodes. Raises StoreError for an id that matches the
    grammar but is not a real date, such as month 13."""
    stamp, _ = run_sort_key(run_id)
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise StoreError(f"{run_id!r} encodes a date that does not exist") from exc


def _recorded_start(run: RunRecord) -> datetime | None:
    """The run's recorded start, or None when it recorded none. Raises ValueError
    when it recorded one that is not a timestamp."""
    value = run.result.get("started_at")
    if not isinstance(value, str):
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def dated_time(run: RunRecord) -> datetime | None:
    """The latest of the moments a run carries: its id time and its recorded start.
    None when either cannot be read, which makes the run undatable."""
    try:
        moments = [run_id_time(run.run_id)]
        started = _recorded_start(run)
    except (StoreError, ValueError):
        return None
    if started is not None:
        moments.append(started)
    return max(moments)


def is_future_dated(run: RunRecord, now: datetime | None = None) -> bool:
    """Whether the run is dated later than *now* plus FUTURE_TOLERANCE. A recorder
    with a skewed clock writes such a run, and its id would otherwise sort above
    every real run recorded after it. An undatable run is not future-dated."""
    moment = dated_time(run)
    if moment is None:
        return False
    reference = now if now is not None else datetime.now(timezone.utc)
    return moment > reference + FUTURE_TOLERANCE


def is_undatable(run: RunRecord) -> bool:
    """Whether the run's date cannot be read from its id or its recorded start."""
    return dated_time(run) is None


def _read_json_object(path: Path, run_id: str) -> dict[str, Any]:
    try:
        if path.stat().st_size > _MAX_RECORD_BYTES:
            raise StoreError(f"run {run_id}: {path.name} is larger than {_MAX_RECORD_BYTES} bytes")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreError(f"run {run_id}: cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise StoreError(f"run {run_id}: {path.name} is not a JSON object")
    return data


def write_heartbeat(run_dir: Path) -> None:
    """Record now as the last time the run's supervisor was alive. Best effort: a
    failed write leaves the earlier heartbeat, and a run never fails for it."""
    with contextlib.suppress(OSError):
        write_json_atomic(
            run_dir / HEARTBEAT_FILE, {"at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid()}
        )


def _regular_stat(path: Path) -> os.stat_result | None:
    """The stat of *path* when it is a regular file, never following a link; None when
    it is absent, unreadable or anything else. The one guard for the run-directory
    files a reader opens on a run that may have died."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def read_heartbeat(run_dir: Path) -> str | None:
    """The time of the supervisor's last heartbeat, or None when it wrote none or the
    file is not a regular file."""
    path = run_dir / HEARTBEAT_FILE
    if _regular_stat(path) is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    at = data.get("at") if isinstance(data, dict) else None
    return at if isinstance(at, str) else None


@contextlib.contextmanager
def heartbeat(run_dir: Path) -> Iterator[None]:
    """Keep the supervisor's heartbeat current for as long as the block runs: one
    write at once, then one every HEARTBEAT_SECONDS from a daemon thread."""
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            write_heartbeat(run_dir)

    write_heartbeat(run_dir)
    thread = threading.Thread(target=beat, name="run-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)


def _output_last_written_at(run_dir: Path) -> str | None:
    """The modification time of the run's ``output.log`` as an ISO UTC string, or None
    when it is absent or not a regular file (a link is not followed)."""
    info = _regular_stat(run_dir / LOG_FILE)
    if info is None:
        return None
    return datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()


def _interrupt_evidence(run_dir: Path, first_read_at: str) -> dict[str, Any]:
    """What dates the death of a run that left no result, each value named as what it
    is. ``result.json`` is written once, at the first read of the interrupt, so
    ``interrupt_first_read_at`` (also the record's ``finished_at``) is when somebody
    looked, not when the run died. The supervisor was alive at its last heartbeat and
    gone by the first read. The output write time is the command's, which can outlive
    its supervisor, so it dates the death only while the command is gone too."""
    return {
        "supervisor_last_heartbeat_at": read_heartbeat(run_dir),
        "output_last_written_at": _output_last_written_at(run_dir),
        "interrupt_first_read_at": first_read_at,
        "note": (
            "the run's process left no result: it died between its last heartbeat and the first "
            "read of the interrupt; finished_at is the first read, not the time of death"
        ),
    }


def _unfinished_result(
    run_id: str,
    process: Mapping[str, Any],
    state: str,
    problem: str | None,
    run_dir: Path | None = None,
) -> dict[str, Any]:
    """The result a run without a ``result.json`` reads as. ``counts`` is null: no
    test result exists, so none is invented. An interrupted result of a known
    *run_dir* carries the evidence that dates the death."""
    finished_at = datetime.now(timezone.utc).isoformat() if state != STATE_RUNNING else None
    result = {
        "schema": _RESULT_SCHEMA,
        "run_id": run_id,
        "mode": process.get("mode"),
        "tier": process.get("tier"),
        "state": state,
        "problem": problem,
        "command": process.get("command"),
        "command_exit_code": None,
        "report_verification": None,
        "counts": None,
        "failing_ids": [],
        "started_at": process.get("started_at"),
        "finished_at": finished_at,
    }
    if state == STATE_INTERRUPTED and run_dir is not None and finished_at is not None:
        result["interrupt_evidence"] = _interrupt_evidence(run_dir, finished_at)
    return result


def record_end(
    run_dir: Path, run_id: str, process: Mapping[str, Any], state: str, problem: str, **extra: Any
) -> RunRecord:
    """Write the ``result.json`` of a detached run that ended without one, as *state*
    (stopped on request), and read it back. When a result is already there the run
    ended by itself first and that result is returned unchanged. Raises OSError when
    the record cannot be written."""
    result_path = run_dir / RESULT_FILE
    if not result_path.exists():
        write_json_atomic(
            result_path, {**_unfinished_result(run_id, process, state, problem), **extra}
        )
    provenance_path = run_dir / PROVENANCE_FILE
    provenance = _read_json_object(provenance_path, run_id) if provenance_path.is_file() else {}
    return RunRecord(run_id, _read_json_object(result_path, run_id), provenance)


def write_wait(
    run_dir: Path,
    phase: str,
    *,
    scope: str | None = None,
    waiting_on: list[str] | None = None,
    since: str | None = None,
    holders: list[dict[str, str]] | None = None,
    queue_ahead: list[str] | None = None,
) -> str | None:
    """Record the phase of an unfinished run. *holders* are the runs it waits on with
    their repo and start time; *queue_ahead* the run ids queued for the host slot
    before it (None when it holds no place in that queue). Returns a problem text when the record could not be
    written, else None. A marker that cannot be replaced is removed: a stale
    ``queued`` marker would claim that no command exists while one is about to."""
    record = {
        "phase": phase,
        "scope": scope,
        "waiting_on": waiting_on,
        "holders": holders,
        "queue_ahead": queue_ahead,
        "since": since or datetime.now(timezone.utc).isoformat(),
    }
    try:
        write_json_atomic(run_dir / WAIT_FILE, record)
    except OSError as exc:
        with contextlib.suppress(OSError):
            (run_dir / WAIT_FILE).unlink(missing_ok=True)
        return f"cannot record the {phase} phase of the run: {exc}"
    return None


def read_wait(run_dir: Path) -> dict[str, Any] | None:
    """The phase record of an unfinished run, or None when absent or unreadable."""
    try:
        data = json.loads((run_dir / WAIT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("phase"), str) else None


def read_command(run_dir: Path) -> dict[str, Any] | None:
    """The identity the supervisor recorded for the last command it spawned, or None."""
    try:
        data = json.loads((run_dir / COMMAND_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def command_never_started(run_dir: Path) -> bool:
    """Whether the run's own wait record shows it is queued and no command record
    exists: the supervisor has not reached a spawn. Any other absence of a command
    record (starting, or no wait record at all) is not proof that no command exists."""
    wait = read_wait(run_dir)
    return wait is not None and wait["phase"] == PHASE_QUEUED and not (run_dir / COMMAND_FILE).exists()


def _command_view(run_dir: Path, running: bool) -> dict[str, Any]:
    """What is known of the run's test command: its pid and whether it is alive
    (null when unknown or not yet started) and a ``state`` word."""
    if (run_dir / COMMAND_FILE).exists():
        identity = read_command(run_dir)
        if identity is None:
            return {"pid": None, "alive": None, "state": "unknown"}
        alive = liveness.is_alive(identity)
        return {
            "pid": identity.get("pid"),
            "alive": alive,
            "state": "running" if alive else "exited",
            "group_alive": not liveness.group_gone(identity.get("pid")),
        }
    wait = read_wait(run_dir)
    if wait is not None and wait["phase"] == PHASE_QUEUED:
        return {"pid": None, "alive": None, "state": COMMAND_NOT_STARTED}
    # Starting with no record may already have a command; a run still going will
    # record one, an interrupted run leaves it unknown.
    return {"pid": None, "alive": None, "state": "starting" if running else "unknown"}


def processes_of(run_dir: Path, process: Mapping[str, Any], *, running: bool) -> dict[str, Any]:
    """The ``processes`` object of an unfinished run: the supervisor and the command,
    each with its pid and liveness."""
    return {
        "supervisor": {"pid": process.get("pid"), "alive": liveness.is_alive(process)},
        "command": _command_view(run_dir, running),
    }


def _seconds_since(moment: Any) -> float | None:
    """Seconds from the ISO time *moment* to now, or None when it is not one."""
    if not isinstance(moment, str):
        return None
    try:
        then = datetime.fromisoformat(moment)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, round((datetime.now(timezone.utc) - then).total_seconds(), 1))


def _phase_of(run_dir: Path, command: Mapping[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """(phase, waiting_on) of a run whose supervisor is alive."""
    if command["state"] == "running":
        return PHASE_COMMAND, None
    wait = read_wait(run_dir)
    if wait is not None and wait["phase"] == PHASE_QUEUED and command["state"] == COMMAND_NOT_STARTED:
        runs = wait.get("waiting_on")
        holders = wait.get("holders")
        ahead = wait.get("queue_ahead")
        ahead = ahead if isinstance(ahead, list) else None
        return PHASE_QUEUED, {
            "scope": wait.get("scope"),
            "runs": runs if isinstance(runs, list) else None,
            "holders": holders if isinstance(holders, list) else None,
            "position": None if ahead is None else len(ahead) + 1,
            "runs_ahead": ahead,
            "since": wait.get("since"),
            "waited_seconds": _seconds_since(wait.get("since")),
        }
    if wait is not None and wait["phase"] == PHASE_FINISHING and command["state"] == "exited":
        return PHASE_FINISHING, None
    return PHASE_STARTING, None


def _overlay_processes(run_dir: Path, result: dict[str, Any], provenance: Mapping[str, Any]) -> dict[str, Any]:
    """An interrupted result with its ``processes`` read now: a command can outlive
    its supervisor, so what was true when the result was written may not be. A result
    that records the surviving command's end is final and is returned unchanged."""
    process = provenance.get(PROCESS_KEY)
    if result.get("state") != STATE_INTERRUPTED or "surviving_command" in result or not isinstance(process, dict):
        return result
    return {**result, "processes": processes_of(run_dir, process, running=False)}


def reap_scratch(run_dir: Path) -> dict[str, Any] | None:
    """Remove the run's scratch directory once its processes are confirmed gone;
    see ``_reap_scratch``."""
    return _reap_scratch(run_dir)


def record_survivor_end(
    run_dir: Path, run_id: str, process: Mapping[str, Any], command_pid: int, ended_by: str
) -> RunRecord:
    """Record that the command that outlived an interrupted run's supervisor was ended
    by ``test stop``. The state stays ``interrupted``: that is how the run ended. The
    scratch is reaped now that the command is gone. Raises OSError when the record
    cannot be written."""
    result_path = run_dir / RESULT_FILE
    if result_path.is_file():
        result = _read_json_object(result_path, run_id)
    else:
        result = _unfinished_result(run_id, process, STATE_INTERRUPTED, _interrupted_problem(process), run_dir)
    result = {
        # The processes recorded when the interrupt was first read are out of date now.
        **{key: value for key, value in result.items() if key != "processes"},
        "surviving_command": {
            "pid": command_pid,
            "ended_by": ended_by,
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "note": "the test command outlived the run's supervisor and was ended by `test stop`",
        },
    }
    scratch = _reap_scratch(run_dir)
    if scratch is not None:
        result["scratch"] = scratch
    write_json_atomic(result_path, result)
    provenance_path = run_dir / PROVENANCE_FILE
    provenance = _read_json_object(provenance_path, run_id) if provenance_path.is_file() else {}
    return RunRecord(run_id, result, provenance)


def _interrupted_problem(process: Mapping[str, Any]) -> str:
    return f"the run process (pid {process.get('pid')}) is gone and left no result"


def _activity(run_dir: Path) -> dict[str, Any] | None:
    """The progress of a running run, read from the size and modification time of its
    own ``output.log`` and never from its content. None when the log is absent or is
    not a regular file (a link is not followed)."""
    try:
        info = os.lstat(run_dir / LOG_FILE)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    written = datetime.fromtimestamp(info.st_mtime, timezone.utc)
    return {
        "output_bytes": info.st_size,
        "output_last_written_at": written.isoformat(),
        "seconds_since_output": max(0.0, round((datetime.now(timezone.utc) - written).total_seconds(), 1)),
    }


def _scratch_problem(path: Path) -> str | None:
    """Why *path* is not a scratch directory this reader may remove, or None."""
    # Imported here: child_sandbox reaches state_roots, which imports this module.
    from clagentic_loadout.child_sandbox import WORK_DIR_PREFIX

    if not path.is_absolute() or not path.name.startswith(WORK_DIR_PREFIX):
        return "the recorded path is not a run scratch directory path"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"cannot inspect the scratch directory: {exc}"
    if not stat.S_ISDIR(info.st_mode):
        return "the recorded scratch path is not a directory, or is a link"
    if info.st_uid != os.getuid():
        return "the scratch directory is owned by another user"
    return None


def _command_problem(run_dir: Path) -> str | None:
    """Why the scratch must stay because the test command is not confirmed gone, or
    None once it is: the recorded leader process is not alive and no process remains
    in the process group it led (the command runs in its own session, so what it
    started can outlive it). A command outlives a killed supervisor, and the scratch
    is recorded before the command spawns, so a missing or unreadable command record
    means its state is unknown, never gone; so does any probe error other than the
    group not existing. The exception is a run whose own wait record shows it was
    still queued: no spawn was reached, so no command ever existed."""
    if command_never_started(run_dir):
        return None
    record = run_dir / COMMAND_FILE
    if not record.is_file():
        return _COMMAND_UNRECORDED_PROBLEM
    try:
        identity = _read_json_object(record, run_dir.name)
    except StoreError:
        return _COMMAND_UNRECORDED_PROBLEM
    if liveness.is_alive(identity) or not liveness.group_gone(identity.get("pid")):
        return _COMMAND_ALIVE_PROBLEM
    return None


def _reap_scratch(run_dir: Path) -> dict[str, Any] | None:
    """Remove the scratch directory a run recorded at start, once its processes are
    confirmed gone, and describe what happened: ``{path, removed, problem}``. None when
    the run recorded no scratch. A directory already gone counts as removed."""
    try:
        recorded = _read_json_object(run_dir / SCRATCH_FILE, run_dir.name).get("path")
    except StoreError:
        return None
    if not isinstance(recorded, str) or not recorded:
        return None
    path = Path(recorded)
    problem = _scratch_problem(path)
    if problem is None:
        problem = _command_problem(run_dir)
    if problem is None:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            problem = f"cannot remove the scratch directory: {exc}"
    return {"path": recorded, "removed": problem is None, "problem": problem}


def _retry_scratch_reap(run_dir: Path, result: dict[str, Any]) -> dict[str, Any]:
    """A persisted result that kept the scratch because the command was alive: once the
    command is gone, reap it with the same guards and record the outcome. Any other
    result is returned unchanged, as is one whose directory another user owns."""
    scratch = result.get("scratch")
    if not isinstance(scratch, dict) or scratch.get("removed") is not False:
        return result
    if scratch.get("problem") != _COMMAND_ALIVE_PROBLEM:
        return result
    try:
        if run_dir.stat().st_uid != os.getuid():
            return result
        outcome = _reap_scratch(run_dir)
        if outcome is None or outcome == scratch:
            return result
        updated = {**result, "scratch": outcome}
        write_json_atomic(run_dir / RESULT_FILE, updated)
    except OSError:
        return result
    return updated


def _open_unfinished(
    candidate: Path,
    run_id: str,
    provenance: dict[str, Any],
    process: Mapping[str, Any],
    persist: bool = True,
) -> RunRecord:
    """A detached run that has no ``result.json``: running while its process is
    alive, otherwise interrupted, and that is persisted unless *persist* is false
    (a listing reads the same state without writing)."""
    if liveness.is_alive(process):
        running = _unfinished_result(run_id, process, STATE_RUNNING, None)
        running["activity"] = _activity(candidate)
        processes = processes_of(candidate, process, running=True)
        running["phase"], running["waiting_on"] = _phase_of(candidate, processes["command"])
        running["processes"] = processes
        return RunRecord(run_id, running, provenance)
    problem = _interrupted_problem(process)
    result = _unfinished_result(run_id, process, STATE_INTERRUPTED, problem, candidate)
    result["processes"] = processes_of(candidate, process, running=False)
    result_path = candidate / RESULT_FILE
    try:
        # A record only the owner may add to; another user's directory is read, not written.
        if persist and candidate.stat().st_uid == os.getuid() and not result_path.exists():
            scratch = _reap_scratch(candidate)
            if scratch is not None:
                result["scratch"] = scratch
            write_json_atomic(result_path, result)
    except OSError:
        pass
    if result_path.is_file():
        # Another reader persisted the same fact first; agree with what is on disk.
        persisted = _read_json_object(result_path, run_id)
        return RunRecord(run_id, _overlay_processes(candidate, persisted, provenance), provenance)
    return RunRecord(run_id, result, provenance)


def load_run(
    root: Path, run_id: str, *, include_unfinished: bool = True, persist_interrupted: bool = True
) -> RunRecord:
    """The run named *run_id*. *run_id* is untrusted: it must match the run id
    grammar before it touches a path. A detached run without a result opens as
    running or interrupted unless *include_unfinished* is false; any other run
    without a result has not finished and is refused. An interrupted read is
    written down once unless *persist_interrupted* is false."""
    if RUN_ID_RE.match(run_id) is None:
        raise StoreError(
            f"{run_id!r} is not a run id (expected YYYYMMDDTHHMMSSZ-<pid>, or 'latest')"
        )
    candidate = root / run_id
    try:
        if candidate.is_symlink():
            raise StoreError(f"run {run_id}: {str(candidate)!r} is a symlink, refusing it")
        if not candidate.is_dir():
            raise StoreError(f"run {run_id} not found under reports root {str(root)!r}")
        if candidate.resolve().parent != root.resolve():
            raise StoreError(
                f"run {run_id}: {str(candidate)!r} does not resolve under {str(root)!r}"
            )
        result_path = candidate / RESULT_FILE
        provenance_path = candidate / PROVENANCE_FILE
        if not result_path.is_file():
            if include_unfinished and provenance_path.is_file():
                provenance = _read_json_object(provenance_path, run_id)
                process = provenance.get(PROCESS_KEY)
                if isinstance(process, dict):
                    return _open_unfinished(candidate, run_id, provenance, process, persist_interrupted)
            raise StoreError(f"run {run_id} under {str(root)!r} has not finished (no {RESULT_FILE})")
    except OSError as exc:
        raise StoreError(f"run {run_id}: cannot inspect {str(candidate)!r}: {exc}") from exc
    result = _read_json_object(result_path, run_id)
    if persist_interrupted:
        result = _retry_scratch_reap(candidate, result)
    provenance = _read_json_object(provenance_path, run_id) if provenance_path.is_file() else {}
    result = _overlay_processes(candidate, result, provenance)
    return RunRecord(run_id=run_id, result=result, provenance=provenance)


def _passes(root: Path, run_id: str, wanted: Callable[[RunRecord], bool]) -> bool:
    """Whether *wanted* accepts the run on its provenance alone. A missing one reads
    as empty; one that cannot be read passes nothing."""
    path = root / run_id / PROVENANCE_FILE
    try:
        provenance = _read_json_object(path, run_id) if path.is_file() else {}
    except (OSError, StoreError):
        return False
    return wanted(RunRecord(run_id, {}, provenance))


def list_runs(
    root: Path,
    *,
    include_unfinished: bool = False,
    wanted: Callable[[RunRecord], bool] | None = None,
    enough: Callable[[list[RunRecord]], bool] | None = None,
    now: datetime | None = None,
) -> list[RunRecord]:
    """Every finished, readable run under *root*, oldest first. Entries that are
    not run directories, are unfinished, or cannot be read are skipped. With
    *include_unfinished*, a detached run still running or interrupted is listed
    too, and nothing is written for it. Raises StoreError when *root* itself is
    missing or unreadable.

    Runs are read newest id first, and two arguments keep that short. *wanted*
    sees a record holding only the provenance, and a run it rejects is read no
    further. *enough* sees the runs kept so far, newest first; once it is true,
    only runs whose id is future-dated or cannot be dated are still read."""
    try:
        if not root.is_dir():
            raise StoreError(f"reports root {str(root)!r} does not exist (no test run has been recorded)")
        names = sorted(
            (entry.name for entry in root.iterdir() if RUN_ID_RE.match(entry.name)),
            key=run_sort_key,
        )
    except OSError as exc:
        raise StoreError(f"cannot read reports root {str(root)!r}: {exc}") from exc
    runs: list[RunRecord] = []
    done = False
    for name in reversed(names):
        if done:
            by_id = RunRecord(name, {}, {})
            if not (is_undatable(by_id) or is_future_dated(by_id, now)):
                continue
        if wanted is not None and not _passes(root, name, wanted):
            continue
        try:
            runs.append(
                load_run(root, name, include_unfinished=include_unfinished, persist_interrupted=False)
            )
        except StoreError:
            continue
        done = done or (enough is not None and enough(runs))
    return runs[::-1]


__all__ = [
    "CONFIG_KEY_REPORTS_DIR",
    "CONFIG_SECTION",
    "JUNIT_FILE",
    "LOG_FILE",
    "PREPARE_LOG_FILE",
    "PROVENANCE_FILE",
    "REPORTS_DIR_ENV_VAR",
    "RESULT_FILE",
    "STREAM_FILE",
    "RUN_ID_RE",
    "PROCESS_KEY",
    "COMMAND_FILE",
    "COMMAND_NOT_STARTED",
    "PHASE_COMMAND",
    "PHASE_FINISHING",
    "PHASE_QUEUED",
    "PHASE_STARTING",
    "WAIT_FILE",
    "SCRATCH_FILE",
    "NO_RESULT_STATES",
    "STATE_COMPLETE",
    "STATE_INTERRUPTED",
    "STATE_NOT_STARTED",
    "STATE_RUNNING",
    "STATE_STOPPED",
    "STATE_TIMED_OUT",
    "STATE_UNRUNNABLE",
    "TERMINAL_STATES",
    "FUTURE_TOLERANCE",
    "HEARTBEAT_FILE",
    "HEARTBEAT_SECONDS",
    "RunRecord",
    "StoreError",
    "dated_time",
    "is_future_dated",
    "is_undatable",
    "command_never_started",
    "create_run_dir",
    "heartbeat",
    "list_runs",
    "load_run",
    "new_run_id",
    "processes_of",
    "read_command",
    "read_heartbeat",
    "read_wait",
    "reap_scratch",
    "record_end",
    "record_survivor_end",
    "write_heartbeat",
    "write_wait",
    "reports_root",
    "run_id_time",
    "run_sort_key",
]
