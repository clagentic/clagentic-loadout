"""repo_test.detach — start a test run that outlives the caller.

``start_detached`` takes a run that ``run_cmd.prepare_run`` has already validated
and recorded. It starts a supervisor process in a new session, with no stdin and
its output going to the run's ``output.log``, so the supervisor survives the
caller exiting and the caller's process group being killed. It then adds a
``process`` object to ``provenance.json`` naming the supervisor (pid, start time,
boot id) so a reader can tell a run still going from one that died.

The supervisor is this module run with ``-m``. It does what a foreground run does
after its checks, through ``run_cmd.finish_run``: the same sandbox and output
directory, the same user-id sampling of the command's session and the same report
verification, so a detached run is held to the trust checks a foreground run is.

The supervisor rewrites ``heartbeat.json`` in the run directory every few seconds
(``store.heartbeat``), so a supervisor killed without a trace, which no handler can
record, still dates its death to the interval after its last beat. A detached start
leaves the caller's process group but not its cgroup. With the opt-in setting
(``CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE`` or the ``test.detach_scope`` config key) the
supervisor is started, once, through ``systemd-run --scope`` when that command exists,
which moves it into a transient scope of its own. Placement is decided before the spawn:
without the command the supervisor starts plain and the process object records why; a
command that fails to start the supervisor ends the run unrunnable, with nothing retried.
The record claims no placement: the supervisor's own recorded cgroup says where it ran. The setting is off by default and the command is
never required.

The test command runs in a session of its own, so ending the supervisor's session
does not reach it. The supervisor records each command it starts in
``command-process.json`` (pid, start ticks, boot id) for ``test stop``, and, while it
waits for a lock or before it spawns, the run's phase in ``wait.json`` (see
``repo_test.store``), so a run that has no command yet is still observable.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clagentic_loadout.process_tree import end_process_tree, raise_on_termination
from clagentic_loadout.repo_test import exits, store
from clagentic_loadout.repo_test.run_cmd import (
    PreparedRun,
    RunRefused,
    command_recorder,
    finish_run,
    record_process,
    unrunnable_run,
)
from clagentic_loadout.repo_test.runner import log_tail
from clagentic_loadout.repo_test.spec import REPORT_JUNIT, TIMEOUT_FROM_DEFAULT
from clagentic_loadout.transport.provider_config import load_user_config_section

_SUPERVISOR_MODULE = "clagentic_loadout.repo_test.detach"

DETACH_SCOPE_ENV_VAR = "CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE"
CONFIG_KEY_DETACH_SCOPE = "detach_scope"
_SCOPE_COMMAND = "systemd-run"
#: The variables of a caller that decide where its detached supervisor is placed: the
#: scope switch, and what a user-level scope command needs to reach its manager. A caller
#: that starts a detached run under a restricted environment passes these on.
PLACEMENT_ENV_VARS = (DETACH_SCOPE_ENV_VAR, "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
# How long to watch a scope command for a failure to start the supervisor.
_SCOPE_START_SECONDS = 10.0
_STDERR_TAIL_LINES = 5
_SCOPE_POLL_SECONDS = 0.02
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off", ""})


@dataclass(frozen=True)
class ScopeSetting:
    """Whether ``--detach`` is asked to start its supervisor in a scope of its own,
    and where the answer came from (environment, config, default)."""

    requested: bool = False
    source: str = "default"


def _parse_flag(value: Any, where: str) -> bool:
    word = value.strip().lower() if isinstance(value, str) else value
    if isinstance(word, bool):
        return word
    # A YAML 1 or 0 is a switch; any other number is not.
    if isinstance(word, int) and word in (0, 1):
        return bool(word)
    if isinstance(word, str) and word in _TRUE_WORDS:
        return True
    if isinstance(word, str) and word in _FALSE_WORDS:
        return False
    raise RunRefused(
        f"{value!r} from {where} is not a switch: use true or false (or 1, 0, yes, no, on, off)",
        exits.EXIT_USAGE,
    )


def resolve_scope_setting(
    env: Mapping[str, str] | None = None, *, config_root: str | Path | None = None
) -> ScopeSetting:
    """The opt-in setting that starts a detached supervisor in its own transient scope:
    the environment variable, else the user-level ``test.detach_scope`` key, else off.
    Raises RunRefused naming the value and its source when it is not a switch."""
    environ = os.environ if env is None else env
    raw = environ.get(DETACH_SCOPE_ENV_VAR)
    if raw is not None and raw.strip():
        return ScopeSetting(_parse_flag(raw, f"the {DETACH_SCOPE_ENV_VAR} environment variable"), "environment")
    section = load_user_config_section("test", config_root=config_root)
    if CONFIG_KEY_DETACH_SCOPE in section:
        where = f"the test.{CONFIG_KEY_DETACH_SCOPE} key of the user config"
        return ScopeSetting(_parse_flag(section[CONFIG_KEY_DETACH_SCOPE], where), "config")
    return ScopeSetting()


# The supervisor's own environment carries the values of the run's variables, not its
# command line, which also holds the job; the supervisor removes the variable from its
# environment before it starts anything, so no child inherits it.
_OVERRIDES_ENV_VAR = "CLAGENTIC_LOADOUT_TEST_ENV_OVERRIDES"


def _job_of(prepared: PreparedRun) -> str:
    return json.dumps(
        {
            "run_id": prepared.run_id,
            "run_dir": str(prepared.run_dir),
            "root": str(prepared.root),
            "mode": prepared.mode,
            "tier": prepared.tier,
            "template": list(prepared.template),
            "files": list(prepared.files),
            "prepare": list(prepared.prepare) if prepared.prepare else None,
            "base_sha": prepared.base_sha,
            "timeout_seconds": prepared.timeout_seconds,
            "timeout_source": prepared.timeout_source,
            "report_format": prepared.report_format,
            "network": prepared.network,
            "cache_env": list(prepared.cache_env),
            "env_passthrough": list(prepared.env_passthrough),
            "prepare_when": list(prepared.prepare_when),
            "host_slots": prepared.host_slots,
            "lock_wait_seconds": prepared.lock_wait_seconds,
            "lock_wait_source": prepared.lock_wait_source,
            "repo_name": prepared.repo_name,
            "expect_head": prepared.expect_head,
            # What the tree is compared with once the supervisor has its locks. Carried
            # here: the caller may still be rewriting the provenance file.
            "recorded": {key: prepared.recorded.get(key) for key in ("head_sha", "dirty")},
            "isolated_home": prepared.isolated_home,
            "env_from_config": list(prepared.env_from_config),
        }
    )


def _prepared_of(job: str, env_overrides: dict[str, str] | None = None) -> PreparedRun:
    data = json.loads(job)
    return PreparedRun(
        run_id=data["run_id"],
        run_dir=Path(data["run_dir"]),
        root=Path(data["root"]),
        mode=data["mode"],
        tier=data["tier"],
        template=tuple(data["template"]),
        files=tuple(data["files"]),
        prepare=tuple(data["prepare"]) if data.get("prepare") else None,
        base_sha=data["base_sha"],
        timeout_seconds=data["timeout_seconds"],
        timeout_source=data.get("timeout_source") or TIMEOUT_FROM_DEFAULT,
        report_format=data.get("report_format") or REPORT_JUNIT,
        network=bool(data.get("network")),
        cache_env=tuple(data.get("cache_env") or ()),
        env_passthrough=tuple(data.get("env_passthrough") or ()),
        prepare_when=tuple(data.get("prepare_when") or ()),
        host_slots=int(data.get("host_slots") or 0),
        lock_wait_seconds=data.get("lock_wait_seconds"),
        lock_wait_source=data.get("lock_wait_source") or "default",
        repo_name=data.get("repo_name") or "",
        expect_head=data.get("expect_head"),
        isolated_home=bool(data.get("isolated_home")),
        env_overrides=tuple((env_overrides or {}).items()),
        env_from_config=tuple(data.get("env_from_config") or ()),
        # The supervisor prints no summary, so it has the head and tree state only.
        recorded=data.get("recorded") or {},
    )


def _scope_argv(argv: list[str]) -> list[str] | None:
    """*argv* wrapped to start in a transient scope of its own, or None when the scope
    command is not installed. As root the system manager is used, otherwise the user's."""
    command = shutil.which(_SCOPE_COMMAND)
    if command is None:
        return None
    manager = [] if os.geteuid() == 0 else ["--user"]
    return [command, *manager, "--scope", "--quiet", "--", *argv]


