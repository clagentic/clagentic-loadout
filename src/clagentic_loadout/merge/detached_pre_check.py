"""merge.detached_pre_check -- a pre_check that runs as a recorded run which
outlives the merge call.

A pre_check can outlast what one caller call may wait for (a full test run). A step
declared `detached_recorded: true` in `merge: pre_checks:` is therefore not run
inside `loadout-merge`. The merge builds the merge-result clone as it does for an
in-call check, starts the check there as a run owned by a supervisor process, and
exits with its pending outcome naming the run and its key. A later `loadout-merge`
for the same pull request reads the record.

THE PROOF IS UNCHANGED. The run executes the declared steps through
`merge.post_merge.run_post_merge_steps`, in a clone of the same merge-result tree,
with the same scrubbed environment, sandbox prefix, command and `timeout_seconds` an
in-call check has. Only who waits differs.

THE KEY. A record counts only at the key it was run at: the PR's base commit, its
head commit, the blob of the gate file the declaration was read from at that base
commit, and the tree of the merge result. A record at another key is STALE: it is
reported with both keys, never counted, and a new run starts.

WHERE A RECORD LIVES. Under the detached pre_check root (``CLAGENTIC_LOADOUT_DETACHED_PRE_CHECKS_DIR``,
the user-level ``merge.detached_pre_checks_dir`` setting, then
``<user config root>/state/detached-pre-checks``), never in the repository checkout::

    <root>/<pull request>/<key digest>/provenance.json   what was run, at which key
    <root>/<pull request>/<key digest>/process.json      the supervisor's identity
    <root>/<pull request>/<key digest>/result.json       written last, by the supervisor
    <root>/<pull request>/<key digest>/output.log        the steps' combined output
    <root>/<pull request>/<key digest>/clone        the clone, while the run lasts
    <root>/<pull request>/retired-<run id>/                   a record a refusal retired

One directory per key makes the start a claim: the starter prepares a staging
directory and renames it onto the key's directory, and a rename onto an existing
directory fails, so of two callers racing for one key exactly one starts a run and
the other reads it.

STATES, read from the record and the supervisor's liveness (``repo_test.liveness``):
``running`` (no result and the supervisor, or the starter before it is recorded, is
alive), ``complete`` (the steps passed), ``failed``, ``timed_out`` and
``interrupted`` (no result and the supervisor is gone). The supervisor removes the
clone when the run ends and writes the result after that, so a result means the
clone is gone. A failed, timed-out or interrupted record is reported once and
retired by that report, so the next call at the same key starts a fresh run, as an
in-call check re-runs on every attempt.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clagentic_loadout.artifact_store import StoreKind, refuse_untrusted, resolve_root
from clagentic_loadout.artifact_store import StoreError as ArtifactStoreError
from clagentic_loadout.merge.fetch_transport import MergeFetchAuth
from clagentic_loadout.merge.merge_result_clone import (
    create_merge_result_clone,
    remove_run_clone,
    run_clone_path,
)
from clagentic_loadout.merge.post_merge import (
    STEP_KEY_DETACHED_RECORDED,
    PostMergeConfigError,
    PostMergeLivenessError,
    PostMergeStepFailedError,
    PostMergeStepTimeoutError,
    run_post_merge_steps,
)
from clagentic_loadout.merge.pre_check_env import without_git_location
from clagentic_loadout.merge.repo_gate_runtime import (
    GATE_SOURCE_TRACKED_CONFIG,
    GATE_SOURCE_TRACKED_GATE,
    GATE_SOURCE_UNTRACKED_CONFIG,
    RepoGate,
)
from clagentic_loadout.process_tree import raise_on_termination
from clagentic_loadout.repo_test import liveness
from clagentic_loadout.repo_test.store import new_run_id
from clagentic_loadout.review.atomic_io import write_bytes_atomic, write_json_atomic
from clagentic_loadout.verdict_record.record import utc_timestamp

ROOT_ENV_VAR = "CLAGENTIC_LOADOUT_DETACHED_PRE_CHECKS_DIR"
CONFIG_SECTION = "merge"
CONFIG_KEY_ROOT = "detached_pre_checks_dir"

_STORE_KIND = StoreKind(
    label="detached pre_check records",
    env_var=ROOT_ENV_VAR,
    section=CONFIG_SECTION,
    key=CONFIG_KEY_ROOT,
    default_subdir="detached-pre-checks",
)

PROVENANCE_FILE = "provenance.json"
PROCESS_FILE = "process.json"
RESULT_FILE = "result.json"
LOG_FILE = "output.log"
JOB_FILE = "job.json"

STATE_RUNNING = "running"
STATE_COMPLETE = "complete"
STATE_FAILED = "failed"
STATE_TIMED_OUT = "timed_out"
STATE_INTERRUPTED = "interrupted"
_FAILURE_STATES = frozenset({STATE_FAILED, STATE_TIMED_OUT, STATE_INTERRUPTED})

OUTCOME_PASSED = "passed"
OUTCOME_PENDING = "pending"
OUTCOME_FAILED = "failed"

_SUPERVISOR_MODULE = "clagentic_loadout.merge.detached_pre_check"
_RETIRED_PREFIX = "retired-"
_STAGING_PREFIX = ".starting-"
_POLL_SECONDS = 0.2
_DIGEST_LENGTH = 32
_STDERR_EXCERPT = 400


class DetachedPreCheckError(Exception):
    """A recorded run could not be keyed, claimed, started or read. The message
    names the path or command and what was found."""


@dataclass(frozen=True)
class PreCheckKey:
    """What a record is valid for. Equal keys mean the same code, judged by the
    same declaration, at the same base."""

    base_sha: str
    head_sha: str
    gate_blob: str
    tree_sha: str

    def digest(self) -> str:
        text = "\n".join((self.base_sha, self.head_sha, self.gate_blob, self.tree_sha))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]

    def describe(self) -> str:
        return (
            f"base {self.base_sha} head {self.head_sha} "
            f"gate-blob {self.gate_blob} merge-tree {self.tree_sha}"
        )

    def as_dict(self) -> dict[str, str]:
        return {
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "gate_blob": self.gate_blob,
            "tree_sha": self.tree_sha,
        }


@dataclass(frozen=True)
class RunRecord:
    """One run as read back."""

    run_id: str
    key: PreCheckKey
    state: str
    problem: str
    path: Path
    started_at: str
    finished_at: str

    @property
    def log_path(self) -> Path:
        return self.path / LOG_FILE


@dataclass(frozen=True)
class Outcome:
    """What reading, and where needed starting, the record came to.

    *kind* is passed, pending or failed. *lines* are the messages to print, in
    order. *record* is the record the outcome is about (None when none exists)."""

    kind: str
    lines: tuple[str, ...]
    record: RunRecord | None


@dataclass(frozen=True)
class RunSpec:
    """Everything a run needs, as the in-call check has it."""

    root: Path
    pull_request: str
    key: PreCheckKey
    steps: Sequence[Mapping[str, Any]]
    git_tree: Path
    base_branch: str
    env: Mapping[str, str]
    fetch_auth: MergeFetchAuth | None
    sandbox: Sequence[str]
    temp_parent: str | None
    untrusted_roots: Sequence[Path] = ()


def detached_steps(steps: Sequence[Mapping[str, Any]]) -> list[dict]:
    """The steps declared `detached_recorded: true`, in declaration order."""
    return [dict(step) for step in steps if step.get(STEP_KEY_DETACHED_RECORDED) is True]


def inline_steps(steps: Sequence[Mapping[str, Any]]) -> list[dict]:
    """The steps that run inside the merge call, as every pre_check did before."""
    return [dict(step) for step in steps if step.get(STEP_KEY_DETACHED_RECORDED) is not True]


def records_root(
    env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None
) -> Path:
    """The record root. It is not created here."""
    return resolve_root(_STORE_KIND, env, config_root=config_root)


def _git_text(args: list[str], *, cwd: Path) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            errors="replace",
            cwd=str(cwd),
            env=without_git_location(os.environ),
        )
    except OSError as exc:
        raise DetachedPreCheckError(f"git {args[0]} could not run in {cwd}: {exc}") from exc
    if result.returncode != 0:
        raise DetachedPreCheckError(
            f"git {' '.join(args[:2])} failed (exit {result.returncode}) in {cwd}: "
            f"{(result.stderr or result.stdout).strip()[:_STDERR_EXCERPT]}"
        )
    return result.stdout.strip()


def gate_blob_id(git_tree: str | Path, base_sha: str, gate: RepoGate) -> str:
    """The id of the gate file the declaration was read from: its blob at *base_sha*
    for a tracked file, the blob id of the working-tree file (prefixed `untracked:`)
    for an untracked deployment file. Raises DetachedPreCheckError for a gate with
    no file behind it."""
    tree = Path(git_tree)
    if gate.source in (GATE_SOURCE_TRACKED_GATE, GATE_SOURCE_TRACKED_CONFIG) and gate.source_path:
        return _git_text(["rev-parse", "--verify", f"{base_sha}:{gate.source_path}"], cwd=tree)
    if gate.source == GATE_SOURCE_UNTRACKED_CONFIG and gate.source_path:
        return "untracked:" + _git_text(["hash-object", "--", gate.source_path], cwd=tree)
    raise DetachedPreCheckError(
        f"the gate's source is {gate.source!r}, so there is no gate file whose blob could key a "
        f"recorded pre_check"
    )


def _pull_request_dir(spec: RunSpec) -> Path:
    number = spec.pull_request.rpartition("#")[2]
    suffix = hashlib.sha256(spec.pull_request.encode("utf-8")).hexdigest()[:12]
    return spec.root / f"pr{number}-{suffix}"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _key_of(provenance: Mapping[str, Any]) -> PreCheckKey | None:
    raw = provenance.get("key")
    if not isinstance(raw, dict):
        return None
    values = [raw.get(name) for name in ("base_sha", "head_sha", "gate_blob", "tree_sha")]
    if not all(isinstance(value, str) and value for value in values):
        return None
    return PreCheckKey(*values)


_UNKNOWN_KEY = PreCheckKey("unknown", "unknown", "unknown", "unknown")


def read_record(directory: Path) -> RunRecord | None:
    """The record in *directory*, or None when it holds none. A record that cannot
    be read is `interrupted`: it can never complete, and a refusal retires it."""
    if not directory.is_dir() or directory.is_symlink():
        return None
    provenance = _read_json(directory / PROVENANCE_FILE)
    if provenance is None:
        return None
    run_id = str(provenance.get("run_id") or directory.name)
    key = _key_of(provenance)
    started = str(provenance.get("started_at") or "")
    if key is None:
        return RunRecord(
            run_id, _UNKNOWN_KEY, STATE_INTERRUPTED,
            f"{directory / PROVENANCE_FILE} cannot be read as a run record", directory, started, "",
        )
    for _ in range(2):
        result = _read_json(directory / RESULT_FILE)
        if result is not None:
            state = str(result.get("state") or STATE_FAILED)
            if state not in {STATE_COMPLETE, *_FAILURE_STATES}:
                state = STATE_FAILED
            return RunRecord(
                run_id, key, state, str(result.get("problem") or ""), directory, started,
                str(result.get("finished_at") or ""),
            )
        process = _read_json(directory / PROCESS_FILE)
        owner = process if process else provenance.get("owner")
        if isinstance(owner, dict) and liveness.is_alive(owner):
            return RunRecord(run_id, key, STATE_RUNNING, "", directory, started, "")
        # Gone with no result: look once more, in case it finished between the reads.
    return RunRecord(
        run_id, key, STATE_INTERRUPTED,
        "the run's supervisor is gone and left no result", directory, started, "",
    )


def _stale_records(pull_request_dir: Path, live: PreCheckKey) -> list[RunRecord]:
    if not pull_request_dir.is_dir():
        return []
    found: list[RunRecord] = []
    for entry in sorted(pull_request_dir.iterdir()):
        if entry.name.startswith((_RETIRED_PREFIX, _STAGING_PREFIX)) or entry.name == live.digest():
            continue
        record = read_record(entry)
        if record is not None:
            found.append(record)
    return found


def _retire(record: RunRecord) -> Path:
    """Move a finished record out of the key's slot so the next call starts afresh,
    removing a clone an interrupted run left. Returns where the record now is."""
    remove_run_clone(record.path)
    target = record.path.parent / f"{_RETIRED_PREFIX}{record.run_id}"
    try:
        os.rename(record.path, target)
    except FileNotFoundError:
        # Another call retired it first.
        return target
    except OSError as exc:
        raise DetachedPreCheckError(f"cannot retire the record {record.path}: {exc}") from exc
    return target


def _stale_line(stale: RunRecord, live: PreCheckKey) -> str:
    return (
        f"pre_check record {str(stale.path)!r} (run {stale.run_id}, {stale.state}) is stale and is "
        f"not counted: recorded key [{stale.key.describe()}], live key [{live.describe()}]"
    )


def _describe_run(record: RunRecord) -> str:
    return (
        f"run {record.run_id} key [{record.key.describe()}] record {str(record.path)!r} "
        f"log {str(record.log_path)!r}"
    )


def _start(spec: RunSpec, pull_request_dir: Path, live_dir: Path) -> tuple[RunRecord | None, bool]:
    """Claim the key and start its run. Returns the record and whether this call
    started it; (the winner's record, False) when another call claimed it first."""
    try:
        pull_request_dir.mkdir(parents=True, exist_ok=True)
    except (ArtifactStoreError, OSError) as exc:
        raise DetachedPreCheckError(f"cannot use the detached pre_check root {str(spec.root)!r}: {exc}") from exc
    run_id = f"{new_run_id()}-{secrets.token_hex(2)}"
    staging = pull_request_dir / f"{_STAGING_PREFIX}{run_id}"
    provenance: dict[str, Any] = {
        "run_id": run_id,
        "pull_request": spec.pull_request,
        "key": spec.key.as_dict(),
        "started_at": utc_timestamp(),
        "owner": liveness.capture_identity(os.getpid()),
        "steps": len(spec.steps),
    }
    try:
        staging.mkdir(mode=0o700)
        write_json_atomic(staging / PROVENANCE_FILE, provenance)
        os.rename(staging, live_dir)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        winner = read_record(live_dir)
        if winner is None:
            raise DetachedPreCheckError(
                f"cannot claim {str(live_dir)!r} for a recorded pre_check run: {exc}"
            ) from exc
        return winner, False
    try:
        create_merge_result_clone(
            spec.git_tree,
            spec.key.base_sha,
            spec.key.head_sha,
            destination=run_clone_path(live_dir),
            base_branch=spec.base_branch,
            env=spec.env,
            fetch_auth=spec.fetch_auth,
        )
    except BaseException:
        remove_run_clone(live_dir)
        shutil.rmtree(live_dir, ignore_errors=True)
        raise
    try:
        job = {
            "steps": [dict(step) for step in spec.steps],
            "env": dict(spec.env),
            "sandbox": list(spec.sandbox),
            "temp_parent": spec.temp_parent,
        }
        job_path = live_dir / JOB_FILE
        write_bytes_atomic(job_path, json.dumps(job).encode("utf-8"), mode=0o600)
        with open(live_dir / LOG_FILE, "ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", _SUPERVISOR_MODULE, str(job_path)],
                # The record directory is private to this user, so nothing planted in
                # a repository can be imported in place of the package.
                cwd=live_dir,
                env=dict(spec.env),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        write_json_atomic(live_dir / PROCESS_FILE, liveness.capture_identity(process.pid))
    except OSError as exc:
        remove_run_clone(live_dir)
        shutil.rmtree(live_dir, ignore_errors=True)
        raise DetachedPreCheckError(
            f"cannot start the recorded pre_check run {run_id} in {str(live_dir)!r}: {exc}"
        ) from exc
    return read_record(live_dir), True


def _wait(record: RunRecord, wait_seconds: float) -> RunRecord:
    """Re-read *record* until it is no longer running or *wait_seconds* pass."""
    deadline = time.monotonic() + wait_seconds
    while record.state == STATE_RUNNING:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_POLL_SECONDS, remaining))
        record = read_record(record.path) or record
    return record


