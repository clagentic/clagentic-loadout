"""The run timeout (flag, profile, default), the `timed_out` and `stopped` states, and
`clagentic-loadout test stop`."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _repo_test_support import (
    make_repo,
    pid_is_gone,
    start_waiter,
    wait_for_file,
    waiting_for,
    write_run,
    write_unfinished_run,
)

from clagentic_loadout.repo_test import exits, liveness, stop_cmd, store
from clagentic_loadout.repo_test.spec import (
    DEFAULT_TIMEOUT_SECONDS,
    TIMEOUT_FROM_DEFAULT,
    TIMEOUT_FROM_FLAG,
    TIMEOUT_FROM_PROFILE,
    parse_test_block,
    resolve_timeout,
)
from clagentic_loadout.repo_test.verb import main

pytestmark = pytest.mark.usefixtures("processes_ended")

_SRC = str(Path(__file__).resolve().parents[1] / "src")
_WAIT = 20.0

# A command that records its own pid and a grandchild's, then waits far longer than
# any test does, so only a timeout or a stop ends it.
_HANG_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "pids, junit = sys.argv[1], sys.argv[2]\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "import os\n"
    "open(pids + '.tmp', 'w').write(f'{os.getpid()} {child.pid}')\n"
    "os.rename(pids + '.tmp', pids)\n"
    "time.sleep(120)\n"
)

_SHA_OLD, _SHA_NEW = "a" * 40, "b" * 40


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    # The supervisor is a fresh interpreter; it needs the import path pytest has.
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [_SRC, os.environ.get("PYTHONPATH", "")])))
    # Not inside any git work tree, so `latest` is not scoped by the caller's repository.
    monkeypatch.chdir(tmp_path)
    return root


def _call(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict | None, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, (json.loads(captured.out) if captured.out.strip() else None), captured.err


def _hanging_repo(tmp_path: Path, **block: object) -> tuple[Path, Path]:
    """A repository whose `full` command hangs; returns it and the file the command
    writes its pid and its child's pid to."""
    script, pids = tmp_path / "hang.py", tmp_path / "pids"
    script.write_text(_HANG_WITH_CHILD)
    declared = {"full": [sys.executable, str(script), str(pids), "{junit}"], **block}
    return make_repo(tmp_path / "repo", profile="class: internal\ntest: " + json.dumps(declared) + "\n"), pids