def _spawn(argv: list[str], prepared: PreparedRun) -> subprocess.Popen[bytes]:
    # The handoff variable is always this run's: one the caller already had set would
    # otherwise be applied as overrides that passed no name check and were not asked for.
    env = {key: value for key, value in os.environ.items() if key != _OVERRIDES_ENV_VAR}
    if prepared.env_overrides:
        env[_OVERRIDES_ENV_VAR] = json.dumps(dict(prepared.env_overrides))
    with open(prepared.run_dir / store.LOG_FILE, "ab") as log:
        return subprocess.Popen(
            argv,
            # The run directory is private to the caller, so nothing planted in a
            # repository can be imported in place of the package.
            cwd=prepared.run_dir,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )


def _has_run_record(run_dir: Path) -> bool:
    """Whether the supervisor has left any record of its own in the run directory; it
    writes its heartbeat before it does anything else."""
    return any(
        os.path.lexists(run_dir / name)
        for name in (store.HEARTBEAT_FILE, store.RESULT_FILE, store.WAIT_FILE, store.COMMAND_FILE)
    )


def _scope_start_failure(proc: subprocess.Popen[bytes], prepared: PreparedRun) -> str | None:
    """Why the scope command failed to start the supervisor, or None. It has failed when
    it exits nonzero before the supervisor left any record; the wait ends at the first
    record, at the command's exit, or after _SCOPE_START_SECONDS. Nothing is retried."""
    deadline = time.monotonic() + _SCOPE_START_SECONDS
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            if code == 0 or _has_run_record(prepared.run_dir):
                return None
            tail = log_tail(prepared.run_dir / store.LOG_FILE, _STDERR_TAIL_LINES)
            return (
                f"{_SCOPE_COMMAND} exited {code} before the supervisor of run {prepared.run_id} started"
                + (f": {tail}" if tail else "")
            )
        if _has_run_record(prepared.run_dir):
            return None
        time.sleep(_SCOPE_POLL_SECONDS)
    return None