def evaluate(
    spec: RunSpec, *, report_only: bool = False, wait_seconds: float = 0.0
) -> Outcome:
    """Read the record at the live key and act on it.

    No record: start a run (nothing under *report_only*), and report it pending. A
    record at another key is reported stale and not counted. Running: pending, after
    waiting up to *wait_seconds* for it to end. Complete: passed. Failed, timed out
    or interrupted: failed, and the record is retired unless *report_only*.

    Raises:
        DetachedPreCheckError: the run could not be claimed, started or retired.
        MergeResultCloneError, MergeFetchDeniedError: as `merge_result_clone`.
    """
    # Before any record is read or retired: a root inside an untrusted path could
    # hold a planted result that would count as a pass.
    try:
        refuse_untrusted(spec.root, spec.untrusted_roots, _STORE_KIND)
    except ArtifactStoreError as exc:
        raise DetachedPreCheckError(f"cannot use the detached pre_check root {str(spec.root)!r}: {exc}") from exc
    pull_request_dir = _pull_request_dir(spec)
    live_dir = pull_request_dir / spec.key.digest()
    lines: list[str] = []
    record = read_record(live_dir)
    if record is None:
        stale = _stale_records(pull_request_dir, spec.key)
        lines.extend(_stale_line(old, spec.key) for old in stale)
        if report_only:
            lines.append(
                f"pre_check pending: no run exists at the live key [{spec.key.describe()}]; "
                f"--report-only starts none"
            )
            return Outcome(OUTCOME_PENDING, tuple(lines), None)
        for old in stale:
            if old.state != STATE_RUNNING:
                _retire(old)
        record, started_here = _start(spec, pull_request_dir, live_dir)
        if record is None:
            raise DetachedPreCheckError(f"the run started in {str(live_dir)!r} left no readable record")
        if started_here:
            lines.append(f"pre_check run started: {_describe_run(record)}")
    if report_only:
        # A report never waits: it reads the record as it is.
        wait_seconds = 0.0
    record = _wait(record, wait_seconds)
    if record.state == STATE_COMPLETE:
        lines.append(f"pre_check passed: {_describe_run(record)}")
        return Outcome(OUTCOME_PASSED, tuple(lines), record)
    if record.state == STATE_RUNNING:
        lines.append(
            f"pre_check pending: {_describe_run(record)}; run loadout-merge again once it ends "
            f"(or pass --wait-pre-check <seconds> to wait for it here)"
        )
        return Outcome(OUTCOME_PENDING, tuple(lines), record)
    detail = f" ({record.problem})" if record.problem else ""
    where = f"record {str(record.path)!r}"
    log_path = record.log_path
    if not report_only:
        retired = _retire(record)
        where += f", retired to {str(retired)!r}"
        # The record directory has moved, so the log is where it was moved to.
        log_path = retired / LOG_FILE
    lines.append(
        f"pre_check {record.state}{detail}: run {record.run_id} key [{record.key.describe()}] "
        f"{where}, log {str(log_path)!r}"
    )
    return Outcome(OUTCOME_FAILED, tuple(lines), record)


