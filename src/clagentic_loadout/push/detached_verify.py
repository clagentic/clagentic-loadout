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

THE KEY. A pointer is looked up by repository, head commit, tree of that commit and a
digest of the entry (its name and argv). A call at another head, tree or entry finds
no pointer and starts a fresh run; it never proceeds on another key's run.

THE RUN COUNTS only when it is complete, recorded at that head on a clean tree of that
repository, with zero failed tests and a zero command exit. Queue time is outside the
check's own limit: the test run keeps its wait for the lock out of its ``--timeout``
and bounds the wait with its own lock-wait budget.

STATES, read from the test store (``repo_test.store.load_run``), never from the verb's
output after the start:

* queued or running: pending again, with the same run id and no second run;
* complete, matching and passing: the check passed;
* complete with a failure, or stopped, interrupted, timed out, not started or
  unrunnable, or a run that does not match the key: the push does not proceed, the
  result names the run and why, and the pointer is retired so the next call starts a
  fresh run. A run that ended without a result (stopped, interrupted, timed out, not
  started, unrunnable) is never turned into a failing verdict record: it measured
  nothing, so it cannot displace a completed pass at the same head.

WHERE A POINTER LIVES. Under the detached verify root
(``CLAGENTIC_LOADOUT_DETACHED_VERIFY_DIR``, the user-level ``push.detached_verify_dir``
setting, then ``<user config root>/state/detached-verify``), never in the checkout::

    <root>/<head sha>/<key digest>.json
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from clagentic_loadout.artifact_store import StoreError as ArtifactStoreError
from clagentic_loadout.artifact_store import StoreKind, refuse_untrusted, resolve_root
from clagentic_loadout.child_sandbox import build_child_env
from clagentic_loadout.push.push_redaction import redact_then_bound
from clagentic_loadout.push.verify_config import VerifyEntry
from clagentic_loadout.push.verify_run import VerifyResult
from clagentic_loadout.repo_test import store as test_store
from clagentic_loadout.review.atomic_io import PRIVATE_DIR_MODE, write_json_atomic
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

POINTER_SCHEMA = 1

#: Flags appended to the entry's argv to start its run detached at the head.
DETACH_FLAG = "--detach"
EXPECT_HEAD_FLAG = "--expect-head"

#: Seconds the start of a detached run may take. The run itself is not bounded
#: here: starting one only records it and starts its supervisor.
START_TIMEOUT_SECONDS = 120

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


def entry_digest(entry: VerifyEntry) -> str:
    """A digest of what the entry runs: a changed name or argv is another entry."""
    text = json.dumps([entry.name, list(entry.argv)], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]


def _key_digest(ctx: DetachedContext, digest: str) -> str:
    text = "\n".join((ctx.repo, ctx.head_sha, ctx.tree_sha, digest))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]


def _pointer_path(root: Path, ctx: DetachedContext, digest: str) -> Path:
    return root / ctx.head_sha / f"{_key_digest(ctx, digest)}.json"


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
    path.parent.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    write_json_atomic(
        path,
        {
            "schema": POINTER_SCHEMA,
            "repo": ctx.repo,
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
    argv = [*entry.argv, DETACH_FLAG, EXPECT_HEAD_FLAG, ctx.head_sha]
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


def _run_problem(run: test_store.RunRecord, ctx: DetachedContext) -> tuple[str, str] | None:
    """(state, why) when a complete *run* is not a pass of this key, else None."""
    repo_path = run.repo.get("path")
    if repo_path != str(ctx.project_root.resolve()):
        return "mismatched", f"it was recorded for {repo_path!r}, not this checkout"
    if run.head_sha is None or run.head_sha.lower() != ctx.head_sha.lower():
        return "mismatched", f"it was recorded at head {run.head_sha}, not {ctx.head_sha}"
    if run.dirty is not False:
        return "mismatched", "it was not taken on a clean tree"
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
    """
    source = os.environ if env is None else env
    child_env = build_child_env(source, entry.env_passthrough)
    root = pointer_root(source, config_root=config_root)
    try:
        refuse_untrusted(root, (ctx.project_root,), _STORE_KIND)
    except ArtifactStoreError as exc:
        raise _refuse(entry, ctx, None, "not started", str(exc), retired=False) from exc
    digest = entry_digest(entry)
    path = _pointer_path(root, ctx, digest)
    pointer = _read_pointer(path)
    if isinstance(pointer, str):
        _retire(path)
        raise _refuse(entry, ctx, None, "unreadable", pointer, retired=True)
    if pointer is None:
        if not ctx.clean:
            raise _refuse(
                entry, ctx, None, "not started",
                "the checkout has uncommitted changes, so a recorded run would not describe the "
                "head; commit or remove them",
                retired=False,
            )
        run_id = _start(entry, ctx, child_env)
        try:
            _write_pointer(path, ctx, entry, digest, run_id)
        except OSError as exc:
            raise _refuse(
                entry, ctx, run_id, "started but not recorded",
                f"the pointer under {str(root)!r} could not be written ({exc}); stop the run with "
                f"`clagentic-loadout test stop {run_id}`",
                retired=False,
            ) from exc
        raise DetachedVerifyPendingError(
            _pending_message([(entry, run_id, True)], ctx),
            [_item(entry, run_id, "started")],
            ctx.head_sha,
        )
    problem = _pointer_mismatch(pointer, ctx, digest)
    run_id = str(pointer.get("run_id"))
    if problem is not None:
        _retire(path)
        raise _refuse(entry, ctx, run_id, "mismatched", problem, retired=True)
    try:
        run = test_store.load_run(
            test_store.reports_root(child_env, config_root=config_root),
            run_id,
            include_unfinished=True,
            persist_interrupted=False,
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
        _run_problem(run, ctx)
        if run.state == test_store.STATE_COMPLETE
        else (run.state or "unreadable", str(run.result.get("problem") or "it ended without a result"))
    )
    if verdict is not None:
        _retire(path)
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
    "resolve_entries",
    "resolve_entry",
]
