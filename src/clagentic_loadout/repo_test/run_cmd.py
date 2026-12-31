"""repo_test.run_cmd — ``clagentic-loadout test run``.

Runs the command the repository's profile declares for the requested mode,
records the run under the reports root, and returns the verb's exit code with the
JSON summary to print. Nothing here prints or exits; verb.py does.
"""

from __future__ import annotations

import contextlib
import os
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clagentic_loadout import scratch_sweep
from clagentic_loadout.child_sandbox import (
    OutputDir,
    OutputRejected,
    SandboxUnavailable,
    build_child_env,
    close_args,
    launcher_env,
    parse_env_override,
    require_available,
    sandboxed_argv,
    spawn_fds,
)
from clagentic_loadout.repo_test import exits, liveness, locks, provenance, store
from clagentic_loadout.repo_test.config_env import ConfigEnvError, variables_for_run
from clagentic_loadout.repo_test.go_test_json import GoStreamError, parse_go_stream
from clagentic_loadout.repo_test.junit import ID_SCHEME, JunitError, JunitSummary, parse_junit
from clagentic_loadout.repo_test.repo_match import SHA_ARG_RE, repo_label, repo_matches
from clagentic_loadout.repo_test.report_scratch import (
    REFUSED,
    ReportUntrusted,
    collect_report,
    scratch_in,
)
from clagentic_loadout.repo_test.runner import CommandOutcome, describe_exit, log_tail, run_command
from clagentic_loadout.repo_test.spec import (
    BASE_PLACEHOLDER,
    JUNIT_PLACEHOLDER,
    MODE_FILES,
    MODE_FULL,
    MODE_IMPACTED,
    MODE_TIER,
    REPORT_GO_TEST_JSON,
    REPORT_JUNIT,
    TIER_NAME_RE,
    TIMEOUT_FROM_DEFAULT,
    DeclaredTests,
    EffectiveTimeout,
    resolve_timeout,
)
from clagentic_loadout.review.atomic_io import write_json_atomic
from clagentic_loadout.review.policy_source import (
    PROFILE_INVALID,
    PROFILE_MISSING,
    PROFILE_OK,
    PROFILE_PATH,
    read_repo_profile,
)
from clagentic_loadout.review.profile_verb import WorkingTreeReader
from clagentic_loadout.workfile.sweep import clear_ended

SCHEMA_VERSION = 1
_FAILURE_LOG_LINES = 40