def main(argv: list[str] | None = None) -> int:
    """The supervisor: run one job's steps in its clone and record the result."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("detached_pre_check: expects one job file argument", file=sys.stderr)
        return 2
    job_path = Path(args[0])
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"detached_pre_check: cannot read the job {str(job_path)!r}: {exc}", file=sys.stderr)
        return 2
    # The job file sits in the run directory, so the directory is derived from where
    # the file is, and the clone from the directory: nothing read from the job names
    # what is deleted. The job carries the scrubbed environment; it is not kept once read.
    run_dir = job_path.resolve().parent
    job_path.unlink(missing_ok=True)
    started_at = utc_timestamp()
    write_json_atomic(run_dir / PROCESS_FILE, liveness.capture_identity(os.getpid()))
    # Non-passing until the steps return: any exception not named below (a TypeError,
    # a KeyError on the job, KeyboardInterrupt) leaves this state, so the record can
    # never read as a pass the steps did not earn.
    state, problem = STATE_FAILED, "the supervisor ended before the steps returned"
    try:
        try:
            with raise_on_termination():
                run_post_merge_steps(
                    job["steps"],
                    run_clone_path(run_dir),
                    base_env=job["env"],
                    argv_prefix=tuple(job["sandbox"]),
                    temp_parent=job["temp_parent"],
                )
            state, problem = STATE_COMPLETE, ""
        except PostMergeStepTimeoutError as exc:
            state, problem = STATE_TIMED_OUT, str(exc)
        except (PostMergeStepFailedError, PostMergeLivenessError, PostMergeConfigError) as exc:
            state, problem = STATE_FAILED, str(exc)
        except (OSError, ValueError) as exc:
            state, problem = STATE_FAILED, f"the steps could not be run: {exc}"
        except SystemExit:
            state, problem = STATE_INTERRUPTED, "the supervisor was terminated"
            raise
    finally:
        # The clone goes before the result is written, so a result means it is gone.
        remove_run_clone(run_dir)
        write_json_atomic(
            run_dir / RESULT_FILE,
            {
                "state": state,
                "problem": problem,
                "started_at": started_at,
                "finished_at": utc_timestamp(),
            },
        )
    return 0


__all__ = [
    "OUTCOME_FAILED",
    "OUTCOME_PASSED",
    "OUTCOME_PENDING",
    "DetachedPreCheckError",
    "Outcome",
    "PreCheckKey",
    "RunRecord",
    "RunSpec",
    "detached_steps",
    "evaluate",
    "gate_blob_id",
    "inline_steps",
    "read_record",
    "records_root",
]


if __name__ == "__main__":
    sys.exit(main())