def _start_supervisor(
    prepared: PreparedRun, scope: ScopeSetting
) -> tuple[subprocess.Popen[bytes], dict[str, Any] | None]:
    """Start the supervisor exactly once. Where it starts is decided before the spawn:
    plain when *scope* is off (no ``detach_scope`` record, as without the feature), plain
    with the reason recorded and on stderr when the scope command is not installed, else
    through the scope command. A scope command that fails to start the supervisor ends the
    run unrunnable; there is no second start. Returns the process and the ``detach_scope``
    record (None when the setting is off)."""
    argv = [sys.executable, "-m", _SUPERVISOR_MODULE, _job_of(prepared)]
    if not scope.requested:
        return _spawn(argv, prepared), None
    record: dict[str, Any] = {"requested": True, "source": scope.source, "via": _SCOPE_COMMAND}
    wrapped = _scope_argv(argv)
    if wrapped is None:
        reason = f"{_SCOPE_COMMAND} not installed"
        print(
            f"clagentic-loadout test: the detach scope was requested but not applied ({reason}); "
            "the supervisor runs in the caller's cgroup",
            file=sys.stderr,
        )
        return _spawn(argv, prepared), {**record, "reason": reason}
    started = datetime.now(timezone.utc)
    try:
        proc = _spawn(wrapped, prepared)
    except OSError as exc:
        raise unrunnable_run(
            prepared, started, f"cannot start {_SCOPE_COMMAND} for run {prepared.run_id}: {exc}"
        ) from exc
    failure = _scope_start_failure(proc, prepared)
    if failure is not None:
        raise unrunnable_run(prepared, started, failure)
    return proc, record


def start_detached(prepared: PreparedRun, scope: ScopeSetting | None = None) -> dict[str, Any]:
    """Start the supervisor for *prepared* and record it. Returns the summary to
    print: the run is ``running``. *scope* is the opt-in setting that starts the
    supervisor in a transient scope of its own, outside the caller's cgroup; off when
    omitted. Raises RunRefused when the supervisor cannot be started or recorded."""
    try:
        proc, placement = _start_supervisor(prepared, scope or ScopeSetting())
    except OSError as exc:
        raise RunRefused(
            f"cannot start the detached run {prepared.run_id}: {exc}", exits.EXIT_UNRUNNABLE
        ) from exc
    try:
        process = record_process(prepared, proc.pid, placement)
    except RunRefused:
        end_process_tree(proc.pid)
        raise
    started_at = process["started_at"]
    recorded = prepared.recorded
    return {
        "run_id": prepared.run_id,
        "state": store.STATE_RUNNING,
        "mode": prepared.mode,
        "tier": prepared.tier,
        "repo": recorded.get("repo"),
        "head_sha": recorded.get("head_sha"),
        "dirty": recorded.get("dirty"),
        "pid": proc.pid,
        "started_at": started_at,
        "run_dir": str(prepared.run_dir),
        "timeout": recorded.get("timeout"),
        "isolated_home": prepared.isolated_home,
        "env_overrides": [name for name, _ in prepared.env_overrides],
        "env_from_config": list(prepared.env_from_config),
    }


def main(argv: list[str] | None = None) -> int:
    """The supervisor: run one prepared run to its recorded result."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("repo_test.detach: expects one job argument", file=sys.stderr)
        return exits.EXIT_USAGE
    overrides = json.loads(os.environ.pop(_OVERRIDES_ENV_VAR, "{}"))
    try:
        prepared = _prepared_of(args[0], overrides)
        with raise_on_termination(), store.heartbeat(prepared.run_dir):
            finish_run(prepared, on_command=command_recorder(prepared.run_dir))
    except RunRefused as exc:
        print(f"clagentic-loadout test: {exc}", file=sys.stderr)
        return exc.code
    return exits.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
