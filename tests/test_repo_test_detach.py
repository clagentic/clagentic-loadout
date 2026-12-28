"""`clagentic-loadout test run --detach` and `test report --wait`: a run that outlives its
caller, read back as running, complete or interrupted."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from _repo_test_support import make_repo, profile_text, start_waiter, waiting_for, write_run

from clagentic_loadout.repo_test import detach, exits, liveness, store
from clagentic_loadout.repo_test.run_cmd import RunRefused
from clagentic_loadout.repo_test.verb import main
from clagentic_loadout.transport import provider_config

pytestmark = pytest.mark.usefixtures("processes_ended")

_SRC = str(Path(__file__).resolve().parents[1] / "src")

# A test command that waits for a marker file, then writes a one-test report. The
# bound keeps an orphaned command from outliving a failed test for long.
_WAIT_THEN_PASS = (
    "import os, sys, time\n"
    "go, junit = sys.argv[1], sys.argv[2]\n"
    "end = time.monotonic() + 30\n"
    "while not os.path.exists(go) and time.monotonic() < end:\n"
    "    time.sleep(0.05)\n"
    "open(junit, 'w').write(\"<testsuite><testcase classname='a' name='t'/></testsuite>\")\n"
)
_GOOD_ENOUGH_TO_WAIT = 20.0


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    # The supervisor is a fresh interpreter; it needs the same import path pytest has.
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [_SRC, os.environ.get("PYTHONPATH", "")])))
    return root


def _call(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict | None, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, (json.loads(captured.out) if captured.out.strip() else None), captured.err


def _script_repo(tmp_path: Path, source: str, *args: str) -> Path:
    """A repository whose `full` command runs *source* from a file outside the tree (a
    profile argument cannot hold a newline)."""
    script = tmp_path / "command.py"
    script.write_text(source)
    return make_repo(tmp_path / "repo", profile=profile_text(full=[sys.executable, str(script), *args, "{junit}"]))


def _gated_repo(tmp_path: Path) -> tuple[Path, Path]:
    go = tmp_path / "go"
    return _script_repo(tmp_path, _WAIT_THEN_PASS, str(go)), go


def _next_second() -> None:
    # A run id is the second plus the caller's pid, and these tests start several runs
    # from one pid; a real caller is a new process each time.
    time.sleep(1.05)


def _await_exit(pid: int) -> None:
    deadline = time.monotonic() + _GOOD_ENOUGH_TO_WAIT
    while liveness.is_alive(liveness.capture_identity(pid)) and time.monotonic() < deadline:
        time.sleep(0.05)


def test_detach_returns_at_once_and_the_run_finishes_in_the_background(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)

    code, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))

    assert code == exits.EXIT_OK
    assert started["state"] == "running"
    assert started["dirty"] is False
    assert len(started["head_sha"]) == 40
    assert started["run_dir"] == str(reports / started["run_id"])
    run_id = started["run_id"]

    code, running, _ = _call(capsys, "report", run_id, "--summary")
    assert (code, running["state"], running["counts"]) == (exits.EXIT_OK, "running", None)
    assert (running["head_sha"], running["dirty"]) == (started["head_sha"], False)

    go.write_text("")
    code, done, _ = _call(capsys, "report", run_id, "--wait", str(_GOOD_ENOUGH_TO_WAIT), "--summary")
    assert code == exits.EXIT_OK
    assert done["state"] == "complete"
    assert done["counts"] == {"collected": 1, "passed": 1, "failed": 0, "skipped": 0}


def test_a_finished_detached_summary_has_the_shape_of_a_foreground_one(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    _, foreground, _ = _call(capsys, "run", "full", "--repo-root", str(repo))
    _, foreground_read, _ = _call(capsys, "report", foreground["run_id"])
    _next_second()
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))

    code, detached_read, _ = _call(capsys, "report", started["run_id"], "--wait", str(_GOOD_ENOUGH_TO_WAIT))

    assert code == exits.EXIT_OK
    assert detached_read.keys() == foreground_read.keys()
    assert detached_read["counts"] == foreground_read["counts"]
    assert detached_read["report_verification"]["status"] == foreground_read["report_verification"]["status"]


def test_a_killed_detached_run_reads_interrupted_and_stays_that_way(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    run_id = started["run_id"]
    try:
        os.kill(started["pid"], signal.SIGKILL)
        _await_exit(started["pid"])

        code, first, _ = _call(capsys, "report", run_id)
        persisted = json.loads((reports / run_id / store.RESULT_FILE).read_text())
        code_again, second, _ = _call(capsys, "report", run_id)
    finally:
        go.write_text("")

    assert (code, first["state"], first["counts"]) == (exits.EXIT_OK, "interrupted", None)
    assert persisted["state"] == "interrupted"
    assert (code_again, second) == (exits.EXIT_OK, first)
    assert second["finished_at"] == persisted["finished_at"]


def test_an_interrupted_run_is_never_what_latest_or_sha_selects(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)
    go.write_text("")
    _, finished, _ = _call(capsys, "run", "full", "--repo-root", str(repo))
    go.unlink()
    _next_second()
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    try:
        os.kill(started["pid"], signal.SIGKILL)
        _await_exit(started["pid"])
        _call(capsys, "report", started["run_id"])
    finally:
        go.write_text("")

    code, latest, _ = _call(capsys, "report", "latest", "--repo", str(repo))

    assert (code, latest["run_id"]) == (exits.EXIT_OK, finished["run_id"])


def test_wait_times_out_with_the_still_running_code_and_prints_the_state(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    try:
        before = time.monotonic()
        code, summary, _ = _call(capsys, "report", started["run_id"], "--wait", "0.6")
        waited = time.monotonic() - before
    finally:
        go.write_text("")

    assert code == exits.EXIT_STILL_RUNNING == 79
    assert summary["state"] == "running"
    assert waited >= 0.5
    _call(capsys, "report", started["run_id"], "--wait", str(_GOOD_ENOUGH_TO_WAIT))


def test_failing_ids_of_a_running_run_exit_still_running_with_the_state_named(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    try:
        code, out, err = _call(capsys, "report", started["run_id"], "--failing-ids")
    finally:
        go.write_text("")

    assert (code, out) == (exits.EXIT_STILL_RUNNING, None)
    assert "still running" in err
    _call(capsys, "report", started["run_id"], "--wait", str(_GOOD_ENOUGH_TO_WAIT))


def test_the_report_trust_checks_apply_to_a_detached_run(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A command that leaves its report world-writable is refused in a foreground run;
    # the detached supervisor must refuse it the same way.
    repo = _script_repo(
        tmp_path,
        "import os, sys\n"
        "open(sys.argv[1], 'w').write(\"<testsuite><testcase classname='a' name='t'/></testsuite>\")\n"
        "os.chmod(sys.argv[1], 0o666)\n",
    )
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))

    code, summary, _ = _call(capsys, "report", started["run_id"], "--wait", str(_GOOD_ENOUGH_TO_WAIT))

    assert code == exits.EXIT_OK
    assert summary["state"] == store.STATE_UNRUNNABLE
    assert summary["report_verification"]["status"] == "refused"
    assert "writable by any user" in summary["problem"]


@pytest.mark.parametrize(
    "argv, code",
    [
        (["run", "files", "--detach", "--repo-root", "{repo}"], exits.EXIT_USAGE),
        (["run", "full", "--detach", "--repo-root", "{repo}", "--expect-head", "0" * 40], exits.EXIT_REPO_MISMATCH),
        (["run", "tier", "nope", "--detach", "--repo-root", "{repo}"], exits.EXIT_NOT_DECLARED),
    ],
)
def test_detach_checks_synchronously_with_the_foreground_exit_codes_and_records_nothing(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], argv: list[str], code: int
) -> None:
    repo = make_repo(tmp_path / "repo")

    got, out, _ = _call(capsys, *[part.format(repo=repo) for part in argv])

    assert (got, out) == (code, None)
    assert not reports.exists() or list(reports.iterdir()) == []


def test_a_foreground_run_records_its_own_process_and_is_not_otherwise_changed(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")

    code, summary, err = _call(capsys, "run", "full", "--repo-root", str(repo))

    assert code == exits.EXIT_OK
    assert "run_dir" not in summary and "pid" not in summary and store.PROCESS_KEY not in summary
    recorded = json.loads((reports / summary["run_id"] / store.PROVENANCE_FILE).read_text())
    assert recorded[store.PROCESS_KEY]["pid"] == os.getpid()
    assert "started:" in err and "finished (complete)" in err


def test_a_negative_or_non_numeric_wait_is_a_usage_error(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for value in ("-1", "soon", "nan"):
        assert main(["report", "latest", "--wait", value]) == exits.EXIT_USAGE
    capsys.readouterr()


@pytest.mark.parametrize("state_field", ["Z", "X"])
def test_a_process_that_has_exited_but_is_not_reaped_is_not_alive(
    monkeypatch: pytest.MonkeyPatch, state_field: str
) -> None:
    identity = liveness.capture_identity(os.getpid())
    assert liveness.is_alive(identity)
    monkeypatch.setattr(liveness, "_stat_fields", lambda pid: (state_field, identity["start_ticks"]))
    assert not liveness.is_alive(identity)


def test_a_reused_pid_or_another_boot_is_not_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = liveness.capture_identity(os.getpid())
    assert not liveness.is_alive({**identity, "start_ticks": identity["start_ticks"] + 1})
    assert not liveness.is_alive({**identity, "boot_id": "another-boot"})


# Prints a marker, waits for the go file, prints again, then writes a one-test report.
_PRINT_WAIT_PRINT = (
    "import os, sys, time\n"
    "go, junit = sys.argv[1], sys.argv[2]\n"
    "print('SECRET-LOG-LINE-1', flush=True)\n"
    "end = time.monotonic() + 30\n"
    "while not os.path.exists(go) and time.monotonic() < end:\n"
    "    time.sleep(0.05)\n"
    "print('SECRET-LOG-LINE-2', flush=True)\n"
    "open(junit, 'w').write(\"<testsuite><testcase classname='a' name='t'/></testsuite>\")\n"
)


def _until(condition, what: str) -> None:
    deadline = time.monotonic() + _GOOD_ENOUGH_TO_WAIT
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert condition(), what


# Like _PRINT_WAIT_PRINT, with a child in the command's own process group that waits
# for the go file too, so the group can outlive its leader.
_PRINT_WAIT_WITH_GROUP_CHILD = (
    "import subprocess, sys\n"
    "child = 'import os, sys, time\\nend = time.monotonic() + 30\\n"
    "while not os.path.exists(sys.argv[1]) and time.monotonic() < end:\\n    time.sleep(0.05)\\n'\n"
    "subprocess.Popen([sys.executable, '-c', child, sys.argv[1]])\n" + _PRINT_WAIT_PRINT
)


def _start_printing_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str = _PRINT_WAIT_PRINT
) -> tuple[dict, Path]:
    go = tmp_path / "go"
    repo = _script_repo(tmp_path, source, str(go))
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    return started, go


def test_a_running_summary_carries_the_log_activity_and_never_its_content(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    started, go = _start_printing_run(tmp_path, capsys)
    run_id, log = started["run_id"], reports / started["run_id"] / store.LOG_FILE
    try:
        _until(lambda: log.is_file() and b"SECRET-LOG-LINE-1" in log.read_bytes(), "the command printed")
        _, first, _ = _call(capsys, "report", run_id, "--summary")
        time.sleep(0.3)
        _, second, _ = _call(capsys, "report", run_id, "--summary")
        go.write_text("")
        _until(lambda: b"SECRET-LOG-LINE-2" in log.read_bytes(), "the command printed again")
        _, third, _ = _call(capsys, "report", run_id, "--summary")
    finally:
        go.write_text("")

    assert first["state"] == "running"
    assert first["activity"]["output_bytes"] >= len("SECRET-LOG-LINE-1")
    # A stall reads as a growing gap since the last write.
    assert second["activity"]["output_last_written_at"] == first["activity"]["output_last_written_at"]
    assert second["activity"]["seconds_since_output"] > first["activity"]["seconds_since_output"]
    if third["state"] == "running":
        assert third["activity"]["output_bytes"] > second["activity"]["output_bytes"]
    assert "SECRET-LOG-LINE" not in json.dumps([first, second, third])


def test_a_running_run_without_a_log_reads_activity_null_and_finished_runs_carry_none(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    run_id = started["run_id"]
    try:
        (reports / run_id / store.LOG_FILE).unlink()
        _, running, _ = _call(capsys, "report", run_id, "--summary")
    finally:
        go.write_text("")
    _call(capsys, "report", run_id, "--wait", str(_GOOD_ENOUGH_TO_WAIT))
    _, done, _ = _call(capsys, "report", run_id, "--summary")

    assert running["activity"] is None
    assert "activity" not in done and "scratch" not in done


def test_a_running_run_reads_phase_command_and_a_finished_one_carries_no_phase(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, go = _gated_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    run_id = started["run_id"]
    run_dir = reports / run_id
    try:
        _until(lambda: (run_dir / store.COMMAND_FILE).is_file(), "the command was recorded")
        _, running, err = _call(capsys, "report", run_id, "--summary")
        wait = json.loads((run_dir / store.WAIT_FILE).read_text())
    finally:
        go.write_text("")
    _call(capsys, "report", run_id, "--wait", str(_GOOD_ENOUGH_TO_WAIT))
    _, done, _ = _call(capsys, "report", run_id, "--summary")

    # No lock was contended, so no queued marker was written: the phase before the spawn is starting.
    assert wait["phase"] == store.PHASE_STARTING
    assert (running["phase"], running["waiting_on"]) == (store.PHASE_COMMAND, None)
    assert running["processes"]["supervisor"] == {"pid": started["pid"], "alive": True}
    assert running["processes"]["command"]["alive"] is True and running["processes"]["command"]["pid"]
    assert f"supervisor pid {started['pid']} alive" in err
    assert not {"phase", "waiting_on", "processes"} & set(done)


def test_a_wait_record_that_cannot_be_replaced_or_removed_stops_the_run_before_any_spawn(
    tmp_path: Path, reports: Path
) -> None:
    from clagentic_loadout.repo_test.run_cmd import finish_run, prepare_run

    repo = make_repo(tmp_path / "repo")
    prepared = prepare_run(mode="full", paths=[], repo_root=repo, base=None, timeout_seconds=None)
    # A directory where the record belongs: neither the write nor the clean-up can succeed,
    # so a stale queued record could outlive a spawned command.
    (prepared.run_dir / store.WAIT_FILE).mkdir()

    outcome = finish_run(prepared)

    assert outcome.exit_code == exits.EXIT_UNRUNNABLE
    assert outcome.summary["state"] == store.STATE_UNRUNNABLE
    assert "could not be removed" in outcome.summary["problem"]
    problems = outcome.summary["record_problems"]
    assert len(problems) == 1 and "starting phase" in problems[0]
    assert not (prepared.run_dir / store.COMMAND_FILE).exists()
    assert not (prepared.run_dir / store.JUNIT_FILE).exists()


# command_state: the test command at the first read after the supervisor is killed.
# "alive_then_gone" is read again after the command ends. "unrecorded" is a supervisor
# killed after the scratch was recorded but before the command record was written.
# "group_outlives_leader" kills only the command's leader: a process it started stays
# in the group and keeps the scratch until it ends.
@pytest.mark.parametrize(
    "command_state", ["gone", "alive", "alive_then_gone", "unrecorded", "group_outlives_leader"]
)
def test_an_interrupted_run_removes_its_recorded_scratch_only_once_its_command_is_confirmed_gone(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], command_state: str
) -> None:
    group = command_state == "group_outlives_leader"
    started, go = _start_printing_run(
        tmp_path, capsys, _PRINT_WAIT_WITH_GROUP_CHILD if group else _PRINT_WAIT_PRINT
    )
    run_dir = reports / started["run_id"]
    _until(lambda: (run_dir / store.COMMAND_FILE).is_file() and (run_dir / store.SCRATCH_FILE).is_file(), "recorded")
    scratch = Path(json.loads((run_dir / store.SCRATCH_FILE).read_text())["path"])
    command_pid = json.loads((run_dir / store.COMMAND_FILE).read_text())["pid"]
    # The first marker is printed after the group child is spawned.
    log = run_dir / store.LOG_FILE
    _until(lambda: log.is_file() and b"SECRET-LOG-LINE-1" in log.read_bytes(), "the command printed")
    later = settled = None
    try:
        assert scratch.is_dir()
        os.kill(started["pid"], signal.SIGKILL)
        _await_exit(started["pid"])
        if command_state == "gone":
            os.killpg(command_pid, signal.SIGKILL)
            _await_exit(command_pid)
            # An unreaped leader reads as exited while its group still has a member.
            _until(lambda: liveness.group_gone(command_pid), "the group ended")
        if command_state == "unrecorded":
            (run_dir / store.COMMAND_FILE).unlink()
        if group:
            os.kill(command_pid, signal.SIGKILL)
            _await_exit(command_pid)
            assert not liveness.group_gone(command_pid)
        _, read, _ = _call(capsys, "report", started["run_id"])
        _, again, _ = _call(capsys, "report", started["run_id"])
        left_in_place = scratch.exists()
        if command_state == "alive_then_gone":
            os.killpg(command_pid, signal.SIGKILL)
            _await_exit(command_pid)
            _until(lambda: liveness.group_gone(command_pid), "the group ended")
        if group:
            go.write_text("")
            _until(lambda: liveness.group_gone(command_pid), "the group ended")
        if command_state in ("alive_then_gone", "group_outlives_leader"):
            _, later, _ = _call(capsys, "report", started["run_id"])
            _, settled, _ = _call(capsys, "report", started["run_id"])
        gone_after = not scratch.exists()
    finally:
        go.write_text("")
        _await_exit(command_pid)
        shutil.rmtree(scratch, ignore_errors=True)

    kept = command_state != "gone"
    assert read["state"] == "interrupted"
    assert again == read
    assert read["scratch"]["path"] == str(scratch)
    assert read["scratch"]["removed"] is not kept
    assert (read["scratch"]["problem"] is None) is not kept
    assert left_in_place is kept
    if command_state == "unrecorded":
        assert "not recorded" in read["scratch"]["problem"]
    if command_state in ("alive_then_gone", "group_outlives_leader"):
        assert later["scratch"] == {"path": str(scratch), "removed": True, "problem": None}
        assert gone_after
        assert settled == later


@pytest.mark.parametrize(
    "recorded",
    ["relative/loadout-run-x", "/tmp/not-a-run-scratch", "link"],
)
def test_an_interrupted_read_refuses_to_remove_a_path_that_is_not_the_runs_scratch(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], recorded: str
) -> None:
    repo, go = _gated_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    run_dir = reports / started["run_id"]
    _until(lambda: (run_dir / store.SCRATCH_FILE).is_file(), "scratch recorded")
    real_scratch = Path(json.loads((run_dir / store.SCRATCH_FILE).read_text())["path"])
    target = tmp_path / "precious"
    target.mkdir()
    path = recorded
    if recorded == "link":
        path = str(tmp_path / "loadout-run-link")
        os.symlink(target, path)
    try:
        os.kill(started["pid"], signal.SIGKILL)
        _await_exit(started["pid"])
        (run_dir / store.COMMAND_FILE).unlink(missing_ok=True)
        (run_dir / store.SCRATCH_FILE).write_text(json.dumps({"path": path}))
        _, read, _ = _call(capsys, "report", started["run_id"])
    finally:
        go.write_text("")
        shutil.rmtree(real_scratch, ignore_errors=True)

    assert read["scratch"]["removed"] is False and read["scratch"]["problem"]
    assert target.is_dir()


def _scope_command_works() -> bool:
    argv = detach._scope_argv(["true"])
    return argv is not None and subprocess.run(argv, capture_output=True, check=False).returncode == 0


def _failing_scope_command(tmp_path: Path) -> str:
    script = tmp_path / "failing-scope"
    script.write_text("#!/bin/sh\necho scope-refused >&2\nexit 1\n")
    script.chmod(0o755)
    return str(script)


def _passthrough_scope_command(tmp_path: Path) -> str:
    # Runs what follows "--", as a scope command does, on a host that cannot make a scope.
    script = tmp_path / "passthrough-scope"
    script.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
    script.chmod(0o755)
    return str(script)


def _command_lines() -> dict[int, bytes]:
    """The argument list of every process that can be read now."""
    lines = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                lines[int(entry.name)] = (entry / "cmdline").read_bytes()
            except OSError:
                continue
    return lines


# (setting, scope command, outcome): the supervisor's recorded placement for a detached run,
# read while it runs and after it ends. The outcome is judged from the recorded cgroup, never
# from a claim: "off" (no detach_scope record, the caller's cgroup), "scope" (a .scope other
# than the caller's), "wrapped" (started through the scope command, which here makes no
# scope), "not-installed" (the reason recorded, the caller's cgroup) and
# "unrunnable" (the scope command failed to start the supervisor). Every row spawns exactly once.
_PLACEMENT_ROWS = [
    pytest.param(None, "real", "off", id="no-setting-is-as-before"),
    pytest.param(None, "from-config", "off", id="the-variable-from-the-user-config"),
    pytest.param("true", "real", "scope", id="on-and-available"),
    pytest.param("true", "passthrough", "wrapped", id="on-through-a-scope-command"),
    pytest.param("true", "missing", "not-installed", id="on-and-missing"),
    pytest.param("true", "failing", "unrunnable", id="on-and-failing"),
]


@pytest.mark.parametrize("setting, command, outcome", _PLACEMENT_ROWS)
def test_a_detached_run_records_where_its_supervisor_lives_and_the_opt_in_scope_moves_it(
    tmp_path: Path,
    reports: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    command: str,
    outcome: str,
) -> None:
    if setting is None:
        monkeypatch.delenv(detach.DETACH_SCOPE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(detach.DETACH_SCOPE_ENV_VAR, setting)
    if command == "missing":
        monkeypatch.setattr(detach, "_SCOPE_COMMAND", "no-such-scope-command")
    elif command == "failing":
        monkeypatch.setattr(detach, "_SCOPE_COMMAND", _failing_scope_command(tmp_path))
    elif command == "passthrough":
        monkeypatch.setattr(detach, "_SCOPE_COMMAND", _passthrough_scope_command(tmp_path))
    elif outcome == "scope" and not _scope_command_works():
        pytest.skip("this host cannot start a transient scope with systemd-run")
    # Unique to this test run, so a hit in the process table can only be this run's.
    value = f"override-value-{tmp_path.parent.name}-{tmp_path.name}-{os.getpid()}"
    # The variables that place a supervisor. A real scope start needs the host's own, where set.
    session = {
        name: os.environ.get(name) or f"/example/host/{name.lower()}"
        for name in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    }
    for name, setting_value in session.items():
        monkeypatch.setenv(name, setting_value)
    spawns: list[list[str]] = []
    real_spawn = detach._spawn

    def counting_spawn(argv: list[str], prepared: object) -> object:
        spawns.append(argv)
        return real_spawn(argv, prepared)

    monkeypatch.setattr(detach, "_spawn", counting_spawn)
    own_cgroup, _ = liveness.cgroup_of(os.getpid())
    repo, go = _gated_repo(tmp_path)
    given, from_config = ["--env", f"EXAMPLE_ONE={value}"], []
    if command == "from-config":
        entry = {"repo": str(repo.resolve()), "runs": ["full"], "set": {"EXAMPLE_ONE": value}}
        (tmp_path / "config.yaml").write_text(json.dumps({"test": {"env": [entry]}}))
        monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path)
        given, from_config = [], ["EXAMPLE_ONE"]
    code, started, err = _call(
        capsys, "run", "full", "--detach", "--repo-root", str(repo), "--isolated-home", *given
    )
    assert len(spawns) == 1
    assert not any(value in part for part in spawns[0]), "the override value is in the spawned command line"
    if outcome == "unrunnable":
        # A scope command that fails to start the supervisor ends the run: nothing is retried.
        (run_dir,) = list(reports.iterdir())
        _, read, _ = _call(capsys, "report", run_dir.name, "--summary")
        assert (code, started) == (exits.EXIT_UNRUNNABLE, None)
        assert "exited 1 before the supervisor" in err and "scope-refused" in err
        assert read["state"] == store.STATE_UNRUNNABLE and "scope-refused" in read["problem"]
        return
    run_id = started["run_id"]
    try:
        run_dir = reports / run_id
        _until(lambda: (run_dir / store.COMMAND_FILE).is_file(), "the command started")
        # Supervisor, sandbox launcher and command are all alive while the command is gated.
        command_lines = _command_lines()
        assert started["pid"] in command_lines
        # --isolated-home takes the session variables from the test command, not from the supervisor.
        supervisor_env = Path(f"/proc/{started['pid']}/environ").read_bytes().split(b"\0")
        assert all(f"{name}={held}".encode() in supervisor_env for name, held in session.items())
        assert json.loads((run_dir / store.COMMAND_FILE).read_text())["pid"] in command_lines
        assert not [pid for pid, line in command_lines.items() if value.encode() in line]
        _, running, _ = _call(capsys, "report", run_id, "--summary")
    finally:
        go.write_text("")
    code, done, _ = _call(capsys, "report", run_id, "--wait", str(_GOOD_ENOUGH_TO_WAIT), "--summary")

    placement = running["supervisor_placement"]
    assert (code, done["state"]) == (exits.EXIT_OK, "complete")
    # The supervisor writes the result, so the names show the handoff reached it.
    assert done["env_overrides"] == ["EXAMPLE_ONE"] and done["env_from_config"] == from_config
    assert started["env_from_config"] == from_config
    assert not [path for path in reports.rglob("*") if path.is_file() and value.encode() in path.read_bytes()]
    assert done["supervisor_placement"] == placement
    assert placement["parent_pid"] == os.getpid() and placement["cgroup_unavailable"] is None
    if outcome == "off":
        assert "detach_scope" not in placement and "scope" not in err
        assert placement["cgroup"] == own_cgroup
    elif outcome == "scope":
        assert placement["detach_scope"] == {"requested": True, "source": "environment", "via": "systemd-run"}
        assert placement["cgroup"] != own_cgroup and placement["cgroup"].endswith(".scope")
    elif outcome == "wrapped":
        assert spawns[0][0] == detach._SCOPE_COMMAND and "--scope" in spawns[0]
        assert placement["detach_scope"] == {"requested": True, "source": "environment", "via": detach._SCOPE_COMMAND}
    else:
        assert placement["detach_scope"] == {
            "requested": True,
            "source": "environment",
            "via": "no-such-scope-command",
            "reason": "no-such-scope-command not installed",
        }
        assert "not applied" in err and placement["cgroup"] == own_cgroup


def test_a_detach_scope_setting_that_is_not_a_switch_refuses_before_anything_is_recorded(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(detach.DETACH_SCOPE_ENV_VAR, "maybe")

    code, out, err = _call(capsys, "run", "full", "--detach", "--repo-root", str(make_repo(tmp_path / "repo")))

    assert (code, out) == (exits.EXIT_USAGE, None)
    assert "'maybe' from the CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE environment variable" in err
    assert not reports.exists() or list(reports.iterdir()) == []


_SCOPE_CONFIG = "test:\n  detach_scope: {value}\n"


@pytest.mark.parametrize(
    "env_value, config_text, expected",
    [
        (None, None, detach.ScopeSetting(False, "default")),
        ("true", None, detach.ScopeSetting(True, "environment")),
        ("OFF", _SCOPE_CONFIG.format(value="true"), detach.ScopeSetting(False, "environment")),
        (None, _SCOPE_CONFIG.format(value="true"), detach.ScopeSetting(True, "config")),
        (None, _SCOPE_CONFIG.format(value=1), detach.ScopeSetting(True, "config")),
        ("", _SCOPE_CONFIG.format(value="false"), detach.ScopeSetting(False, "config")),
        (None, _SCOPE_CONFIG.format(value="soon"), "'soon' from the test.detach_scope key of the user config"),
        ("2", None, "'2' from the CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE environment variable"),
    ],
)
def test_the_detach_scope_setting_comes_from_the_environment_then_the_user_config_then_off(
    tmp_path: Path, env_value: str | None, config_text: str | None, expected: detach.ScopeSetting | str
) -> None:
    if config_text is not None:
        (tmp_path / "config.yaml").write_text(config_text)
    env = {} if env_value is None else {detach.DETACH_SCOPE_ENV_VAR: env_value}
    if isinstance(expected, str):
        with pytest.raises(RunRefused, match=expected):
            detach.resolve_scope_setting(env, config_root=tmp_path)
    else:
        assert detach.resolve_scope_setting(env, config_root=tmp_path) == expected


def test_a_separate_process_started_by_a_test_reads_no_setting_from_the_host_config(
    tmp_path: Path, reports: Path
) -> None:
    # A home directory of this test's own stands in for the host's, so the row does not
    # depend on what the real host has configured.
    host_root = tmp_path / "home" / ".config" / "clagentic" / "loadout"
    host_root.mkdir(parents=True)
    (host_root / "config.yaml").write_text(_SCOPE_CONFIG.format(value="true"))
    probe = "from clagentic_loadout.repo_test import detach; print(detach.resolve_scope_setting({}).source)"

    read = subprocess.run(
        [sys.executable, "-c", probe],
        env={**os.environ, "HOME": str(tmp_path / "home")},
        capture_output=True,
        text=True,
        timeout=_GOOD_ENOUGH_TO_WAIT,
        check=True,
    )

    assert read.stdout.strip() == "default"


def test_a_run_whose_cgroup_cannot_be_read_still_runs_and_says_why_the_field_is_null(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    unreadable = tmp_path / "no-proc"
    unreadable.mkdir()
    monkeypatch.setattr(liveness, "_PROC", unreadable)
    repo = make_repo(tmp_path / "repo")
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))

    code, done, _ = _call(capsys, "report", started["run_id"], "--wait", str(_GOOD_ENOUGH_TO_WAIT), "--summary")

    assert (code, done["state"]) == (exits.EXIT_OK, "complete")
    placement = done["supervisor_placement"]
    assert (placement["parent_pid"], placement["cgroup"]) == (None, None)
    assert placement["cgroup_unavailable"].startswith("cannot read /proc/")


def test_a_supervisor_killed_with_sigkill_leaves_evidence_that_dates_the_death(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    started, go = _start_printing_run(tmp_path, capsys)
    run_id, run_dir = started["run_id"], reports / started["run_id"]
    log = run_dir / store.LOG_FILE
    _until(
        lambda: (run_dir / store.HEARTBEAT_FILE).is_file() and log.is_file() and b"SECRET-LOG-LINE-1" in log.read_bytes(),
        "the supervisor beat and the command printed",
    )
    try:
        os.kill(started["pid"], signal.SIGKILL)
        _await_exit(started["pid"])
        killed_by = datetime.now(timezone.utc)
        _, first, err = _call(capsys, "report", run_id, "--summary")
        _, again, _ = _call(capsys, "report", run_id, "--summary")
    finally:
        go.write_text("")

    evidence = first["interrupt_evidence"]
    beat, wrote, read_at = (
        datetime.fromisoformat(evidence[key])
        for key in ("supervisor_last_heartbeat_at", "output_last_written_at", "interrupt_first_read_at")
    )
    assert first["state"] == "interrupted"
    assert beat <= killed_by <= read_at and wrote <= read_at
    # finished_at is the first read, and the report says it is not the time of death.
    assert evidence["interrupt_first_read_at"] == first["finished_at"]
    assert "not the time of death" in err and "not the time of death" in evidence["note"]
    assert first["supervisor_placement"]["cgroup"] and again["interrupt_evidence"] == evidence


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(b"\xff\xfe", id="not-utf8"),
        pytest.param(b"a) Z 9 9\x0c) Z 9 9", id="parentheses-spaces-and-a-form-feed"),
    ],
)
def test_a_processs_identity_and_parent_are_read_whatever_its_name_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: bytes
) -> None:
    # Written files stand for the /proc entry: no real process gets the name.
    pid = 2**22 + 7
    (tmp_path / str(pid)).mkdir()
    (tmp_path / str(pid) / "stat").write_bytes(b"%d (%s) S 4242 1 1 %s 987" % (pid, name, b"0 " * 15))
    monkeypatch.setattr(liveness, "_PROC", tmp_path)

    identity = liveness.capture_identity(pid)

    assert identity["start_ticks"] == 987
    assert liveness.capture_placement(pid)["parent_pid"] == 4242
    assert liveness.is_alive(identity)


def test_a_cgroup_path_that_is_not_utf8_is_recorded_with_escapes(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A foreground run records this process; only its cgroup file is written here.
    entry = tmp_path / "proc" / str(os.getpid())
    entry.mkdir(parents=True)
    (entry / "stat").symlink_to(f"/proc/{os.getpid()}/stat")
    (entry / "cgroup").write_bytes(b"0::/odd-\xff\x0cend.slice\n")
    monkeypatch.setattr(liveness, "_PROC", tmp_path / "proc")
    repo = make_repo(tmp_path / "repo")

    _, ran, _ = _call(capsys, "run", "full", "--repo-root", str(repo))
    _, done, _ = _call(capsys, "report", ran["run_id"], "--summary")

    placement = done["supervisor_placement"]
    assert (placement["cgroup"], placement["cgroup_unavailable"]) == ("/odd-\\xff\x0cend.slice", None)


# (seconds the waiter is given, whether the command is released while it waits)
@pytest.mark.parametrize(("seconds", "released"), [(_GOOD_ENOUGH_TO_WAIT, True), (3.0, False)], ids=["ends", "limit"])
def test_wait_latest_names_the_newest_run_at_the_start_and_stays_with_it(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], seconds: float, released: bool
) -> None:
    repo, go = _gated_repo(tmp_path)
    write_run(reports, "20260101T000000Z-10", repo_path=str(repo.resolve()))
    _, running, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    waiter = start_waiter(repo, seconds)
    try:
        assert waiting_for(waiter) == running["run_id"]
        _next_second()
        # Newer still, started while the wait goes on: it queues behind the first.
        _, newer, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
        if released:
            go.write_text("")
        out, err = waiter.communicate(timeout=60)
    finally:
        go.write_text("")
        waiter.kill()

    summary = json.loads(out)
    assert summary["run_id"] == running["run_id"] != newer["run_id"]
    if released:
        assert (waiter.returncode, summary["state"]) == (exits.EXIT_OK, "complete")
    else:
        assert (waiter.returncode, summary["state"]) == (exits.EXIT_STILL_RUNNING, "running")
        assert err.splitlines()[-1].startswith(f"clagentic-loadout test: run {running['run_id']} is running; ")
    for run_id in (running["run_id"], newer["run_id"]):
        _call(capsys, "report", run_id, "--wait", str(_GOOD_ENOUGH_TO_WAIT))