class RunRefused(Exception):
    """The run was refused, before it started or, when its result cannot be recorded,
    after it finished. Carries the verb's exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RunOutcome:
    exit_code: int
    summary: dict[str, Any]
    failure_log_tail: str


def load_declared_tests(root: Path) -> DeclaredTests:
    """The ``test`` block of the profile in the working tree at *root*."""
    reader = WorkingTreeReader(root)
    profile, state, problem = read_repo_profile(reader, "working tree", set(reader.list_paths("")))
    if state == PROFILE_MISSING:
        raise RunRefused(
            f"{str(root)!r} has no repo profile at {PROFILE_PATH}; add one with a `test` block "
            "(see `loadout-profile init`)",
            exits.EXIT_PROFILE,
        )
    if state != PROFILE_OK or profile is None:
        detail = problem if state == PROFILE_INVALID else state
        raise RunRefused(f"the repo profile at {PROFILE_PATH} in {str(root)!r} is invalid: {detail}", exits.EXIT_PROFILE)
    if profile.test is None:
        raise RunRefused(
            f"the repo profile at {PROFILE_PATH} in {str(root)!r} declares no `test` block", exits.EXIT_NOT_DECLARED
        )
    return profile.test


def _resolve_files(root: Path, paths: Sequence[str]) -> list[str]:
    resolved_root = root.resolve()
    out: list[str] = []
    for raw in paths:
        if raw.startswith("-"):
            raise RunRefused(f"file argument {raw!r} looks like an option, not a path", exits.EXIT_USAGE)
        target = (root / raw).resolve()
        if not target.is_file():
            raise RunRefused(f"file {raw!r} is not a file under {str(resolved_root)!r}", exits.EXIT_USAGE)
        try:
            out.append(target.relative_to(resolved_root).as_posix())
        except ValueError:
            raise RunRefused(
                f"file {raw!r} resolves to {str(target)!r}, outside {str(resolved_root)!r}",
                exits.EXIT_USAGE,
            ) from None
    return out


def _result_counts(summary: JunitSummary | None) -> dict[str, int]:
    if summary is None:
        return {"collected": 0, "passed": 0, "failed": 0, "skipped": 0}
    return {
        "collected": summary.collected,
        "passed": summary.passed,
        "failed": summary.failed,
        "skipped": summary.skipped,
    }


def check_expectation(recorded: Mapping[str, Any], expect_repo: str | None, expect_head: str | None) -> None:
    """Refuse when the provenance *recorded* for the tree about to be tested is not
    the repository or commit the caller expected. Runs before anything is created."""
    if expect_head is not None and SHA_ARG_RE.match(expect_head) is None:
        raise RunRefused(
            f"--expect-head must be 7 to 40 hex characters (a full SHA or an unambiguous prefix), got {expect_head!r}",
            exits.EXIT_USAGE,
        )
    repo = recorded.get("repo")
    repo = repo if isinstance(repo, dict) else {}
    if expect_repo is not None and not repo_matches(repo, expect_repo):
        raise RunRefused(
            f"expected repository {expect_repo!r} but this run would test {repo_label(repo)}; "
            "nothing was run or recorded",
            exits.EXIT_REPO_MISMATCH,
        )
    if expect_head is not None:
        head = recorded.get("head_sha")
        if not isinstance(head, str):
            raise RunRefused(
                f"expected head {expect_head!r} but the head of {repo_label(repo)} is unknown "
                "(not a git work tree, or git could not read it); nothing was run or recorded",
                exits.EXIT_REPO_MISMATCH,
            )
        if not head.startswith(expect_head.lower()):
            raise RunRefused(
                f"expected head {expect_head!r} but {repo_label(repo)} is at {head}; "
                "nothing was run or recorded",
                exits.EXIT_REPO_MISMATCH,
            )


@dataclass(frozen=True)
class PreparedRun:
    """A validated run whose directory and provenance are recorded and whose
    command has not started."""

    run_id: str
    run_dir: Path
    root: Path
    mode: str
    tier: str | None
    template: tuple[str, ...]
    files: tuple[str, ...]
    base_sha: str | None
    timeout_seconds: float | None
    recorded: Mapping[str, Any]
    prepare: tuple[str, ...] | None = None
    report_format: str = REPORT_JUNIT
    # Where timeout_seconds came from (spec.TIMEOUT_FROM_*), for the timed-out problem text.
    timeout_source: str = TIMEOUT_FROM_DEFAULT
    # The repository declared that its commands need the network (test.network).
    network: bool = False
    # Toolchain cache variables the repository declared (test.cache_env), by name.
    cache_env: tuple[str, ...] = ()
    # Caller variables kept under the allow list when network is declared (test.env_passthrough).
    env_passthrough: tuple[str, ...] = ()
    # Repo-relative inputs whose digest lets a repeat prepare be skipped (test.prepare_when).
    prepare_when: tuple[str, ...] = ()
    # Host slots a full run waits for; 0 when the run takes none (not a full run, or unbounded).
    host_slots: int = 0
    # How long the run may wait for its locks, apart from timeout_seconds; None waits
    # without bound. lock_wait_source says where it came from (environment, config, default).
    lock_wait_seconds: float | None = None
    lock_wait_source: str = "default"
    # The repository's name as a waiter sees it in this run's holder record.
    repo_name: str = ""
    # The head the caller expects the checkout to still be at once the run has its locks.
    expect_head: str | None = None
    # --isolated-home, and the variables of --env and of the user config key test.env.
    # The records carry the names, never the values.
    isolated_home: bool = False
    env_overrides: tuple[tuple[str, str], ...] = ()
    # The names in env_overrides that came from the user config (test.env).
    env_from_config: tuple[str, ...] = ()


def _checked_env_overrides(overrides: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    """*overrides* validated the way the verb's option is, so a caller of the API is
    held to the same reserved names. Raises RunRefused (usage), never echoing a value."""
    checked: list[tuple[str, str]] = []
    for name, value in (overrides or {}).items():
        try:
            checked.append(parse_env_override(f"{name}={value}"))
        except ValueError as exc:
            raise RunRefused(str(exc), exits.EXIT_USAGE) from exc
    return tuple(checked)


def prepare_run(
    *,
    mode: str,
    paths: Sequence[str],
    repo_root: str | Path,
    base: str | None,
    timeout_seconds: float | None,
    env: Mapping[str, str] | None = None,
    tier: str | None = None,
    expect_repo: str | None = None,
    expect_head: str | None = None,
    config_root: str | Path | None = None,
    isolated_home: bool = False,
    env_overrides: Mapping[str, str] | None = None,
) -> PreparedRun:
    """Every check that happens before a run starts, then the run's directory and
    provenance. Raises RunRefused (usage, profile, expectation mismatch, a host that
    cannot build the sandbox, store setup)."""
    overrides = _checked_env_overrides(env_overrides)
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise RunRefused(f"repo root {str(repo_root)!r} (resolved {str(root)!r}) is not a directory", exits.EXIT_USAGE)
    if (mode == MODE_TIER) != (tier is not None):
        raise RunRefused("`tier` needs a tier name, and no other mode takes one", exits.EXIT_USAGE)
    if tier is not None and TIER_NAME_RE.match(tier) is None:
        raise RunRefused(
            f"tier name {tier!r} is not valid: use a lowercase letter, then lowercase letters, "
            "digits, '-' or '_', at most 32 characters",
            exits.EXIT_USAGE,
        )
    if (mode == MODE_FILES) == (not paths):
        raise RunRefused(
            "`files` needs at least one path" if mode == MODE_FILES else f"`{mode}` takes no file paths",
            exits.EXIT_USAGE,
        )

    declared = load_declared_tests(root)
    if tier is not None:
        template = declared.tier_argv(tier)
        key_path = f"test.tiers.{tier}"
    else:
        template = declared.argv_for(mode)
        key_path = f"test.{mode}"
    if template is None:
        raise RunRefused(
            f"the repo profile in {str(root)!r} does not declare {key_path}; add it to run `{mode}`"
            + (f" {tier}" if tier is not None else ""),
            exits.EXIT_NOT_DECLARED,
        )

    base_ref = base if base is not None else (declared.base if mode == MODE_IMPACTED else None)
    base_sha: str | None = None
    if mode == MODE_IMPACTED and base_ref is None:
        raise RunRefused(
            f"`impacted` needs a base revision: pass --base, or set test.base in the profile in {str(root)!r}",
            exits.EXIT_NOT_DECLARED,
        )
    if base_ref is not None:
        base_sha = provenance.resolve_commit(root, base_ref)
        if base_sha is None:
            raise RunRefused(
                f"base revision {base_ref!r} does not name a commit in {str(root)!r}", exits.EXIT_USAGE
            )
    files = _resolve_files(root, paths) if mode == MODE_FILES else []
    host_slots = 0
    if mode == MODE_FULL:
        try:
            host_slots, _ = locks.host_limit(env, config_root=config_root)
        except locks.SlotLimitError as exc:
            raise RunRefused(str(exc), exits.EXIT_USAGE) from exc
    try:
        lock_wait, lock_wait_source = locks.lock_wait_budget(env, config_root=config_root)
    except locks.LockWaitBudgetError as exc:
        raise RunRefused(str(exc), exits.EXIT_USAGE) from exc

    timeout = resolve_timeout(timeout_seconds, declared.timeout_seconds)
    recorded = {
        **provenance.collect(root, base_sha),
        "timeout": timeout.as_record(),
        "isolated_home": isolated_home,
    }
    recorded_repo = recorded.get("repo")
    try:
        configured = variables_for_run(
            recorded_repo if isinstance(recorded_repo, dict) else {}, mode, tier, config_root=config_root
        )
    except ConfigEnvError as exc:
        raise RunRefused(str(exc), exits.EXIT_USAGE) from exc
    # --env wins by name; from here on a variable of the config goes the way of an --env one.
    given = dict(overrides)
    from_config = {name: value for name, value in configured.items() if name not in given}
    overrides = (*overrides, *from_config.items())
    recorded["env_overrides"] = [name for name, _ in overrides]
    recorded["env_from_config"] = list(from_config)
    repo_name = (recorded_repo.get("name") if isinstance(recorded_repo, dict) else None) or root.name
    check_expectation(recorded, expect_repo, expect_head)
    try:
        # Before the run directory exists, so a host without the sandbox leaves no record.
        require_available(config_root, network=bool(declared.network))
    except SandboxUnavailable as exc:
        raise RunRefused(str(exc), exits.EXIT_UNRUNNABLE) from exc

    reports = store.reports_root(env)
    try:
        run_id, run_dir = store.create_run_dir(reports)
    except OSError as exc:
        raise RunRefused(f"cannot record run under {str(reports)!r}: {exc}", exits.EXIT_STORE_WRITE) from exc
    try:
        write_json_atomic(run_dir / store.PROVENANCE_FILE, recorded)
    except OSError as exc:
        raise RunRefused(f"cannot record run {run_id} under {str(reports)!r}: {exc}", exits.EXIT_STORE_WRITE) from exc
    return PreparedRun(
        run_id=run_id,
        run_dir=run_dir,
        root=root,
        mode=mode,
        tier=tier,
        template=tuple(template),
        files=tuple(files),
        base_sha=base_sha,
        timeout_seconds=timeout.seconds,
        recorded=recorded,
        prepare=declared.prepare,
        report_format=declared.format,
        timeout_source=timeout.source,
        network=bool(declared.network),
        cache_env=declared.cache_env,
        env_passthrough=declared.env_passthrough,
        prepare_when=declared.prepare_when,
        host_slots=host_slots,
        lock_wait_seconds=lock_wait,
        lock_wait_source=lock_wait_source,
        repo_name=str(repo_name),
        expect_head=expect_head,
        isolated_home=isolated_home,
        env_overrides=overrides,
        env_from_config=tuple(from_config),
    )


def _checkout_problem(prepared: PreparedRun) -> str | None:
    """Why the checkout of a run that has just taken its locks is no longer the one it
    was prepared against, or None when it is unchanged. The wait for a lock can be long,
    and a checkout can be removed or moved on meanwhile."""
    root = prepared.root
    if not root.is_dir():
        return f"the checkout {str(root)!r} no longer exists; the tests were not run"
    if prepared.expect_head is None:
        return None
    found = provenance.current_head(root)
    if found is None or not found.startswith(prepared.expect_head.lower()):
        return (
            f"expected head {prepared.expect_head!r} but the checkout {str(root)!r} is now at "
            f"{found or 'an unreadable head'}; the tests were not run"
        )
    return None


def _tree_change(prepared: PreparedRun, when: str) -> str | None:
    """Why the tree of a run prepared clean is no longer the one it was prepared
    against, seen *when*, or None. The tests run in the live checkout, so a change
    there is part of what they measured. A state that cannot be read is not clean, and
    neither is one a detached supervisor was not given; a run prepared dirty, or with an
    unreadable state, is left as recorded."""
    if "dirty" not in prepared.recorded:
        return f"the tree is not known to be clean: the state recorded at the start is not known, seen {when}"
    if prepared.recorded["dirty"] is not False:
        return None
    wanted = prepared.recorded.get("head_sha")
    head, dirty = provenance.tree_state(prepared.root)
    if head != wanted:
        what = f"HEAD moved from {wanted} to {head or 'an unreadable head'}"
    elif dirty is None:
        what = "the tree state cannot be read"
    elif dirty:
        what = "the checkout has uncommitted changes"
    else:
        return None
    return f"the tree is not the one the run was prepared against: {what}, seen {when}"


def _lock_wait_problem(exc: locks.LockWaitTimeout, prepared: PreparedRun, total_waited: float) -> str:
    """The problem text of a run whose wait for a lock passed the lock wait budget;
    *total_waited* counts every lock it waited on, as the budget is shared."""
    sources = {
        "environment": f"the {locks.LOCK_WAIT_ENV_VAR} environment variable",
        "config": f"the test.{locks.CONFIG_KEY_LOCK_WAIT} key of the user config",
    }
    where = sources.get(prepared.lock_wait_source, prepared.lock_wait_source)
    return (
        f"the tests were not run: the wait for the {exc.scope} lock passed the lock wait budget of "
        f"{prepared.lock_wait_seconds:g} seconds from {where}, after waiting {total_waited:.1f} seconds"
    )


def _prepare_problem(prepare: Sequence[str], outcome: CommandOutcome) -> str | None:
    """Why the prepare step failed, naming it, or None when it exited 0."""
    if outcome.problem is not None:
        return f"the prepare step failed, the tests were not run: {outcome.problem}"
    if outcome.exit_code != 0:
        return (
            f"the prepare step {prepare[0]!r} {describe_exit(outcome.exit_code or 0)}; "
            "the tests were not run"
        )
    return None


def _timed_out_problem(what: str, prepared: PreparedRun) -> str:
    """The problem text of a run that passed its timeout, naming the limit and its source."""
    source = EffectiveTimeout(prepared.timeout_seconds or 0, prepared.timeout_source).source_text
    return f"{what} timed out after {prepared.timeout_seconds:g} seconds, the limit from {source}"


def _ended_early_problem(exc: BaseException) -> str:
    """The problem text of a run whose process was ended before it could finish."""
    code = exc.code if isinstance(exc, SystemExit) else None
    if isinstance(code, int) and code > 128:
        try:
            return f"the run was ended by signal {code - 128} ({signal.Signals(code - 128).name}) before it finished"
        except ValueError:
            return f"the run was ended by signal {code - 128} before it finished"
    return f"the run ended early ({type(exc).__name__}) before it finished"


def record_process(
    prepared: PreparedRun, pid: int, detach_scope: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Record *pid* as the process of the run in its provenance: pid, start ticks and
    boot id, so a reader can tell the run still going from one whose process died
    (see ``store.load_run``), and where it lives (parent pid, cgroup) so a run that
    dies uncatchably can be traced. A detached run records its supervisor, a foreground
    run its own process. *detach_scope* is what the opt-in placement did, recorded only
    when the setting was on. Returns what was recorded. Raises RunRefused when it cannot
    be written."""
    process = {
        **liveness.capture_identity(pid),
        **liveness.capture_placement(pid),
        "mode": prepared.mode,
        "tier": prepared.tier,
        "command": [*prepared.template, *prepared.files],
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    if detach_scope is not None:
        process["detach_scope"] = dict(detach_scope)
    try:
        write_json_atomic(
            prepared.run_dir / store.PROVENANCE_FILE, {**prepared.recorded, store.PROCESS_KEY: process}
        )
    except OSError as exc:
        raise RunRefused(
            f"cannot record run {prepared.run_id} under {str(prepared.run_dir.parent)!r}: {exc}",
            exits.EXIT_STORE_WRITE,
        ) from exc
    return process


def unrunnable_run(prepared: PreparedRun, started: datetime, problem: str, swept: str | None = None) -> RunRefused:
    """End a prepared run whose sandbox could not be built, after its directory
    exists: the record says unrunnable with the reason (a gate never accepts it) and
    the command never ran. Returns the refusal to raise."""
    with contextlib.suppress(OSError, store.StoreError):
        store.record_end(
            prepared.run_dir,
            prepared.run_id,
            {
                "mode": prepared.mode,
                "tier": prepared.tier,
                "command": [*prepared.template, *prepared.files],
                "started_at": started.isoformat(),
            },
            store.STATE_UNRUNNABLE,
            problem,
            **({} if swept is None else {"scratch_sweep": swept}),
        )
    return RunRefused(problem, exits.EXIT_UNRUNNABLE)


def command_recorder(run_dir: Path) -> Callable[[int], None]:
    """A callback that records each command a run starts in ``command-process.json``,
    so ``test stop`` can reach the command's own session and ``test report`` can name its
    pid and liveness. Foreground and detached runs both pass it to ``finish_run``. A
    failed write raises OSError, which ``finish_run`` keeps going past and names in the
    run's result (``record_problems``): without the record stop exits 78 rather than
    guessing at the command."""

    def record(pid: int) -> None:
        write_json_atomic(run_dir / store.COMMAND_FILE, liveness.capture_identity(pid))

    return record


def finish_run(
    prepared: PreparedRun,
    on_start: Callable[[str, Mapping[str, Any]], None] | None = None,
    on_command: Callable[[int], None] | None = None,
    config_root: str | Path | None = None,
) -> RunOutcome:
    """Run the command of a prepared run and record its result. *on_start* is called
    with the run id and its provenance just before the command starts; *on_command*
    with the pid of each command (prepare step or tests) as it starts. The command
    runs inside the sandbox of ``child_sandbox``; the prepare step runs as the caller,
    outside it. The report is read from the command's output directory by this code,
    after the command has ended. Raises
    RunRefused when the sandbox, the output directory or the result cannot be
    recorded; the caller still reports the run as finished in that case."""
    run_id, run_dir, root = prepared.run_id, prepared.run_dir, prepared.root
    mode, tier, template, files = prepared.mode, prepared.tier, list(prepared.template), list(prepared.files)
    recorded, timeout_seconds = prepared.recorded, prepared.timeout_seconds
    junit_path = run_dir / store.JUNIT_FILE
    log_path = run_dir / store.LOG_FILE
    go_stream = prepared.report_format == REPORT_GO_TEST_JSON
    stream_path = run_dir / store.STREAM_FILE
    started = datetime.now(timezone.utc)
    # Before the command and outside its timeout; the sweep has a bound of its own.
    swept = scratch_sweep.sweep()
    clear_ended()
    try:
        out = OutputDir.create(config_root)
    except SandboxUnavailable as exc:
        raise unrunnable_run(prepared, started, str(exc), swept) from exc
    # The writable directory is bound at its own host path, so the report path
    # handed to the command is the same inside and outside the sandbox.
    # Best effort: without this record an interrupted read leaves the directory alone.
    with contextlib.suppress(OSError):
        write_json_atomic(run_dir / store.SCRATCH_FILE, {"path": str(out.work)})
    scratch = scratch_in(out.work)
    argv = [
        part.replace(JUNIT_PLACEHOLDER, str(scratch.junit_path)).replace(BASE_PLACEHOLDER, prepared.base_sha or "")
        for part in template
    ] + files
    # With the network on, test code a PR can change could send an inherited secret out,
    # so the children get the allow list plus the declared names; with it off they keep
    # the caller's environment, as before.
    child_env = build_child_env(os.environ, prepared.env_passthrough) if prepared.network else None
    try:
        bounded_argv = sandboxed_argv(
            argv,
            cwd=root,
            out=out,
            network=prepared.network,
            config_root=config_root,
            child_env=child_env,
            cache_env=prepared.cache_env,
            env_overrides=dict(prepared.env_overrides),
            isolated_home=prepared.isolated_home,
        )
    except SandboxUnavailable as exc:
        out.remove()
        raise unrunnable_run(prepared, started, str(exc), swept) from exc
    if on_start is not None:
        on_start(run_id, recorded)
    junit: JunitSummary | None = None
    report_verification: dict[str, Any] | None = None
    cleanup_problem: str | None = None
    prepare_record: dict[str, Any] | None = None
    # True when the tests never ran: the prepare step failed or a lock was not obtained.
    prepare_failed = False
    timed_out = False
    # Set when the wait for a lock passed the lock wait budget: the run never started.
    lock_wait_expired: dict[str, Any] | None = None
    # Set when the checkout was gone or moved by the time the locks were taken.
    checkout_changed = False
    # The first sight of a tree that is no longer the prepared one; it stays.
    tree_change: str | None = None
    waited_seconds = 0.0
    host_waited_seconds = 0.0
    held = locks.Held()
    reports = run_dir.parent
    outcome = CommandOutcome(None, None)
    # Writes that make the run observable are best effort; what fails is named in the result.
    record_problems: list[str] = []
    queued_since = datetime.now(timezone.utc).isoformat()
    holder = {
        "run_id": run_id,
        **liveness.capture_identity(os.getpid()),
        "repo": prepared.repo_name,
        "root": str(root),
        "started_at": started.isoformat(),
    }

    def note_problem(problem: str | None) -> None:
        if problem is not None and problem not in record_problems:
            record_problems.append(problem)

    def on_wait(scope: str, holders: list[dict[str, str]], ahead: list[str] | None) -> None:
        note_problem(
            store.write_wait(
                run_dir,
                store.PHASE_QUEUED,
                scope=scope,
                waiting_on=[item["run_id"] for item in holders] or None,
                since=queued_since,
                holders=holders or None,
                queue_ahead=ahead,
            )
        )

    def on_spawn(pid: int) -> None:
        if on_command is None:
            return
        try:
            on_command(pid)
        except OSError as exc:
            note_problem(f"cannot record the command process {pid} of the run: {exc}")

    try:
        problem = None
        # The wait has a budget of its own, shared by the host slot and the checkout
        # lock; the run's timeout starts counting when its prepare step or command does.
        wait_started = time.monotonic()
        deadline = (
            None if prepared.lock_wait_seconds is None else wait_started + prepared.lock_wait_seconds
        )
        try:
            if prepared.host_slots:
                host_waited_seconds = locks.acquire_host_slot(
                    held, reports, prepared.host_slots, deadline, holder=holder, on_wait=on_wait
                )
            waited_seconds = locks.acquire_checkout(held, reports, root, deadline, holder=holder, on_wait=on_wait)
        except locks.LockWaitTimeout as exc:
            prepare_failed = True
            if exc.scope == "host":
                host_waited_seconds = exc.waited
            else:
                waited_seconds = exc.waited
            # Measured as the budget is: the two waits leave out the time between them.
            total_waited = time.monotonic() - wait_started
            lock_wait_expired = {
                "scope": exc.scope,
                "waited_seconds": round(total_waited, 3),
                "host_waited_seconds": round(host_waited_seconds, 3),
                "checkout_waited_seconds": round(waited_seconds, 3),
                "budget_seconds": prepared.lock_wait_seconds,
                "holders": exc.holders,
            }
            problem = _lock_wait_problem(exc, prepared, total_waited)
        except locks.LockError as exc:
            prepare_failed = True
            problem = f"{exc}; the tests were not run"
        if not prepare_failed:
            checkout_problem = _checkout_problem(prepared)
            if checkout_problem is not None:
                prepare_failed = True
                checkout_changed = True
                problem = checkout_problem
            else:
                tree_change = _tree_change(prepared, "after the locks were taken")
        if not prepare_failed:
            # Before any spawn, so a reader never sees "not started" while a command may exist.
            starting_problem = store.write_wait(run_dir, store.PHASE_STARTING)
            note_problem(starting_problem)
            if starting_problem is not None and os.path.lexists(run_dir / store.WAIT_FILE):
                # write_wait could not remove the stale record either: it may still say
                # queued, and a reader would take a spawned command for none. Spawn nothing.
                prepare_failed = True
                problem = f"{starting_problem}, and the stale wait record could not be removed; the tests were not run"
        if not prepare_failed and prepared.prepare:
            current = (
                locks.inputs_digest(root, prepared.prepare_when, prepared.prepare)
                if prepared.prepare_when
                else None
            )
            skip = locks.skip_reason(reports, root, current) if prepared.prepare_when else None
            if skip is not None:
                prepare_record = {"command": list(prepared.prepare), "skipped": True, "reason": skip}
            else:
                record_problem = None
                if prepared.prepare_when:
                    # Forgotten until this prepare succeeds, so an interrupted one is never trusted.
                    record_problem = locks.record_prepared(reports, root, None)
                # Outside the sandbox on purpose: a prepare step installs into the checkout
                # and the caller's home and may need the network, which the sandbox removes.
                prepare_outcome = run_command(
                    list(prepared.prepare),
                    root,
                    run_dir / store.PREPARE_LOG_FILE,
                    timeout_seconds,
                    on_spawn=on_spawn,
                    watch_uids=False,
                )
                prepare_record = {"command": list(prepared.prepare), "exit_code": prepare_outcome.exit_code}
                problem = _prepare_problem(prepared.prepare, prepare_outcome)
                prepare_failed = problem is not None
                if prepare_outcome.timed_out:
                    timed_out = True
                    problem = f"{_timed_out_problem('the prepare step', prepared)}; the tests were not run"
                if prepared.prepare_when and not prepare_failed:
                    locks.record_prepared(reports, root, current)
                elif prepared.prepare_when:
                    # A failed prepare must leave no digest that a later run could skip on.
                    record_problem = locks.record_prepared(reports, root, None) or record_problem
                if record_problem is not None:
                    prepare_record["record_problem"] = record_problem
        if not prepare_failed:
            try:
                outcome = run_command(
                    bounded_argv,
                    root,
                    log_path,
                    timeout_seconds,
                    stdout_path=stream_path if go_stream else None,
                    on_spawn=on_spawn,
                    env=launcher_env(bounded_argv),
                    pass_fds=spawn_fds(bounded_argv),
                    # A go stream is the runner's own capture: there is no report
                    # file whose owner is checked.
                    watch_uids=not go_stream,
                    report_path=None if go_stream else scratch.junit_path,
                )
                # Under the checkout lock still, so another run's prepare step is not seen.
                tree_change = tree_change or _tree_change(prepared, "after the command ended")
            finally:
                held.release()
                close_args(bounded_argv)
            # The command has ended: a reader that finds its record not alive then sees a
            # run that is finishing, not one that is about to spawn.
            note_problem(store.write_wait(run_dir, store.PHASE_FINISHING))
            problem = outcome.problem
            if outcome.timed_out:
                timed_out = True
                problem = _timed_out_problem("the command", prepared)
        if not prepare_failed and problem is None and go_stream:
            # The stream is the runner's own capture of the command's standard
            # output, so there is no report file whose owner has to be verified.
            try:
                junit = parse_go_stream(stream_path)
            except GoStreamError as exc:
                problem = f"{exc} (the command {describe_exit(outcome.exit_code)})"
        elif not prepare_failed and problem is None:
            # The caller's own ids are always the command's: a command that keeps
            # them never switched user.
            allowed = outcome.process_uids | {os.getuid(), os.geteuid()}
            try:
                out.verify()
                report_verification = collect_report(scratch, junit_path, allowed)
                junit = parse_junit(junit_path)
            except OutputRejected as exc:
                report_verification = {"status": REFUSED, "reason": str(exc)}
                problem = f"{exc} (the command {describe_exit(outcome.exit_code)})"
            except ReportUntrusted as exc:
                report_verification = {"status": REFUSED, "reason": str(exc)}
                problem = f"{exc} (the command {describe_exit(outcome.exit_code)})"
            except JunitError as exc:
                problem = f"{exc} (the command {describe_exit(outcome.exit_code)})"
    except BaseException as exc:
        # The runner has already ended the command's tree. Without a result the run
        # would read as running until its process is gone and then as interrupted;
        # writing it now says so at once and says why.
        with contextlib.suppress(OSError, store.StoreError):
            store.record_end(
                run_dir,
                run_id,
                {"mode": mode, "tier": tier, "command": [*template, *files], "started_at": started.isoformat()},
                store.STATE_INTERRUPTED,
                _ended_early_problem(exc),
            )
        raise
    finally:
        held.release()
        close_args(bounded_argv)
        cleanup_problem = out.remove()
    if cleanup_problem is not None:
        problem = f"{problem}; {cleanup_problem}" if problem else cleanup_problem

    if lock_wait_expired is not None or checkout_changed:
        # Nothing ran: `timed_out` would say a command passed its limit.
        state, code = store.STATE_NOT_STARTED, exits.EXIT_UNRUNNABLE
    elif timed_out:
        # A run ended at its limit has no results to trust, but is not unrunnable:
        # reading `timed_out` says the limit, not the command, was the cause.
        state, code = store.STATE_TIMED_OUT, exits.EXIT_UNRUNNABLE
    elif junit is None:
        state, code = store.STATE_UNRUNNABLE, exits.EXIT_UNRUNNABLE
    else:
        state = store.STATE_COMPLETE
        failed = bool(junit.failing_ids) or outcome.exit_code != 0
        code = exits.EXIT_TESTS_FAILED if failed else exits.EXIT_OK
        if outcome.exit_code != 0 and not junit.failing_ids:
            exited = f"the command {describe_exit(outcome.exit_code)} with no failing test in its report"
            problem = f"{exited}; {cleanup_problem}" if cleanup_problem else exited
    # Added last: an earlier problem decides whether the report is parsed.
    if tree_change is not None:
        problem = f"{problem}; {tree_change}" if problem else tree_change

    tail_source = run_dir / store.PREPARE_LOG_FILE if prepare_failed else log_path
    tail = log_tail(tail_source, _FAILURE_LOG_LINES) if state == store.STATE_UNRUNNABLE else ""
    if go_stream and not tail and state == store.STATE_UNRUNNABLE and not prepare_failed:
        # A command that wrote no event may have written its complaint to standard output.
        tail = log_tail(stream_path, _FAILURE_LOG_LINES)
    sandbox_record: dict[str, Any] = {"network": "declared by the repository" if prepared.network else "off"}
    if prepared.cache_env:
        # Optional: names only, and only when declared, so a record without it reads as before.
        sandbox_record["cache_env"] = list(prepared.cache_env)
    if prepared.network and prepared.env_passthrough:
        # Names only; the allow list applies whenever network is declared, so only a
        # declared widening of it is worth naming.
        sandbox_record["env_passthrough"] = list(prepared.env_passthrough)
    record: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "run_id": run_id,
        "mode": mode,
        "tier": tier,
        "state": state,
        "problem": problem,
        "command": [*template, *files],
        "command_exit_code": outcome.exit_code,
        "report_verification": report_verification,
        # Seconds this run waited for the checkout lock behind another run in it.
        "waited_seconds": round(waited_seconds, 3),
        # What the sandbox allowed the command; a widening is named, never silent.
        "sandbox": sandbox_record,
        # The variables set for the command and the per-run option: names only, never a value.
        "isolated_home": prepared.isolated_home,
        "env_overrides": [name for name, _ in prepared.env_overrides],
        "env_from_config": list(prepared.env_from_config),
        "counts": _result_counts(junit),
        "id_scheme": ID_SCHEME,
        "failing_ids": list(junit.failing_ids) if junit else [],
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    if swept is not None:
        record["scratch_sweep"] = swept
    if prepared.host_slots:
        # Only a full run under a host bound waited for a slot.
        record["host_waited_seconds"] = round(host_waited_seconds, 3)
    if lock_wait_expired is not None:
        # Optional: only a run that never started because its lock wait ran out has it.
        record["lock_wait"] = lock_wait_expired
    if go_stream:
        # Optional: absent means junit, so a junit record reads exactly as before.
        record["report_format"] = prepared.report_format
    if prepare_record is not None:
        # Optional: only a repository that declares a prepare step has one, so a
        # record without it reads exactly as before.
        record["prepare"] = prepare_record
    if tail:
        # Optional: only an unrunnable run that left output has one, so a reader
        # that predates it sees an unchanged record.
        record["failure_log_tail"] = tail
    if record_problems:
        # Optional: only a run whose observability records could not be written has it.
        record["record_problems"] = record_problems
    if tree_change is not None:
        # Optional: overrides the provenance's clean reading (see store.RunRecord.dirty).
        record["dirty"] = True
    try:
        write_json_atomic(run_dir / store.RESULT_FILE, record)
    except OSError as exc:
        raise RunRefused(f"cannot record the result of run {run_id}: {exc}", exits.EXIT_STORE_WRITE) from exc

    # The tail is printed to stderr by the foreground verb, not in the JSON summary.
    printed = {key: value for key, value in record.items() if key not in ("failing_ids", "failure_log_tail")}
    printed.update(
        repo=recorded.get("repo"),
        head_sha=recorded.get("head_sha"),
        dirty=record.get("dirty", recorded.get("dirty")),
        timeout=recorded.get("timeout"),
    )
    printed["failing_id_count"] = len(record["failing_ids"])
    return RunOutcome(exit_code=code, summary=printed, failure_log_tail=tail)


def execute_run(
    *,
    mode: str,
    paths: Sequence[str],
    repo_root: str | Path,
    base: str | None,
    timeout_seconds: float | None,
    env: Mapping[str, str] | None = None,
    tier: str | None = None,
    expect_repo: str | None = None,
    expect_head: str | None = None,
    on_start: Callable[[str, Mapping[str, Any]], None] | None = None,
    config_root: str | Path | None = None,
    isolated_home: bool = False,
    env_overrides: Mapping[str, str] | None = None,
) -> RunOutcome:
    """Run the declared tests for *mode* and record the run. Mode ``tier`` runs
    the tier named by *tier*. *expect_repo* and *expect_head* refuse the run when the
    tree is not that repository or commit. *on_start* is called with the run id and
    its provenance once the run is recorded, just before the command starts. Raises
    RunRefused before the run starts (usage, profile, expectation mismatch, store setup)
    and also after it has started when its result cannot be recorded; the caller still
    reports the run as finished in that case."""
    prepared = prepare_run(
        mode=mode,
        paths=paths,
        repo_root=repo_root,
        base=base,
        timeout_seconds=timeout_seconds,
        env=env,
        tier=tier,
        expect_repo=expect_repo,
        expect_head=expect_head,
        config_root=config_root,
        isolated_home=isolated_home,
        env_overrides=env_overrides,
    )
    record_process(prepared, os.getpid())
    with store.heartbeat(prepared.run_dir):
        return finish_run(
            prepared, on_start, on_command=command_recorder(prepared.run_dir), config_root=config_root
        )


__all__ = [
    "command_recorder",
    "PreparedRun",
    "RunOutcome",
    "RunRefused",
    "execute_run",
    "finish_run",
    "load_declared_tests",
    "prepare_run",
    "record_process",
    "unrunnable_run",
]