def _cli(*argv: str) -> tuple[int, dict | None, str]:
    """One real `clagentic-loadout test` process. A run id is the second plus the
    caller's pid, so several runs started in one second need separate callers."""
    done = subprocess.run(
        [sys.executable, "-m", "clagentic_loadout.repo_test.verb", *argv],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    return done.returncode, (json.loads(done.stdout) if done.stdout.strip() else None), done.stderr


def _wait_for_phase(run_id: str, phase: str) -> dict:
    """The run's summary once it reports *phase*; fails the test when it never does."""
    deadline = time.monotonic() + _WAIT
    while True:
        _, summary, _ = _cli("report", run_id, "--summary")
        if summary is not None and summary.get("phase") == phase:
            return summary
        assert time.monotonic() < deadline, f"run {run_id} never reached phase {phase}: {summary}"
        time.sleep(0.1)


def _wait_for_group_to_end(pgid: int) -> None:
    """A killed process stays a member of its group until it is reaped, which can
    be after `stop` returns. Fails the test when a member lives on."""
    deadline = time.monotonic() + _WAIT
    while not liveness.group_gone(pgid):
        assert time.monotonic() < deadline, f"process group {pgid} still has a member"
        time.sleep(0.02)


def _queued_behind_a_holder(tmp_path: Path) -> tuple[dict, dict, Path]:
    """A detached run of a hanging command, and a second detached run of the same
    checkout that waits for its lock, once it reads queued: both started summaries,
    and the pid file of the holder's command."""
    repo, pids = _hanging_repo(tmp_path)
    _, holder, _ = _cli("run", "full", "--detach", "--repo-root", str(repo))
    _wait_for_phase(holder["run_id"], store.PHASE_COMMAND)
    _, waiter, _ = _cli("run", "full", "--detach", "--repo-root", str(repo))
    _wait_for_phase(waiter["run_id"], store.PHASE_QUEUED)
    return holder, waiter, pids


def _live_processes(pids: Path) -> list[dict]:
    """Identities of the hanging command and its child, read once both are running."""
    deadline = time.monotonic() + _WAIT
    while not pids.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return [liveness.capture_identity(int(pid)) for pid in pids.read_text().split()]


@pytest.mark.parametrize(
    ("flag", "declared", "seconds", "source", "warns"),
    [
        (5, 100, 5, TIMEOUT_FROM_FLAG, False),
        (None, 100, 100, TIMEOUT_FROM_PROFILE, False),
        (None, 0.5, 0.5, TIMEOUT_FROM_PROFILE, False),
        (None, None, DEFAULT_TIMEOUT_SECONDS, TIMEOUT_FROM_DEFAULT, False),
        (5, "soon", 5, TIMEOUT_FROM_FLAG, False),
        *[
            (None, bad, DEFAULT_TIMEOUT_SECONDS, TIMEOUT_FROM_DEFAULT, True)
            for bad in (0, -3, "soon", True, float("nan"), float("inf"), [60], 10**400)
        ],
    ],
)
def test_the_effective_timeout_is_flag_then_profile_then_default(
    flag: float | None, declared: object, seconds: float, source: str, warns: bool
) -> None:
    timeout = resolve_timeout(flag, declared)

    assert (timeout.seconds, timeout.source) == (seconds, source)
    assert (timeout.warning is not None) == warns
    assert not warns or "test.timeout_seconds" in (timeout.warning or "")


def test_a_bad_profile_timeout_keeps_the_profile_valid_and_warns_at_run_start(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    block = {"full": [sys.executable, "runner.py", "{junit}"], "timeout_seconds": "soon"}
    assert parse_test_block(block).timeout_seconds == "soon"
    repo = make_repo(tmp_path / "repo", profile="class: internal\ntest: " + json.dumps(block) + "\n")

    code, summary, err = _call(capsys, "run", "full", "--repo-root", str(repo))

    assert code == exits.EXIT_OK
    assert summary["timeout"]["source"] == TIMEOUT_FROM_DEFAULT
    assert summary["timeout"]["seconds"] == DEFAULT_TIMEOUT_SECONDS == 14400
    assert "test.timeout_seconds" in err and "warning" in err


def test_a_detached_run_past_its_profile_timeout_reads_timed_out_and_leaves_nothing_running(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, pids = _hanging_repo(tmp_path, timeout_seconds=3)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    assert started["timeout"] == {"seconds": 3, "source": TIMEOUT_FROM_PROFILE}
    processes = _live_processes(pids)

    code, summary, _ = _call(capsys, "report", started["run_id"], "--wait", str(_WAIT))

    assert code == exits.EXIT_OK
    assert summary["state"] == store.STATE_TIMED_OUT
    assert summary["counts"]["collected"] == 0
    assert summary["timeout"] == {"seconds": 3, "source": TIMEOUT_FROM_PROFILE}
    assert "profile" in summary["problem"]
    assert not any(liveness.is_alive(identity) for identity in processes)


def test_stop_ends_the_supervisor_and_the_command_session_and_the_run_reads_stopped(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, pids = _hanging_repo(tmp_path)
    _, started, _ = _call(capsys, "run", "full", "--detach", "--repo-root", str(repo))
    processes = [liveness.capture_identity(started["pid"]), *_live_processes(pids)]
    assert all(liveness.is_alive(identity) for identity in processes)
    running = _wait_for_phase(started["run_id"], store.PHASE_COMMAND)
    command_group = running["processes"]["command"]["pid"]
    assert running["processes"]["supervisor"] == {"pid": started["pid"], "alive": True}
    assert running["processes"]["command"]["alive"] is True and os.getpgid(command_group) == command_group

    code, stopped, err = _call(capsys, "stop", started["run_id"])

    assert code == exits.EXIT_OK
    assert stopped["state"] == store.STATE_STOPPED
    assert stopped["stopped_by"] and stopped["stopped_at"]
    assert "stopped" in err
    assert not any(liveness.is_alive(identity) for identity in processes)
    # Its command group is gone as a whole, and the run's scratch goes with it.
    _wait_for_group_to_end(command_group)
    code, read, _ = _call(capsys, "report", started["run_id"], "--summary")
    assert (code, read["state"], read["counts"]) == (exits.EXIT_OK, store.STATE_STOPPED, None)
    assert read["scratch"]["removed"] is True
    # A second stop finds a terminal run and reports it, changing nothing.
    before = (reports / started["run_id"] / store.RESULT_FILE).read_bytes()
    assert _call(capsys, "stop", started["run_id"])[0] == exits.EXIT_OK
    assert (reports / started["run_id"] / store.RESULT_FILE).read_bytes() == before


def _end_run(run_id: str) -> None:
    """Best-effort cleanup of a run a test left going."""
    _cli("stop", run_id)


def test_a_run_queued_behind_another_says_so_and_stop_ends_it_without_touching_the_holder(
    tmp_path: Path, reports: Path
) -> None:
    holder, waiter, _ = _queued_behind_a_holder(tmp_path)
    try:
        code, queued, err = _cli("report", waiter["run_id"])
        assert code == exits.EXIT_OK
        assert (queued["state"], queued["phase"]) == (store.STATE_RUNNING, store.PHASE_QUEUED)
        assert queued["waiting_on"]["scope"] == "checkout" and queued["waiting_on"]["runs"] == [holder["run_id"]]
        assert queued["processes"]["supervisor"]["alive"] is True
        assert queued["processes"]["command"] == {"pid": None, "alive": None, "state": store.COMMAND_NOT_STARTED}
        # The text a reader sees beside the JSON names the run it waits on.
        assert f"waiting on run {holder['run_id']}" in err and "checkout lock" in err
        scratch = Path(json.loads((reports / waiter["run_id"] / store.SCRATCH_FILE).read_text())["path"])
        assert scratch.is_dir()

        code, stopped, _ = _cli("stop", waiter["run_id"])

        assert (code, stopped["state"]) == (exits.EXIT_OK, store.STATE_STOPPED)
        assert not liveness.is_alive(liveness.capture_identity(waiter["pid"]))
        assert not (reports / waiter["run_id"] / store.COMMAND_FILE).exists()
        assert stopped["scratch"]["removed"] is True and not scratch.exists()
        _, holder_now, _ = _cli("report", holder["run_id"])
        assert (holder_now["state"], holder_now["phase"]) == (store.STATE_RUNNING, store.PHASE_COMMAND)
    finally:
        _end_run(holder["run_id"])
        _end_run(waiter["run_id"])


# (seconds the waiter is given, whether the queued run is stopped, exit code, state printed)
@pytest.mark.parametrize(
    ("seconds", "stopped", "code", "state"),
    [(_WAIT, True, exits.EXIT_OK, store.STATE_STOPPED), (1.0, False, exits.EXIT_STILL_RUNNING, store.STATE_RUNNING)],
    ids=["stopped-before-it-starts", "limit-passes-in-the-queue"],
)
def test_wait_latest_follows_a_queued_run(
    tmp_path: Path, reports: Path, seconds: float, stopped: bool, code: int, state: str
) -> None:
    holder, waiter, _ = _queued_behind_a_holder(tmp_path)
    write_run(reports, "20260101T000000Z-10", repo_path=str((tmp_path / "repo").resolve()))
    report = start_waiter(tmp_path / "repo", seconds)
    try:
        assert waiting_for(report) == waiter["run_id"]
        if stopped:
            # TODO(lr-e7398c): held while `stop` runs, because `stop` writes its record only after
            # ending the processes and a reader polling in between records the run as interrupted.
            report.send_signal(signal.SIGSTOP)
            os.waitpid(report.pid, os.WUNTRACED)
            _cli("stop", waiter["run_id"])
            report.send_signal(signal.SIGCONT)
        out, err = report.communicate(timeout=60)
    finally:
        report.kill()
        _end_run(holder["run_id"])
        _end_run(waiter["run_id"])

    summary = json.loads(out)
    assert (report.returncode, summary["run_id"], summary["state"]) == (code, waiter["run_id"], state)
    if not stopped:
        # The line a reader sees at the limit says first that the run has not ended.
        line = err.splitlines()[-1]
        assert line.startswith(f"clagentic-loadout test: run {waiter['run_id']} is running; phase queued")


def test_a_run_killed_while_queued_reads_interrupted_with_no_command_and_its_scratch_is_reaped(
    tmp_path: Path, reports: Path
) -> None:
    holder, waiter, _ = _queued_behind_a_holder(tmp_path)
    try:
        scratch = Path(json.loads((reports / waiter["run_id"] / store.SCRATCH_FILE).read_text())["path"])
        os.kill(waiter["pid"], signal.SIGKILL)
        deadline = time.monotonic() + _WAIT
        while liveness.is_alive(liveness.capture_identity(waiter["pid"])) and time.monotonic() < deadline:
            time.sleep(0.05)

        _, read, _ = _cli("report", waiter["run_id"])

        assert read["state"] == store.STATE_INTERRUPTED
        assert read["processes"]["supervisor"]["alive"] is False
        assert read["processes"]["command"]["state"] == store.COMMAND_NOT_STARTED
        assert read["scratch"] == {"path": str(scratch), "removed": True, "problem": None}
        assert not scratch.exists()
    finally:
        _end_run(holder["run_id"])


def test_stop_ends_the_command_that_outlived_its_killed_supervisor_and_the_record_says_so(
    tmp_path: Path, reports: Path
) -> None:
    repo, pids = _hanging_repo(tmp_path)
    _, started, _ = _cli("run", "full", "--detach", "--repo-root", str(repo))
    running = _wait_for_phase(started["run_id"], store.PHASE_COMMAND)
    command_pid = running["processes"]["command"]["pid"]
    processes = _live_processes(pids)
    try:
        os.kill(started["pid"], signal.SIGKILL)
        deadline = time.monotonic() + _WAIT
        while liveness.is_alive(liveness.capture_identity(started["pid"])) and time.monotonic() < deadline:
            time.sleep(0.05)

        _, read, _ = _cli("report", started["run_id"])
        assert read["state"] == store.STATE_INTERRUPTED
        assert read["processes"]["supervisor"]["alive"] is False
        assert read["processes"]["command"]["alive"] is True and read["processes"]["command"]["pid"] == command_pid
        assert read["scratch"]["removed"] is False

        code, stopped, err = _cli("stop", started["run_id"])

        assert code == exits.EXIT_OK
        assert stopped["state"] == store.STATE_INTERRUPTED
        assert stopped["surviving_command"]["pid"] == command_pid and stopped["surviving_command"]["ended_by"]
        assert "surviving command was ended" in err
        _wait_for_group_to_end(command_pid)
        assert not any(liveness.is_alive(identity) for identity in processes)
        # On a loaded host a process of the ended group may not be reaped yet when
        # stop looks; the scratch is then kept and a later report removes it.
        deadline = time.monotonic() + _WAIT
        while True:
            _, again, _ = _cli("report", started["run_id"])
            if again["scratch"]["removed"] or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert again["scratch"]["removed"] is True
        assert again["surviving_command"] == stopped["surviving_command"] and "processes" not in again
    finally:
        for identity in processes:
            with contextlib.suppress(ProcessLookupError):
                os.kill(identity["pid"], signal.SIGKILL)


def _start_foreground(tmp_path: Path, reports: Path) -> tuple[subprocess.Popen[bytes], Path, list[int]]:
    """A foreground run of the hanging repository in a child process, once its command
    is running: the run, its directory, and the pids of the command and its child."""
    repo, pids = _hanging_repo(tmp_path)
    verb = subprocess.Popen(
        [sys.executable, "-m", "clagentic_loadout.repo_test.verb", "run", "full", "--repo-root", str(repo)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    command_pids = [int(pid) for pid in wait_for_file(pids).split()]
    run_dir = max(reports.iterdir(), key=lambda path: path.name)
    return verb, run_dir, command_pids


def test_a_foreground_run_that_is_terminated_ends_its_command_and_records_a_terminal_state(
    tmp_path: Path, reports: Path
) -> None:
    verb, run_dir, command_pids = _start_foreground(tmp_path, reports)
    try:
        os.kill(verb.pid, signal.SIGTERM)
        _, err = verb.communicate(timeout=_WAIT)
    finally:
        for pid in command_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    assert verb.returncode == 128 + signal.SIGTERM
    assert b"finished (interrupted)" in err
    assert all(pid_is_gone(pid) for pid in command_pids)
    result = json.loads((run_dir / store.RESULT_FILE).read_text())
    assert result["state"] == store.STATE_INTERRUPTED and "SIGTERM" in result["problem"]


def test_a_foreground_run_whose_process_was_killed_reads_interrupted_like_a_detached_one(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_unfinished_run(reports, "20260101T000000Z-1", "/repos/alpha", alive=False)
    detached_code, detached, _ = _call(capsys, "report", "20260101T000000Z-1")
    verb, run_dir, command_pids = _start_foreground(tmp_path, reports)
    # SIGKILL runs no cleanup: the run has no result, and its recorded process is gone.
    os.kill(verb.pid, signal.SIGKILL)
    verb.communicate(timeout=_WAIT)
    try:
        code, summary, _ = _call(capsys, "report", run_dir.name)
    finally:
        for pid in command_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    assert (code, summary["state"]) == (detached_code, detached["state"]) == (exits.EXIT_OK, store.STATE_INTERRUPTED)
    assert code != exits.EXIT_BAD_RUN_ID


def test_a_foreground_run_reads_phase_command_with_its_live_command_pid_mid_run(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The same entry point `loadout-push` runs for a verify check: `test run` with no --detach.
    verb, run_dir, command_pids = _start_foreground(tmp_path, reports)
    try:
        code, summary, _ = _call(capsys, "report", run_dir.name, "--summary")
    finally:
        verb.kill()
        verb.communicate(timeout=_WAIT)
        for pid in command_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    assert (code, summary["state"], summary["phase"]) == (exits.EXIT_OK, store.STATE_RUNNING, store.PHASE_COMMAND)
    command = summary["processes"]["command"]
    assert (command["pid"], command["alive"], command["state"]) == (command_pids[0], True, "running")


def test_a_killed_foreground_run_names_its_command_and_does_not_say_it_was_unrecorded(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verb, run_dir, command_pids = _start_foreground(tmp_path, reports)
    os.kill(verb.pid, signal.SIGKILL)
    verb.communicate(timeout=_WAIT)
    try:
        code, summary, _ = _call(capsys, "report", run_dir.name, "--summary")
    finally:
        for pid in command_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    assert (code, summary["state"]) == (exits.EXIT_OK, store.STATE_INTERRUPTED)
    assert summary["processes"]["command"]["pid"] == command_pids[0]
    assert "was not recorded" not in json.dumps(summary)


@pytest.mark.parametrize("state", [store.STATE_COMPLETE, store.STATE_UNRUNNABLE, store.STATE_TIMED_OUT, store.STATE_STOPPED])
def test_stop_on_a_run_that_has_ended_prints_its_state_and_changes_nothing(
    reports: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    run_dir = write_run(reports, "20260101T000000Z-1", state=state)
    before = {path.name: path.read_bytes() for path in run_dir.iterdir()}

    code, summary, _ = _call(capsys, "stop", "20260101T000000Z-1")

    assert (code, summary["state"]) == (exits.EXIT_OK, state)
    assert {path.name: path.read_bytes() for path in run_dir.iterdir()} == before


def test_stop_on_an_interrupted_run_prints_interrupted_and_writes_no_result(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_unfinished_run(reports, "20260101T000000Z-1", "/repos/alpha", alive=False)

    code, summary, _ = _call(capsys, "stop", "20260101T000000Z-1")

    assert (code, summary["state"]) == (exits.EXIT_OK, store.STATE_INTERRUPTED)
    assert not (reports / "20260101T000000Z-1" / store.RESULT_FILE).exists()


@pytest.mark.parametrize("run_id", ["latest", "../x", "20260101T000000Z-1"])
def test_stop_refuses_a_bad_or_unknown_run_id(
    reports: Path, capsys: pytest.CaptureFixture[str], run_id: str
) -> None:
    reports.mkdir()

    code, out, err = _call(capsys, "stop", run_id)

    assert (code, out) == (exits.EXIT_BAD_RUN_ID, None)
    assert run_id in err


def test_stop_will_not_signal_a_run_started_by_another_user(
    reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_unfinished_run(reports, "20260101T000000Z-1", "/repos/alpha", alive=True)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(reports).st_uid + 1)

    code, out, err = _call(capsys, "stop", "20260101T000000Z-1")

    assert (code, out) == (exits.EXIT_REPO_MISMATCH, None)
    assert "another user" in err
    assert not (reports / "20260101T000000Z-1" / store.RESULT_FILE).exists()


def test_stop_never_signals_a_supervisor_pid_that_no_longer_matches_its_identity(
    reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_unfinished_run(reports, "20260101T000000Z-1", "/repos/alpha", alive=True)
    signalled: list[int] = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signalled.append(pid))

    def pid_recycled_after_the_run_was_read(*_args: object) -> list:
        monkeypatch.setattr(liveness, "is_alive", lambda _identity: False)
        return []

    monkeypatch.setattr(stop_cmd, "_command_groups", pid_recycled_after_the_run_was_read)

    _call(capsys, "stop", "20260101T000000Z-1")

    assert signalled == []


@pytest.mark.parametrize("stale_record", [False, True], ids=["no-record", "dead-recorded-command"])
def test_stop_ends_a_supervisor_that_never_recorded_its_command_and_reports_it_unidentified(
    reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, stale_record: bool
) -> None:
    monkeypatch.setattr(stop_cmd, "_SETTLE_SECONDS", 0.5)
    write_unfinished_run(reports, "20260101T000000Z-1", "/repos/alpha", alive=False)
    supervisor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    try:
        run_dir = reports / "20260101T000000Z-1"
        provenance = json.loads((run_dir / store.PROVENANCE_FILE).read_text())
        provenance[store.PROCESS_KEY] = {**liveness.capture_identity(supervisor.pid), "mode": "full"}
        (run_dir / store.PROVENANCE_FILE).write_text(json.dumps(provenance))
        if stale_record:
            # A prepare step that has exited: the record names a process that is gone.
            prepare = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
            identity = liveness.capture_identity(prepare.pid)
            prepare.wait()
            (run_dir / store.COMMAND_FILE).write_text(json.dumps(identity))

        code, out, err = _call(capsys, "stop", "20260101T000000Z-1")

        assert (code, out) == (exits.EXIT_REPO_MISMATCH, None)
        assert "could not be identified" in err
        assert supervisor.wait(timeout=_WAIT) != 0
        assert not (run_dir / store.RESULT_FILE).exists()
    finally:
        supervisor.kill()
        supervisor.wait()


@pytest.mark.parametrize("state", [store.STATE_TIMED_OUT, store.STATE_STOPPED])
def test_timed_out_and_stopped_runs_are_terminal_for_wait_and_never_latest_or_sha(
    reports: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    write_run(reports, "20260101T000000Z-1", head_sha=_SHA_OLD)
    write_run(reports, "20260101T000001Z-1", head_sha=_SHA_NEW, state=state)

    before = time.monotonic()
    code, waited, _ = _call(capsys, "report", "20260101T000001Z-1", "--wait", "10")
    assert (code, waited["state"]) == (exits.EXIT_OK, state)
    assert time.monotonic() - before < 5

    code, latest, _ = _call(capsys, "report", "latest", "--repo", "alpha")
    assert (code, latest["run_id"]) == (exits.EXIT_OK, "20260101T000000Z-1")
    code, _, err = _call(capsys, "report", "--sha", _SHA_NEW)
    assert code == exits.EXIT_SHA_NO_MATCH


@pytest.mark.parametrize("state", [store.STATE_TIMED_OUT, store.STATE_STOPPED])
def test_failing_ids_and_diff_treat_the_new_states_as_having_no_results(
    reports: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    write_run(reports, "20260101T000000Z-1")
    write_run(reports, "20260101T000001Z-1", state=state)

    code, out, _ = _call(capsys, "report", "20260101T000001Z-1", "--failing-ids")
    assert (code, out) == (exits.EXIT_DIFF_REFUSED, None)
    code, out, _ = _call(capsys, "report", "20260101T000000Z-1", "--diff", "20260101T000001Z-1")
    assert (code, out) == (exits.EXIT_DIFF_REFUSED, None)
