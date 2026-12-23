"""push.detached_verify -- a `push.verify` entry that runs as a recorded detached
test run instead of inside the push.

A check that queues on the host test lock can wait longer than the push may stay
open, and `timeout_seconds` is wall time around the whole check, so the queue wait
counts against it. An entry declared ``detached_recorded: true`` (and whose argv is a
`clagentic-loadout test run` command) is therefore not waited for. The first
`loadout-push` starts the entry's own argv with ``--detach --expect-head <head>``,
leaves a pointer to the run, and ends with the pending exit, pushing nothing. A later
call for the same repository, head, tree and entry reads the run through the test
store and, when it passed, goes on with a `push.verify` result built from it; the
verdict record is written by the push's usual record step, so the merge gate and the
passed-record reuse read it as they read any other.

THE KEY. A pointer is looked up by repository, checkout path, head commit, tree of that
commit and a digest of the entry (its name and argv). A call at another head, tree,
checkout or entry finds no pointer and starts a fresh run; it never proceeds on another
key's run, and one checkout's pointer is never retired by another's.

ONE RUN PER KEY. A call holds an exclusive advisory lock (``flock``) on the key's lock
file while it reads the pointer, starts a run when there is none, writes the pointer and
retires it, so two concurrent calls never start two runs and one call never retires a
pointer another just wrote. The kernel releases the lock when its holder exits, so there
is nothing stale to detect. The lock file is never deleted, and the descriptor is
close-on-exec, so a started run does not hold the lock.

THE RUN COUNTS only when it is complete, recorded at that head on a clean tree of that
checkout, of the mode (and tier or files) the entry names, with zero failed tests and a
zero command exit. The run records the test command the repository declares, not the
verb's own arguments, so the entry is matched on what the record does hold: its mode,
tier and files. Queue time is outside the check's own limit: the test run keeps its
wait for the lock out of its ``--timeout`` and bounds the wait with its own lock-wait
budget. The test-report root is screened against the checkout before it is read.

STATES, read from the test store (``repo_test.store.load_run``), never from the verb's
output after the start:

* queued or running: pending again, with the same run id and no second run;
* complete, matching and passing: the check passed;
* complete with failing tests: a measured failure. It raises the same
  ``VerificationFailedError`` an in-call check does, so the push refuses and the update
  path leaves the same failing verdict record, and the pointer is retired;
* stopped, interrupted, timed out, not started or unrunnable, or a run that does not
  match the key: the push does not proceed, the result names the run and why, and the
  pointer is retired so the next call starts a fresh run. A run that ended without a
  result is never turned into a failing verdict record: it measured nothing, so it
  cannot displace a completed pass at the same head.

WHERE A POINTER LIVES. Under the detached verify root
(``CLAGENTIC_LOADOUT_DETACHED_VERIFY_DIR``, the user-level ``push.detached_verify_dir``
setting, then ``<user config root>/state/detached-verify``), never in the checkout::

    <root>/<head sha>/<key digest>.json         the pointer
    <root>/<head sha>/<key digest>.lock         locked while a call works on the key
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import subprocess
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from clagentic_loadout.artifact_store import StoreError as ArtifactStoreError
from clagentic_loadout.artifact_store import StoreKind, refuse_untrusted, resolve_root
from clagentic_loadout.child_sandbox import build_child_env
from clagentic_loadout.push.push_redaction import redact_then_bound
from clagentic_loadout.push.verify_config import VerifyEntry
from clagentic_loadout.push.verify_run import VerificationFailedError, VerifyResult
from clagentic_loadout.repo_test import store as test_store
from clagentic_loadout.repo_test.detach import PLACEMENT_ENV_VARS
from clagentic_loadout.repo_test.exits import EXIT_TESTS_FAILED
from clagentic_loadout.repo_test.spec import MODE_FILES, MODE_TIER, RUN_MODES
from clagentic_loadout.review.atomic_io import (
    PRIVATE_FILE_MODE,
    ensure_private_dir,
    write_json_atomic,
)
from clagentic_loadout.verdict_record.record import utc_timestamp

ROOT_ENV_VAR = "CLAGENTIC_LOADOUT_DETACHED_VERIFY_DIR"
CONFIG_SECTION = "push"
CONFIG_KEY_ROOT = "detached_verify_dir"

_STORE_KIND = StoreKind(
    label="detached verify pointers",
    env_var=ROOT_ENV_VAR,
    section=CONFIG_SECTION,
    key=CONFIG_KEY_ROOT,
    default_subdir="detached-verify",
)

#: Names the test-report root in a refusal when it is inside the checkout.
_REPORTS_KIND = StoreKind(
    label="test reports",
    env_var=test_store.REPORTS_DIR_ENV_VAR,
    section=test_store.CONFIG_SECTION,
    key=test_store.CONFIG_KEY_REPORTS_DIR,
    default_subdir="test-reports",
)

POINTER_SCHEMA = 1

#: Flags appended to the entry's argv to start its run detached at the head.
DETACH_FLAG = "--detach"
EXPECT_HEAD_FLAG = "--expect-head"

#: Seconds the start of a detached run may take. The run itself is not bounded
#: here: starting one only records it and starts its supervisor.
START_TIMEOUT_SECONDS = 120

#: Seconds a call waits for another call's lock on the key: past the longest the
#: holder's start of a run may take.
LOCK_WAIT_SECONDS = START_TIMEOUT_SECONDS + 15
_POLL_SECONDS = 0.2
#: Options of `test run` that take a value, skipped when finding the mode.
_VALUE_OPTIONS = frozenset({"--repo-root", "--base", "--timeout", "--expect-repo", "--expect-head", "--env"})

_STDERR_TAIL_CHARS = 400
_DIGEST_LENGTH = 32

OUTCOME_PENDING = "pending"
OUTCOME_REFUSED = "refused"


class DetachedVerifyError(Exception):
    """A detached `push.verify` entry did not pass on this call. The message names
    the entry and the run."""

    #: The value of the `result` field of the JSON line printed with the exit.
    outcome = ""

    def __init__(self, message: str, items: list[dict[str, Any]], head_sha: str) -> None:
        super().__init__(message)
        self.items = items
        self.head_sha = head_sha

    def envelope(self) -> dict[str, Any]:
        return {
            "result": self.outcome,
            "verification": self.outcome,
            "head_sha": self.head_sha,
            "checks": self.items,
        }


class DetachedVerifyPendingError(DetachedVerifyError):
    """At least one detached run is queued or running, or was just started."""

    outcome = OUTCOME_PENDING


class DetachedVerifyRefusedError(DetachedVerifyError):
    """A detached run cannot stand for the check: it failed, ended without a result,
    does not match the key, or could not be started or read."""

    outcome = OUTCOME_REFUSED


@dataclass(frozen=True)
class DetachedContext:
    """What a run must be a measurement of."""

    project_root: Path
    #: `owner/repo` of the pull request's repository.
    repo: str
    head_sha: str
    tree_sha: str
    #: True when the checkout has no uncommitted change. A run started on a dirty
    #: tree records dirty and is never accepted, so none is started.
    clean: bool


def pointer_root(
    env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None
) -> Path:
    """The pointer root. It is not created here."""
    return resolve_root(_STORE_KIND, env, config_root=config_root)


def pointer_file(
    entry: VerifyEntry,
    ctx: DetachedContext,
    env: Mapping[str, str] | None = None,
    *,
    config_root: str | Path | None = None,
) -> Path:
    """Where the pointer of *entry* at *ctx* is kept."""
    return _pointer_path(pointer_root(env, config_root=config_root), ctx, entry_digest(entry))


def entry_digest(entry: VerifyEntry) -> str:
    """A digest of what the entry runs: a changed name or argv is another entry."""
    text = json.dumps([entry.name, list(entry.argv)], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]


def _key_digest(ctx: DetachedContext, digest: str) -> str:
    text = "\n".join((ctx.repo, _checkout(ctx), ctx.head_sha, ctx.tree_sha, digest))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]


def _checkout(ctx: DetachedContext) -> str:
    return str(ctx.project_root.resolve())


def _pointer_path(root: Path, ctx: DetachedContext, digest: str) -> Path:
    return root / ctx.head_sha / f"{_key_digest(ctx, digest)}.json"


@contextlib.contextmanager
def _key_lock(pointer: Path, entry: VerifyEntry, ctx: DetachedContext) -> Iterator[None]:
    """Hold the exclusive lock of *pointer*'s key. The lock file sits beside the
    pointer, in the same owner-only directory, and a symlink at either is refused."""
    lock = pointer.with_suffix(".lock")
    try:
        ensure_private_dir(lock.parent)
        # O_CLOEXEC: a run that inherited the descriptor would keep the lock for its life.
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, PRIVATE_FILE_MODE)
    except OSError as exc:
        raise _refuse(
            entry, ctx, None, "not started",
            f"cannot open the lock file {str(lock)!r}: {exc}", retired=False,
        ) from exc
    try:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise _refuse(
                        entry, ctx, None, "not started",
                        f"cannot lock {str(lock)!r}: {exc}", retired=False,
                    ) from exc
                if time.monotonic() >= deadline:
                    raise _refuse(
                        entry, ctx, None, "not started",
                        f"waited {LOCK_WAIT_SECONDS} seconds for the lock {str(lock)!r}, which "
                        "another push of this check still holds",
                        retired=False,
                    ) from exc
                time.sleep(_POLL_SECONDS)
        yield
    finally:
        os.close(fd)


def _read_pointer(path: Path) -> dict[str, Any] | None | str:
    """The pointer in *path*, None when there is none, or the problem text when it
    cannot be read."""
    if path.is_symlink():
        return f"{path.name} is a symlink"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"{path.name} cannot be read: {exc}"
    return data if isinstance(data, dict) else f"{path.name} is not a JSON object"


def _write_pointer(path: Path, ctx: DetachedContext, entry: VerifyEntry, digest: str, run_id: str) -> None:
    write_json_atomic(
        path,
        {
            "schema": POINTER_SCHEMA,
            "repo": ctx.repo,
            "checkout": _checkout(ctx),
            "head_sha": ctx.head_sha,
            "tree_sha": ctx.tree_sha,
            "entry": entry.name,
            "entry_digest": digest,
            "run_id": run_id,
            "started_at": utc_timestamp(),
        },
    )


def _retire(path: Path) -> None:
    path.unlink(missing_ok=True)


def _item(entry: VerifyEntry, run_id: str | None, state: str, why: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {"entry": entry.name, "run_id": run_id, "state": state}
    if why:
        item["why"] = why
    return item


def _refuse(entry: VerifyEntry, ctx: DetachedContext, run_id: str | None, state: str, why: str, *, retired: bool) -> DetachedVerifyRefusedError:
    run = f"recorded run {run_id} is {state}" if run_id else f"no recorded run exists ({state})"
    tail = (
        "; its pointer was retired, so the next call starts a fresh run"
        if retired else ""
    )
    return DetachedVerifyRefusedError(
        f"push.verify check {entry.name!r}: {run}: {why}. The push does not proceed "
        f"on it{tail}. Nothing was pushed.",
        [_item(entry, run_id, state, why)],
        ctx.head_sha,
    )


def _start(entry: VerifyEntry, ctx: DetachedContext, env: Mapping[str, str]) -> str:
    """Start *entry*'s run detached at the head and return its run id."""
    argv = list(entry.argv)
    # Ahead of any `--`, after which the test verb reads every argument as a file.
    end = argv.index("--") if "--" in argv else len(argv)
    argv[end:end] = [DETACH_FLAG, EXPECT_HEAD_FLAG, ctx.head_sha]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(ctx.project_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=dict(env),
            timeout=START_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _refuse(
            entry, ctx, None, "not started",
            f"the detached run could not be started ({type(exc).__name__}: "
            f"{redact_then_bound(str(exc), max_chars=_STDERR_TAIL_CHARS)})",
            retired=False,
        ) from exc
    if proc.returncode != 0:
        tail = redact_then_bound((proc.stderr or "").strip(), max_chars=_STDERR_TAIL_CHARS)
        raise _refuse(
            entry, ctx, None, "not started",
            f"the test verb refused to start the detached run (exit {proc.returncode}): {tail}",
            retired=False,
        )
    try:
        run_id = json.loads(proc.stdout)["run_id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise _refuse(
            entry, ctx, None, "not started",
            "the test verb started a run but printed no run id",
            retired=False,
        ) from exc
    if not isinstance(run_id, str) or test_store.RUN_ID_RE.match(run_id) is None:
        raise _refuse(
            entry, ctx, None, "not started", "the test verb printed a malformed run id", retired=False
        )
    return run_id


def _moment(value: object) -> str:
    """A run's ISO time as the verdict record's UTC timestamp, or now when absent."""
    try:
        return utc_timestamp(datetime.fromisoformat(str(value)))
    except ValueError:
        return utc_timestamp()


def _pointer_mismatch(pointer: Mapping[str, Any], ctx: DetachedContext, digest: str) -> str | None:
    wanted = {
        "repo": ctx.repo,
        "checkout": _checkout(ctx),
        "head_sha": ctx.head_sha,
        "tree_sha": ctx.tree_sha,
        "entry_digest": digest,
    }
    for field, value in wanted.items():
        if pointer.get(field) != value:
            return f"the pointer names {field} {pointer.get(field)!r}, not {value!r}"
    run_id = pointer.get("run_id")
    if not isinstance(run_id, str) or test_store.RUN_ID_RE.match(run_id) is None:
        return f"the pointer names no valid run id ({run_id!r})"
    return None


def _entry_selection(argv: tuple[str, ...]) -> tuple[str | None, list[str]]:
    """(mode, rest) of a `clagentic-loadout test run` argv: the mode word and the
    positional arguments after it (the tier name or the files), options skipped.
    Every argument after `--` is positional."""
    positional: list[str] = []
    args = iter(argv[3:])
    for arg in args:
        if arg == "--":
            positional.extend(args)
        elif arg in _VALUE_OPTIONS:
            next(args, None)
        elif not arg.startswith("-"):
            positional.append(arg)
    if not positional or positional[0] not in RUN_MODES:
        return None, positional
    return positional[0], positional[1:]


def _recorded_name(root: Path, name: str) -> str:
    """*name* in the form the test verb records a file: repo-relative and resolved.
    A name outside *root* is left as written, and matches nothing."""
    resolved = (root / name).resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        return name


def _command_problem(run: test_store.RunRecord, entry: VerifyEntry, root: Path) -> str | None:
    """Why the run is not a run of *entry*'s command, or None. The record holds the
    test command the repository declares, not the verb's arguments, so what is
    compared is what it does hold: the mode, the tier, and the files."""
    mode, rest = _entry_selection(entry.argv)
    if mode is None:
        return "the entry names no test mode to compare the run with"
    if run.result.get("mode") != mode:
        return f"its recorded mode is {run.result.get('mode')!r}, not {mode!r}"
    if mode == MODE_TIER and run.result.get("tier") != (rest[0] if rest else None):
        return f"its recorded tier is {run.result.get('tier')!r}, not {rest[:1]!r}"
    if mode == MODE_FILES:
        if not rest:
            return "the entry names no file to compare the run with"
        names = [_recorded_name(root, name) for name in rest]
        recorded = run.result.get("command")
        if not isinstance(recorded, list) or recorded[len(recorded) - len(names):] != names:
            return "its recorded command does not end with the files the entry names"
    return None


def _run_problem(
    run: test_store.RunRecord, ctx: DetachedContext, entry: VerifyEntry
) -> tuple[str, str] | None:
    """(state, why) when a complete *run* is not a pass of this key, else None.
    A state of `failed` is a measured failure of this head; anything else measured
    nothing about it."""
    repo_path = run.repo.get("path")
    if repo_path != _checkout(ctx):
        return "mismatched", f"it was recorded for {repo_path!r}, not this checkout"
    if run.head_sha is None or run.head_sha.lower() != ctx.head_sha.lower():
        return "mismatched", f"it was recorded at head {run.head_sha}, not {ctx.head_sha}"
    if run.dirty is not False:
        return "mismatched", "it was not taken on a clean tree"
    command = _command_problem(run, entry, ctx.project_root)
    if command is not None:
        return "mismatched", command
    counts = run.result.get("counts")
    failed = counts.get("failed") if isinstance(counts, dict) else None
    if failed != 0:
        return "failed", (
            "it did not record zero failures" if failed is None else f"{failed} test(s) failed"
        )
    exit_code = run.result.get("command_exit_code")
    if exit_code != 0:
        return "failed", f"its command exited {exit_code}"
    return None


def _obtain_pointer(
    entry: VerifyEntry,
    ctx: DetachedContext,
    path: Path,
    digest: str,
    start_env: Mapping[str, str],
) -> tuple[dict[str, Any] | str | None, str | None]:
    """(pointer, started run id): the key's pointer, or the run started and recorded
    when it has none. Exactly one of the two is set; a pointer that cannot be read is
    the problem text. The caller holds the key's lock."""
    pointer = _read_pointer(path)
    if pointer is not None:
        return pointer, None
    if not ctx.clean:
        raise _refuse(
            entry, ctx, None, "not started",
            "the checkout has uncommitted changes, so a recorded run would not describe the "
            "head; commit or remove them",
            retired=False,
        )
    run_id = _start(entry, ctx, start_env)
    try:
        _write_pointer(path, ctx, entry, digest, run_id)
    except OSError as exc:
        raise _refuse(
            entry, ctx, run_id, "started but not recorded",
            f"the pointer under {str(path.parent)!r} could not be written ({exc}); stop "
            f"the run with `clagentic-loadout test stop {run_id}`",
            retired=False,
        ) from exc
    return None, run_id


def resolve_entry(
    entry: VerifyEntry,
    ctx: DetachedContext,
    *,
    env: Mapping[str, str] | None = None,
    config_root: str | Path | None = None,
) -> VerifyResult:
    """The passed result of the detached *entry* at *ctx*, or a raised outcome.

    Starts the run when no pointer exists for the key (and the tree is clean).

    Raises:
        DetachedVerifyPendingError: the run was started or is still queued or running.
        DetachedVerifyRefusedError: the run cannot stand for the check (see the module
            docstring), or could not be started or read.
        VerificationFailedError: the run is complete and measured failing tests.
    """
    source = os.environ if env is None else env
    child_env = build_child_env(source, entry.env_passthrough)
    root = pointer_root(source, config_root=config_root)
    reports = test_store.reports_root(child_env, config_root=config_root)
    try:
        refuse_untrusted(root, (ctx.project_root,), _STORE_KIND)
        refuse_untrusted(reports, (ctx.project_root,), _REPORTS_KIND)
    except ArtifactStoreError as exc:
        raise _refuse(entry, ctx, None, "not started", str(exc), retired=False) from exc
    digest = entry_digest(entry)
    path = _pointer_path(root, ctx, digest)
    # Added for the start, where they decide where the run is placed. With the network off the
    # test command inherits them too, as it gets its supervisor's whole environment (less the
    # session variables under --isolated-home); with the network allowed it gets the allow list
    # and what the test block's env_passthrough names.
    start_env = {**child_env, **{name: source[name] for name in PLACEMENT_ENV_VARS if name in source}}
    with _key_lock(path, entry, ctx):
        return _resolve_locked(entry, ctx, path, digest, reports, start_env)


def _resolve_locked(
    entry: VerifyEntry,
    ctx: DetachedContext,
    path: Path,
    digest: str,
    reports: Path,
    start_env: Mapping[str, str],
) -> VerifyResult:
    """`resolve_entry` for the key of *path*, under its lock."""
    pointer, started = _obtain_pointer(entry, ctx, path, digest, start_env)
    if started is not None:
        raise DetachedVerifyPendingError(
            _pending_message([(entry, started, True)], ctx),
            [_item(entry, started, "started")],
            ctx.head_sha,
        )
    if isinstance(pointer, str):
        _retire(path)
        raise _refuse(entry, ctx, None, "unreadable", pointer, retired=True)
    problem = _pointer_mismatch(pointer or {}, ctx, digest)
    run_id = str((pointer or {}).get("run_id"))
    if problem is not None:
        _retire(path)
        raise _refuse(entry, ctx, run_id, "mismatched", problem, retired=True)
    try:
        run = test_store.load_run(
            reports, run_id, include_unfinished=True, persist_interrupted=False
        )
    except test_store.StoreError as exc:
        _retire(path)
        raise _refuse(entry, ctx, run_id, "unreadable", str(exc), retired=True) from exc
    if run.state == test_store.STATE_RUNNING:
        raise DetachedVerifyPendingError(
            _pending_message([(entry, run_id, False)], ctx),
            [_item(entry, run_id, "running")],
            ctx.head_sha,
        )
    verdict = (
        _run_problem(run, ctx, entry)
        if run.state == test_store.STATE_COMPLETE
        else (run.state or "unreadable", str(run.result.get("problem") or "it ended without a result"))
    )
    if verdict is not None:
        _retire(path)
        if verdict[0] == "failed":
            failing = VerifyResult(
                name=entry.name,
                argv=entry.argv,
                exit_code=EXIT_TESTS_FAILED,
                timed_out=False,
                timeout_seconds=entry.timeout_seconds,
                stdout_tail=f"recorded run {run_id} (detached) is complete at {ctx.head_sha}: {verdict[1]}",
                stderr_tail="",
                started=_moment(run.result.get("started_at")),
                finished=_moment(run.result.get("finished_at")),
            )
            raise VerificationFailedError(failing, (failing,))
        raise _refuse(entry, ctx, run_id, verdict[0], verdict[1], retired=True)
    return VerifyResult(
        name=entry.name,
        argv=entry.argv,
        exit_code=0,
        timed_out=False,
        timeout_seconds=entry.timeout_seconds,
        stdout_tail=(
            f"recorded run {run_id} (detached) passed at {ctx.head_sha}: complete, "
            f"0 failed, clean tree"
        ),
        stderr_tail="",
        started=_moment(run.result.get("started_at")),
        finished=_moment(run.result.get("finished_at")),
    )


def _pending_message(runs: list[tuple[VerifyEntry, str, bool]], ctx: DetachedContext) -> str:
    lines = []
    for entry, run_id, started in runs:
        lines.append(
            f"push.verify check {entry.name!r}: recorded run {run_id} "
            f"{'started' if started else 'is queued or running'} at {ctx.head_sha}"
        )
    waits = " ; ".join(f"clagentic-loadout test report {run_id} --wait" for _e, run_id, _s in runs)
    return (
        f"{'; '.join(lines)}. Nothing was pushed. Run loadout-push again with the same arguments "
        f"once it ends (to wait for it: {waits})."
    )


def resolve_entries(
    entries: tuple[VerifyEntry, ...],
    ctx: DetachedContext,
    *,
    env: Mapping[str, str] | None = None,
    config_root: str | Path | None = None,
) -> dict[str, VerifyResult]:
    """The passed result of every detached entry of *entries*, by entry name. Every
    detached entry is started or read before any is reported pending, so several
    queue together; a refusal ends the call at once.

    Raises:
        DetachedVerifyPendingError: at least one entry is not finished.
        DetachedVerifyRefusedError: an entry's run cannot stand for the check.
    """
    passed: dict[str, VerifyResult] = {}
    pending: list[DetachedVerifyPendingError] = []
    for entry in entries:
        if not entry.detached_recorded:
            continue
        try:
            passed[entry.name] = resolve_entry(entry, ctx, env=env, config_root=config_root)
        except DetachedVerifyPendingError as exc:
            pending.append(exc)
    if pending:
        items = [item for exc in pending for item in exc.items]
        message = " | ".join(str(exc) for exc in pending) if len(pending) > 1 else str(pending[0])
        raise DetachedVerifyPendingError(message, items, ctx.head_sha)
    return passed


__all__ = [
    "DetachedContext",
    "DetachedVerifyError",
    "DetachedVerifyPendingError",
    "DetachedVerifyRefusedError",
    "ROOT_ENV_VAR",
    "entry_digest",
    "pointer_root",
    "pointer_file",
    "resolve_entries",
    "resolve_entry",
]
