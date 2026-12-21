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

The test command runs in a session of its own, so ending the supervisor's session
does not reach it. The supervisor records each command it starts in
``command-process.json`` (pid, start ticks, boot id) for ``test stop``, and, while it
waits for a lock or before it spawns, the run's phase in ``wait.json`` (see
``repo_test.store``), so a run that has no command yet is still observable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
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
)
from clagentic_loadout.repo_test.spec import REPORT_JUNIT, TIMEOUT_FROM_DEFAULT

_SUPERVISOR_MODULE = "clagentic_loadout.repo_test.detach"

# The supervisor's own environment carries the values of --env overrides, not its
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
            "isolated_home": prepared.isolated_home,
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
        # The supervisor prints no summary, so it has no use for the provenance.
        recorded={},
    )


def start_detached(prepared: PreparedRun) -> dict[str, Any]:
    """Start the supervisor for *prepared* and record it. Returns the summary to
    print: the run is ``running``. Raises RunRefused when the supervisor cannot be
    started or recorded."""
    log_path = prepared.run_dir / store.LOG_FILE
    try:
        with open(log_path, "ab") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", _SUPERVISOR_MODULE, _job_of(prepared)],
                # The run directory is private to the caller, so nothing planted in a
                # repository can be imported in place of the package.
                cwd=prepared.run_dir,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=(
                    {**os.environ, _OVERRIDES_ENV_VAR: json.dumps(dict(prepared.env_overrides))}
                    if prepared.env_overrides
                    else None
                ),
            )
    except OSError as exc:
        raise RunRefused(
            f"cannot start the detached run {prepared.run_id}: {exc}", exits.EXIT_UNRUNNABLE
        ) from exc
    try:
        process = record_process(prepared, proc.pid)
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
        with raise_on_termination():
            finish_run(prepared, on_command=command_recorder(prepared.run_dir))
    except RunRefused as exc:
        print(f"clagentic-loadout test: {exc}", file=sys.stderr)
        return exc.code
    return exits.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
