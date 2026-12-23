"""Concurrent `test run` invocations: the per-checkout lock, the per-host bound on full
runs, and the optional `test.prepare_when` skip of the prepare step.

The concurrency rows start real `clagentic-loadout test run` processes against temp
repositories whose prepare step rebuilds a directory the test command reads."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from _repo_test_support import git, make_repo, profile_text, wait_for_file

from clagentic_loadout.repo_test import detach, exits, liveness, locks, store
from clagentic_loadout.repo_test.spec import TestBlockError, parse_test_block
from clagentic_loadout.repo_test.verb import main

pytestmark = pytest.mark.usefixtures("processes_ended")

_SRC = str(Path(__file__).resolve().parents[1] / "src")

# Rebuilds `built/` from scratch, slowly, so a run that read it meanwhile would see it half built.
_PREPARE = (
    "import os, shutil, time\n"
    "open('prepare-started.txt', 'w').write('1')\n"
    "if os.path.exists('prepare-fails.txt'):\n"
    "    raise SystemExit(1)\n"
    "shutil.rmtree('built', ignore_errors=True)\n"
    "time.sleep(float(open('prepare-pause.txt').read()))\n"
    "os.makedirs('built')\n"
    "open('built/ok', 'w').write('x')\n"
    "open('prepared-count.txt', 'a').write('x\\n')\n"
)
# Fails unless `built/ok` is there before and after its pause.
_COMMAND = (
    "import os, sys, time\n"
    # Read before the marker is written: a test may rewrite the file once it sees the marker.
    "pause = float(open('command-pause.txt').read())\n"
    "open('command-started.txt', 'w').write(str(os.getpid()))\n"
    "needs_build = os.path.exists('needs-build.txt')\n"
    "ok = (not needs_build) or os.path.exists('built/ok')\n"
    # A run held for a test to release (a `release.txt` beside it) instead of for a fixed time.
    "end = time.monotonic() + pause\n"
    "while time.monotonic() < end and not os.path.exists('release.txt'):\n"
    "    time.sleep(0.05)\n"
    "ok = ok and ((not needs_build) or os.path.exists('built/ok'))\n"
    "case = '' if ok else '<failure message=\"half built\"/>'\n"
    "open(sys.argv[1], 'w').write(f'<testsuite><testcase classname=\"a\" name=\"t\">{case}</testcase></testsuite>')\n"
)


def _repo(
    root: Path,
    *,
    prepare_pause: float | None = None,
    command_pause: float = 0.0,
    prepare_when: list[str] | None = None,
) -> Path:
    root.mkdir(parents=True)
    (root / "prepare.py").write_text(_PREPARE)
    (root / "command.py").write_text(_COMMAND)
    (root / "prepare-pause.txt").write_text(str(prepare_pause or 0))
    (root / "command-pause.txt").write_text(str(command_pause))
    keys: dict[str, list[str]] = {"full": [sys.executable, str(root / "command.py"), "{junit}"]}
    if prepare_pause is not None:
        # Only a repository that declares the prepare step has a build the command needs.
        (root / "needs-build.txt").write_text("1")
        keys["prepare"] = [sys.executable, str(root / "prepare.py")]
    if prepare_when is not None:
        keys["prepare_when"] = prepare_when
    return make_repo(root, profile=profile_text(**keys))


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [_SRC, os.environ.get("PYTHONPATH", "")])))
    monkeypatch.delenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, raising=False)
    monkeypatch.delenv(locks.LOCK_WAIT_ENV_VAR, raising=False)
    return root


def _start(repo: Path, *args: str, mode: tuple[str, ...] = ("full",)) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "clagentic_loadout.repo_test.verb", "run", *mode, "--repo-root", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(os.environ),
    )


def _finish(proc: subprocess.Popen[str], timeout: float = 60.0) -> tuple[int, dict]:
    out, err = proc.communicate(timeout=timeout)
    assert out.strip(), err
    return proc.returncode, json.loads(out)


def test_two_runs_in_one_checkout_serialize_and_the_second_records_its_wait(
    tmp_path: Path, reports: Path
) -> None:
    # The first run's command is held until released below, so it holds the lock for as long
    # as the second run needs to be seen queued behind it.
    repo = _repo(tmp_path / "repo", prepare_pause=1.0, command_pause=120.0)
    first = _start(repo)
    wait_for_file(repo / "command-started.txt")
    (repo / "command-pause.txt").write_text("0")
    second = _start(repo)
    try:
        _until_a_run_is_queued(reports)
    finally:
        (repo / "release.txt").write_text("1")

    (code_a, a), (code_b, b) = _finish(first), _finish(second)

    # A prepare that rebuilds `built/` while the other run's command reads it would fail one of them.
    assert (code_a, code_b) == (exits.EXIT_OK, exits.EXIT_OK)
    assert (a["state"], b["state"]) == ("complete", "complete")
    assert a["counts"]["failed"] == b["counts"]["failed"] == 0
    assert a["waited_seconds"] < 0.5
    assert b["waited_seconds"] > 0 and _ended_after(b, a)


def _until_a_run_is_queued(reports: Path, seconds: float = 60.0) -> str:
    """The id of a run under *reports* that is waiting for a lock, once there is one."""
    deadline = time.monotonic() + seconds
    while True:
        for name in sorted(path.name for path in reports.glob("2*")):
            try:
                run = store.load_run(reports, name, persist_interrupted=False)
            except store.StoreError:
                continue
            if run.result.get("phase") == store.PHASE_QUEUED:
                return name
        assert time.monotonic() < deadline, f"no run under {reports} was ever queued"
        time.sleep(0.1)


def _ended_after(later: dict, earlier: dict) -> bool:
    """Whether the run summary *later* finished no sooner than *earlier*, from the
    recorded finish times: an ordering that holds however slow the host is."""
    return datetime.fromisoformat(later["finished_at"]) >= datetime.fromisoformat(earlier["finished_at"])


def _verb(*argv: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "clagentic_loadout.repo_test.verb", *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        env=dict(os.environ),
    )


def _verb_json(*argv: str) -> tuple[int, dict]:
    return _finish(_verb(*argv))


def _until_phase(run_id: str, phase: str, seconds: float = 20.0) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        _, summary = _verb_json("report", run_id, "--summary")
        if summary.get("phase") == phase:
            return summary
        assert time.monotonic() < deadline, f"run {run_id} never reached {phase}: {summary}"
        time.sleep(0.1)


def _until_waited(run_id: str, seconds: float, limit: float = 60.0) -> dict:
    """The summary of a queued run once its recorded wait has lasted *seconds*."""
    deadline = time.monotonic() + limit
    while True:
        _, summary = _verb_json("report", run_id, "--summary")
        waiting = summary.get("waiting_on") or {}
        if (waiting.get("waited_seconds") or 0) >= seconds:
            return summary
        assert time.monotonic() < deadline, f"run {run_id} never waited {seconds} seconds: {summary}"
        time.sleep(0.1)


def test_a_detached_run_waiting_on_a_lock_is_queued_and_report_wait_returns_only_with_its_result(
    tmp_path: Path, reports: Path
) -> None:
    # Held until released below, so how slow the host is cannot end the hold early.
    repo = _repo(tmp_path / "repo", command_pause=120.0)
    holder = _start(repo)
    wait_for_file(repo / "command-started.txt")
    (repo / "command-pause.txt").write_text("0")
    _, queued = _verb_json("run", "full", "--detach", "--repo-root", str(repo))
    waiting = _until_phase(queued["run_id"], store.PHASE_QUEUED)
    # The holder wrote its record when it took the lock; it names the holder's run.
    holder_id = waiting["waiting_on"]["runs"]
    assert len(holder_id) == 1 and waiting["waiting_on"]["scope"] == "checkout"

    reader = _verb("report", queued["run_id"], "--wait", "60")
    still_waiting = reader.poll() is None
    (repo / "release.txt").write_text("1")
    (code_h, held), (code, final) = _finish(holder), _finish(reader)

    assert still_waiting
    assert held["run_id"] == holder_id[0] and code_h == exits.EXIT_OK
    assert (code, final["state"]) == (exits.EXIT_OK, "complete")
    # The queued run's command could only end after the holder released the lock.
    assert _ended_after(final, held)
    # A finished run carries no queue fields, and the holder record is gone with the lock.
    assert "phase" not in final and "waiting_on" not in final
    assert list(locks._locks_path(reports).glob("*.holder")) == []


def test_a_lock_held_without_a_holder_record_is_waited_on_by_nobody_named(tmp_path: Path, reports: Path) -> None:
    repo = _repo(tmp_path / "repo")
    held = locks.Held()
    locks.acquire_checkout(held, reports, repo, None)
    try:
        _, queued = _verb_json("run", "full", "--detach", "--repo-root", str(repo))
        waiting = _until_phase(queued["run_id"], store.PHASE_QUEUED)
    finally:
        held.release()
    final_code, final = _verb_json("report", queued["run_id"], "--wait", "30")

    assert waiting["waiting_on"]["runs"] is None and waiting["waiting_on"]["scope"] == "checkout"
    assert (final_code, final["state"]) == (exits.EXIT_OK, "complete")


# holder record, then who a waiter names ("self" is this test process, which is alive)
_HOLDER_ROWS = [
    pytest.param({"run_id": "r-1"}, "alive", ["r-1"], id="live-holder-is-named"),
    pytest.param({"run_id": "r-1"}, "dead", [], id="dead-holder-is-stale"),
    pytest.param({"pid": 1}, "alive", [], id="record-without-run-id-names-nobody"),
    pytest.param(None, "alive", [], id="no-record-names-nobody"),
]


@pytest.mark.parametrize("record,process,expected", _HOLDER_ROWS)
def test_only_a_live_recorded_holder_is_named(
    tmp_path: Path, record: dict | None, process: str, expected: list[str]
) -> None:
    lock = tmp_path / "checkout-x.lock"
    if record is not None:
        identity = liveness.capture_identity(os.getpid()) if process == "alive" else {"pid": 2**30}
        lock.with_suffix(locks.HOLDER_SUFFIX).write_text(json.dumps({**identity, **record}))

    assert locks.live_holders([lock]) == expected


def test_runs_in_different_checkouts_do_not_wait(tmp_path: Path, reports: Path) -> None:
    repos = [_repo(tmp_path / name, prepare_pause=1.0, command_pause=0.5) for name in ("one", "two")]
    procs = [_start(repo) for repo in repos]

    results = [_finish(proc) for proc in procs]

    for code, summary in results:
        assert (code, summary["state"]) == (exits.EXIT_OK, "complete")
        assert summary["waited_seconds"] < 0.5
        assert summary["host_waited_seconds"] < 0.5


# A `holder` run in repo one is held until the test releases it; with `hold_checkout` the test
# itself holds the one host slot and the waiter's checkout lock, and gives the slot up once the
# waiter is queued on it, so the waiter then waits on the checkout lock until its budget runs
# out. The waiter runs in repo two. Columns: host slots, holder, hold checkout, waiter command
# pause, waiter --timeout, lock wait budget, the waiter's state and exit code (none: not
# asserted), fragments of its problem, and whether it runs detached and is read while queued.
# Nothing is released on a clock: a wait is released by what the recorded queue shows, and its
# length is asserted as the recorded waited seconds or an ordering of recorded finish times,
# never as a wall-clock floor.
_WAIT_ROWS = [
    pytest.param(
        "1", True, False, 0.0, "2", None, "complete", None, [], True,
        id="a-wait-longer-than-the-timeout-queues-names-its-holder-and-then-runs",
    ),
    pytest.param(
        "1", True, False, 30.0, "1", None, "timed_out", None,
        ["the command timed out after 1 seconds"], True,
        id="the-timeout-still-bounds-the-command-after-a-long-wait",
    ),
    pytest.param(
        "1", True, False, 0.0, "900", "1", "not_started", exits.EXIT_UNRUNNABLE,
        ["the tests were not run", "the host lock", "budget of 1 seconds"], False,
        id="a-wait-past-the-budget-never-started",
    ),
    pytest.param(
        "1", False, True, 0.0, "900", "20", "not_started", None,
        ["the tests were not run", "the checkout lock", "budget of 20 seconds", "after waiting 20."], True,
        id="a-wait-spent-on-the-slot-and-then-the-checkout-lock-is-reported-whole",
    ),
]


@pytest.mark.parametrize(
    "slots,holder,hold_checkout,waiter_pause,timeout,budget,state,code,fragments,detach",
    _WAIT_ROWS,
)
def test_a_run_waiting_for_a_lock_is_charged_to_its_wait_budget_not_its_timeout(
    tmp_path: Path,
    reports: Path,
    monkeypatch: pytest.MonkeyPatch,
    slots: str,
    holder: bool,
    hold_checkout: bool,
    waiter_pause: float,
    timeout: str,
    budget: str | None,
    state: str,
    code: int | None,
    fragments: list[str],
    detach: bool,
) -> None:
    monkeypatch.setenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, slots)
    if budget is not None:
        monkeypatch.setenv(locks.LOCK_WAIT_ENV_VAR, budget)
    waiter_repo = _repo(tmp_path / "two", command_pause=waiter_pause)
    holder_repo = _repo(tmp_path / "one", command_pause=120.0)
    holder_proc = None
    if holder:
        holder_proc = _start(holder_repo)
        wait_for_file(holder_repo / "command-started.txt")
    held_slot, held_checkout = locks.Held(), locks.Held()
    try:
        if hold_checkout:
            locks.acquire_host_slot(held_slot, reports, int(slots), None)
            locks.acquire_checkout(held_checkout, reports, waiter_repo.resolve(), None)
        if detach:
            _, queued = _verb_json(
                "run", "full", "--detach", "--timeout", timeout, "--repo-root", str(waiter_repo)
            )
            waiting = _until_phase(queued["run_id"], store.PHASE_QUEUED)
            if budget is None:
                # The wait is shown to outlast the run's own timeout by its recorded length.
                _until_waited(queued["run_id"], float(timeout) + 0.5)
            held_slot.release()
            (holder_repo / "release.txt").write_text("1")
            held = _finish(holder_proc)[1] if holder_proc is not None else None
            got_code, waiter = _verb_json("report", queued["run_id"], "--wait", "60")
            if held is not None:
                named = waiting["waiting_on"]["holders"]
                assert [item["run_id"] for item in named] == [held["run_id"]]
                assert named[0]["repo"] == "one" and named[0]["started_at"] == held["started_at"]
                assert waiting["waiting_on"]["waited_seconds"] is not None
        else:
            got_code, waiter = _finish(_start(waiter_repo, "--timeout", timeout))
            (holder_repo / "release.txt").write_text("1")
            held = _finish(holder_proc)[1] if holder_proc is not None else None
    finally:
        # Whatever failed above, the holder must not outlive the test.
        (holder_repo / "release.txt").write_text("1")
        held_slot.release()
        held_checkout.release()

    assert waiter["state"] == state and (code is None or got_code == code)
    for fragment in fragments:
        assert fragment in waiter["problem"]
    if state != "not_started":
        # The command could only start, and so only end, after the holder let go.
        assert _ended_after(waiter, held)
        return
    assert waiter["counts"]["collected"] == 0
    _, record = _verb_json("report", waiter["run_id"], "--summary")
    wait = record["lock_wait"]
    assert wait["budget_seconds"] == float(budget)
    # The record keeps the keys it has without a queue; the position is not added to it.
    assert set(wait) == {
        "scope", "waited_seconds", "host_waited_seconds", "checkout_waited_seconds", "budget_seconds", "holders"
    }
    # The total covers the time between the waits too; the allowance is for rounding each value.
    assert wait["waited_seconds"] >= wait["host_waited_seconds"] + wait["checkout_waited_seconds"] - 0.002
    assert wait["waited_seconds"] >= float(budget)
    # Both waits were real: the host slot was waited on, and so was the checkout lock when it expired there.
    assert wait["host_waited_seconds"] > 0 and (wait["scope"] != "checkout" or wait["checkout_waited_seconds"] > 0)
    # The readers that need results refuse the run, and `latest` never selects it.
    reader = _verb("report", waiter["run_id"], "--failing-ids")
    reader.communicate(timeout=60)
    assert reader.returncode == exits.EXIT_DIFF_REFUSED
    latest = _verb("report", "latest", "--repo", str(waiter_repo))
    latest.communicate(timeout=60)
    assert latest.returncode == exits.EXIT_NO_RUNS


def test_an_expired_wait_counts_the_time_between_the_two_locks(
    tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # In process, so that a delay can be put between the host slot and the checkout lock.
    monkeypatch.setenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, "1")
    monkeypatch.setenv(locks.LOCK_WAIT_ENV_VAR, "1")
    repo = _repo(tmp_path / "repo")
    take_slot = locks.acquire_host_slot

    def slow_after_the_slot(*args: object, **kwargs: object) -> float:
        waited = take_slot(*args, **kwargs)
        time.sleep(0.4)
        return waited

    held = locks.Held()
    locks.acquire_checkout(held, reports, repo.resolve(), None)
    monkeypatch.setattr(locks, "acquire_host_slot", slow_after_the_slot)
    try:
        code = main(["run", "full", "--repo-root", str(repo)])
    finally:
        held.release()
    wait = json.loads(capsys.readouterr().out)["lock_wait"]

    assert (code, wait["scope"]) == (exits.EXIT_UNRUNNABLE, "checkout")
    assert wait["waited_seconds"] >= 1.0


def _without_recorded_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hand the supervisor a job that does not hold the state recorded at the start."""
    job_of = detach._job_of

    def job(prepared):
        return json.dumps({k: v for k, v in json.loads(job_of(prepared)).items() if k != "recorded"})

    monkeypatch.setattr(detach, "_job_of", job)


# What happens to the checkout of a detached run while it is queued behind a held host slot:
# removed, or moved on to another commit. A removed checkout, or a moved head under
# --expect-head, ends the run without spawning and names what it found; without it the run
# goes on and records that its tree is not the one prepared. A supervisor that was not given
# the state recorded at the start records the same. Columns: the change, whether
# --expect-head is given, the state, fragments of the problem.
_CHANGED_WHILE_QUEUED_ROWS = [
    pytest.param(
        "remove", True, "not_started", ["no longer exists", "repo"],
        id="a-removed-checkout-is-named-not-the-sandbox",
    ),
    pytest.param(
        "move-head", True, "not_started", ["expected head", "is now at"],
        id="a-moved-head-names-expected-and-found",
    ),
    pytest.param(
        "move-head", False, "complete", ["HEAD moved", "seen after the locks were taken"],
        id="a-moved-head-with-none-expected-marks-the-run-dirty",
    ),
    pytest.param(
        "lose-recorded-state", False, "complete",
        ["recorded at the start is not known", "seen after the locks were taken"],
        id="a-job-without-the-recorded-state-is-never-clean",
    ),
]


@pytest.mark.parametrize("change,expect,state,fragments", _CHANGED_WHILE_QUEUED_ROWS)
def test_a_checkout_changed_while_its_run_waits_for_the_host_slot_is_never_recorded_clean(
    tmp_path: Path,
    reports: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    expect: bool,
    state: str,
    fragments: list[str],
) -> None:
    monkeypatch.setenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, "1")
    repo = _repo(tmp_path / "repo")
    # A run prepared clean: everything committed, the command's marker ignored.
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("command-started.txt\n")
    git(repo, "add", "command.py", "prepare.py", "command-pause.txt", "prepare-pause.txt")
    git(repo, "commit", "-q", "-m", "chore: commit the rest")
    expected = git(repo, "rev-parse", "HEAD")
    held_slot = locks.Held()
    locks.acquire_host_slot(held_slot, reports, 1, None)
    try:
        flags = ["--expect-head", expected] if expect else []
        argv = ["run", "full", "--detach", *flags, "--repo-root", str(repo)]
        if change == "lose-recorded-state":
            # In process, so that the job can be changed; the supervisor is its own process.
            _without_recorded_state(monkeypatch)
            assert main(argv) == exits.EXIT_OK
            queued = json.loads(capsys.readouterr().out)
        else:
            _, queued = _verb_json(*argv)
        assert queued["dirty"] is False
        _until_phase(queued["run_id"], store.PHASE_QUEUED)
        if change == "remove":
            shutil.rmtree(repo)
        elif change == "move-head":
            git(repo, "commit", "-q", "--allow-empty", "-m", "chore: move head")
    finally:
        held_slot.release()
    _, final = _verb_json("report", queued["run_id"], "--wait", "60")

    assert final["state"] == state
    for fragment in fragments:
        assert fragment in final["problem"]
    assert "bwrap" not in final["problem"] and "command not found" not in final["problem"]
    if state == "complete":
        assert final["dirty"] is True and final["counts"]["failed"] == 0
        return
    assert final["counts"]["collected"] == 0
    if change == "move-head":
        assert expected[:12] in final["problem"] and git(repo, "rev-parse", "HEAD") in final["problem"]
        assert not (repo / "command-started.txt").exists()


_BUDGET_CONFIG ="test:\n  lock_wait_seconds: {value}\n"
_BUDGET_ROWS = [
    # env, config text, expected (seconds, source) or an error fragment
    (None, None, (None, "default")),
    ("30", None, (30.0, "environment")),
    ("0", _BUDGET_CONFIG.format(value=5), (None, "environment")),
    ("", _BUDGET_CONFIG.format(value=2.5), (2.5, "config")),
    (None, _BUDGET_CONFIG.format(value=0), (None, "config")),
    (None, _BUDGET_CONFIG.format(value="soon"), "'soon' from the test.lock_wait_seconds key of the user config"),
    (None, _BUDGET_CONFIG.format(value="true"), "True from the test.lock_wait_seconds key"),
    ("-1", _BUDGET_CONFIG.format(value=4), f"'-1' from the {locks.LOCK_WAIT_ENV_VAR} environment variable"),
    ("nan", None, f"'nan' from the {locks.LOCK_WAIT_ENV_VAR} environment variable"),
    ("inf", None, f"'inf' from the {locks.LOCK_WAIT_ENV_VAR} environment variable"),
]


@pytest.mark.parametrize("env_value,config_text,expected", _BUDGET_ROWS)
def test_the_lock_wait_budget_comes_from_the_environment_then_the_user_config_then_no_bound(
    tmp_path: Path,
    reports: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env_value: str | None,
    config_text: str | None,
    expected: object,
) -> None:
    if config_text is not None:
        (tmp_path / "config.yaml").write_text(config_text)
    env = {} if env_value is None else {locks.LOCK_WAIT_ENV_VAR: env_value}

    if not isinstance(expected, str):
        assert locks.lock_wait_budget(env, config_root=tmp_path) == expected
        return
    with pytest.raises(locks.LockWaitBudgetError) as caught:
        locks.lock_wait_budget(env, config_root=tmp_path)
    assert expected in str(caught.value)
    if env_value:
        # The same malformed value refuses a run before anything is recorded.
        monkeypatch.setenv(locks.LOCK_WAIT_ENV_VAR, env_value)
        code = main(["run", "files", "test_good.py", "--repo-root", str(_repo(tmp_path / "repo"))])
        assert code == exits.EXIT_USAGE and expected in capsys.readouterr().err
        assert not reports.exists() or not any(reports.glob("2*"))


def test_the_lock_is_released_when_its_holder_is_killed(tmp_path: Path, reports: Path) -> None:
    repo = _repo(tmp_path / "repo", command_pause=30.0)
    holder = _start(repo)
    command_pid = int(wait_for_file(repo / "command-started.txt"))
    (repo / "command-pause.txt").write_text("0")
    try:
        holder.kill()
        holder.communicate(timeout=30)

        code, waiter = _finish(_start(repo))
    finally:
        # The command runs in a session of its own, so it outlives its killed supervisor.
        try:
            os.kill(command_pid, 9)
        except ProcessLookupError:
            pass

    assert (code, waiter["state"]) == (exits.EXIT_OK, "complete")
    assert waiter["waited_seconds"] < 5.0


def test_a_full_run_waits_for_the_host_slot_and_a_files_run_does_not(
    tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, "1")
    # The first run holds the slot until released below.
    first_repo = _repo(tmp_path / "one", command_pause=120.0)
    second_repo = _repo(tmp_path / "two")
    third_repo = _repo(tmp_path / "three")
    first = _start(first_repo)
    wait_for_file(first_repo / "command-started.txt")
    second = _start(second_repo)

    try:
        files_code, files = _finish(_start(third_repo, "test_good.py", mode=("files",)))
        first_still_running = first.poll() is None
        _until_a_run_is_queued(reports)
    finally:
        (first_repo / "release.txt").write_text("1")
    (code_a, a), (code_b, b) = _finish(first), _finish(second)

    assert first_still_running
    assert (files_code, files["state"]) == (exits.EXIT_OK, "complete")
    assert "host_waited_seconds" not in files and files["waited_seconds"] < 0.5
    assert (code_a, code_b) == (exits.EXIT_OK, exits.EXIT_OK)
    assert a["host_waited_seconds"] < 0.5
    assert b["host_waited_seconds"] > 0 and _ended_after(b, a)


def test_a_host_bound_of_zero_waits_for_nothing(tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, "0")
    repos = [_repo(tmp_path / name, command_pause=1.0) for name in ("one", "two", "three")]
    procs = [_start(repo) for repo in repos]

    results = [_finish(proc) for proc in procs]

    for code, summary in results:
        assert (code, summary["state"]) == (exits.EXIT_OK, "complete")
        assert "host_waited_seconds" not in summary
    # An unbounded host takes no ticket, so the queue was never made.
    assert not _queue_dir(reports).exists()


def _queue_dir(reports: Path) -> Path:
    return reports.parent / f"{reports.name}{locks.LOCKS_DIR_SUFFIX}" / locks.QUEUE_DIR


def _tickets(reports: Path) -> list[Path]:
    queue = _queue_dir(reports)
    return sorted(queue.glob(f"{locks.TICKET_PREFIX}*")) if queue.is_dir() else []


def _until(condition, what: str, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"never saw {what}"
        time.sleep(0.02)


# Takes the one host slot, records its label in the order log, keeps the slot until a
# `release-<label>` file appears, then lets go. Every change to the runs queued ahead of it
# is appended to `seen-<label>`; with a wait budget (a fifth argument, seconds) a wait that
# runs out leaves `expired-<label>` and no slot. A sixth argument, `fixed-pause`, keeps the
# pause between passes at its starting value, as a release without the growing pause waits.
_QUEUE_WORKER = (
    "import json, os, sys, time\n"
    "from pathlib import Path\n"
    "from clagentic_loadout.repo_test import locks\n"
    "reports, label, log = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])\n"
    "budget = float(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] else None\n"
    "if sys.argv[5:] == ['fixed-pause']:\n"
    "    locks._POLL_CAP_SECONDS = locks._POLL_SECONDS\n"
    "def on_wait(scope, holders, ahead):\n"
    "    fd = os.open(log.parent / ('seen-' + label), os.O_WRONLY | os.O_APPEND | os.O_CREAT)\n"
    "    os.write(fd, (json.dumps(ahead) + '\\n').encode())\n"
    "    os.close(fd)\n"
    "held = locks.Held()\n"
    "deadline = None if budget is None else time.monotonic() + budget\n"
    "try:\n"
    "    locks.acquire_host_slot(held, reports, 1, deadline, holder={'run_id': label}, on_wait=on_wait)\n"
    "except locks.LockWaitTimeout:\n"
    "    (log.parent / ('expired-' + label)).write_text('1')\n"
    "    raise SystemExit(0)\n"
    "fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)\n"
    "os.write(fd, (label + '\\n').encode())\n"
    "os.close(fd)\n"
    "while not (log.parent / ('release-' + label)).exists():\n"
    "    time.sleep(0.02)\n"
    "held.release()\n"
)

def _ticket_numbers(reports: Path) -> dict[str, int]:
    """Each queued run's ticket number, by label."""
    return {
        json.loads(ticket.read_text())["run_id"]: locks._ticket_seq(ticket) for ticket in _tickets(reports)
    }


# Labels in the order they ask for the slot, the one killed while it waits (or None), the
# order the slot is then granted in (None: the order of their ticket numbers), whether
# they all start at once, with no wait between starts, and which of them wait with a fixed pause.
_QUEUE_ROWS = [
    pytest.param(["A", "B", "C"], None, ["A", "B", "C"], False, (), id="arrival-order-kept"),
    pytest.param(["A", "B", "C"], "A", ["B", "C"], False, (), id="dead-waiter-skipped-and-cleaned-up"),
    pytest.param(["A", "B", "C"], "B", ["A", "C"], False, (), id="dead-middle-waiter-skipped"),
    pytest.param(list("ABCDEF"), None, None, True, (), id="concurrent-arrivals-granted-by-ticket-number"),
    pytest.param(["A", "B"], None, ["A", "B"], False, ("A",), id="fixed-pause-waiter-ahead-of-a-growing-one"),
    pytest.param(["A", "B"], None, ["A", "B"], False, ("B",), id="growing-pause-waiter-ahead-of-a-fixed-one"),
]


@pytest.mark.parametrize("arrivals,killed,expected,concurrent,fixed", _QUEUE_ROWS)
def test_the_host_slot_goes_to_waiters_in_arrival_order(
    tmp_path: Path,
    reports: Path,
    arrivals: list[str],
    killed: str | None,
    expected: list[str] | None,
    concurrent: bool,
    fixed: tuple[str, ...],
) -> None:
    log = tmp_path / "order.log"
    holder = locks.Held()
    locks.acquire_host_slot(holder, reports, 1, None)
    procs: dict[str, subprocess.Popen[str]] = {}
    try:
        for count, label in enumerate(arrivals, start=1):
            extra = ["", "fixed-pause"] if label in fixed else []
            procs[label] = subprocess.Popen(
                [sys.executable, "-c", _QUEUE_WORKER, str(reports), label, str(log), *extra],
                env=dict(os.environ),
                text=True,
            )
            if not concurrent:
                # The next one asks only once this one has queued: the arrival order is a fact.
                _until(lambda count=count: len(_tickets(reports)) == count, f"{count} tickets")
        if concurrent:
            _until(lambda: len(_tickets(reports)) == len(arrivals), f"{len(arrivals)} tickets")
            numbers = _ticket_numbers(reports)
            assert sorted(numbers) == sorted(arrivals)
            assert len(set(numbers.values())) == len(arrivals)
            expected = sorted(numbers, key=numbers.__getitem__)
        assert expected is not None
        if killed is not None:
            procs[killed].kill()
            procs[killed].wait(timeout=30)
        if fixed:
            # Long enough that the growing pause is at its cap when the slot comes free.
            time.sleep(2 * locks._POLL_CAP_SECONDS)
        holder.release()
        for index, label in enumerate(expected, start=1):
            _until(lambda index=index: log.exists() and len(log.read_text().split()) == index, f"{label} taking the slot")
            assert log.read_text().split() == expected[:index]
            (tmp_path / f"release-{label}").write_text("1")
        for label, proc in procs.items():
            proc.wait(timeout=30)
    finally:
        holder.release()
        for proc in procs.values():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)

    assert log.read_text().split() == expected
    assert _tickets(reports) == []


def test_a_wait_that_runs_out_its_budget_leaves_no_ticket_and_moves_the_queue_up(
    tmp_path: Path, reports: Path
) -> None:
    log = tmp_path / "order.log"
    holder = locks.Held()
    locks.acquire_host_slot(holder, reports, 1, None)
    procs: list[subprocess.Popen[str]] = []

    def queue(label: str, *extra: str) -> None:
        procs.append(
            subprocess.Popen(
                [sys.executable, "-c", _QUEUE_WORKER, str(reports), label, str(log), *extra],
                env=dict(os.environ),
                text=True,
            )
        )

    try:
        # The budget-limited waiter queues first, with a budget long enough that the
        # other one is certain to be queued behind it before it runs out.
        queue("first", "4")
        _until(lambda: len(_tickets(reports)) == 1, "the first run's ticket")
        queue("second")
        _until(lambda: len(_tickets(reports)) == 2, "the second run's ticket")
        _until(lambda: (tmp_path / "expired-first").exists(), "the first run's wait running out", seconds=60)
        _until(lambda: len(_tickets(reports)) == 1, "the expired run's ticket gone")
        _until(lambda: (tmp_path / "seen-second").read_text().count("\n") == 2, "the second run seeing the queue move")
        # The second run was told of the first while it queued, and of nobody once it expired.
        seen = [json.loads(line) for line in (tmp_path / "seen-second").read_text().splitlines()]
        assert seen == [["first"], []]
    finally:
        holder.release()
        (tmp_path / "release-second").write_text("1")
        for proc in procs:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=30)
    assert log.read_text().split() == ["second"]
    assert _tickets(reports) == []


class _Clock:
    """Stands in for the time module of the locks: a sleep is recorded and only moves the
    clock, and the held lock is released during the sleep numbered *release_during*."""

    def __init__(self, held: locks.Held, release_during: int | None) -> None:
        self.now = 0.0
        self.pauses: list[float] = []
        self._held, self._release_during = held, release_during

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds
        if len(self.pauses) == self._release_during:
            self._held.release()


_GROWING = [0.05, 0.1, 0.2, 0.4, 0.8]
# The lock waited for, whether another run holds it, the pause during which it lets go (None:
# never), the wait budget, and every pause the waiter then takes.
_PAUSE_ROWS = [
    pytest.param("host", False, None, None, [], id="a-free-lock-is-taken-without-a-pause"),
    pytest.param("checkout", True, 8, None, [*_GROWING, 1.0, 1.0, 1.0], id="the-pause-grows-to-its-cap"),
    pytest.param("host", True, None, 3.0, [*_GROWING, 1.0, 0.45], id="no-pause-lasts-past-the-budget"),
]


@pytest.mark.parametrize("scope,taken,release_during,budget,pauses", _PAUSE_ROWS)
def test_a_waiter_pauses_longer_the_longer_it_waits_and_never_past_its_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    taken: bool,
    release_during: int | None,
    budget: float | None,
    pauses: list[float],
) -> None:
    reports = tmp_path / "reports"

    def acquire(held: locks.Held, deadline: float | None, run_id: str) -> float:
        holder = {"run_id": run_id, **liveness.capture_identity(os.getpid())}
        if scope == "host":
            return locks.acquire_host_slot(held, reports, 1, deadline, holder=holder)
        return locks.acquire_checkout(held, reports, tmp_path / "repo", deadline, holder=holder)

    other, waiter = locks.Held(), locks.Held()
    if taken:
        acquire(other, None, "holder")
    clock = _Clock(other, release_during)
    monkeypatch.setattr(locks, "time", clock)
    try:
        if budget is None:
            assert acquire(waiter, None, "waiter") == pytest.approx(sum(pauses))
        else:
            with pytest.raises(locks.LockWaitTimeout) as caught:
                acquire(waiter, budget, "waiter")
            assert caught.value.waited == pytest.approx(budget)
            assert [item["run_id"] for item in caught.value.holders] == ["holder"]
    finally:
        other.release()
        waiter.release()

    assert clock.pauses == pytest.approx(pauses)
    assert _tickets(reports) == []


@pytest.mark.parametrize("value", ["two", "-1", "1.5", "99999"])
def test_a_malformed_host_bound_is_an_error_naming_its_value_and_source(
    tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    monkeypatch.setenv(locks.MAX_CONCURRENT_FULL_ENV_VAR, value)
    repo = _repo(tmp_path / "repo")

    code = main(["run", "full", "--repo-root", str(repo)])

    err = capsys.readouterr().err
    assert code == exits.EXIT_USAGE
    assert repr(value) in err and locks.MAX_CONCURRENT_FULL_ENV_VAR in err
    assert not reports.exists() or not any(reports.glob("2*"))
    # Only full runs read the setting.
    assert main(["run", "files", "test_good.py", "--repo-root", str(repo)]) == exits.EXIT_OK


_CONFIG = "test:\n  max_concurrent_full: {value}\n"
_LIMIT_ROWS = [
    # env, config text, expected (slots, source) or an error fragment
    (None, None, (locks.DEFAULT_MAX_CONCURRENT_FULL, "default")),
    ("3", None, (3, "environment")),
    ("0", _CONFIG.format(value=5), (0, "environment")),
    ("", _CONFIG.format(value=4), (4, "config")),
    (None, _CONFIG.format(value=4), (4, "config")),
    (None, _CONFIG.format(value=0), (0, "config")),
    (None, _CONFIG.format(value="lots"), "'lots' from the test.max_concurrent_full key of the user config"),
    (None, _CONFIG.format(value="true"), "True from the test.max_concurrent_full key"),
    (None, _CONFIG.format(value=-2), "-2 from the test.max_concurrent_full key"),
    ("-1", _CONFIG.format(value=4), f"'-1' from the {locks.MAX_CONCURRENT_FULL_ENV_VAR} environment variable"),
]


@pytest.mark.parametrize("env_value,config_text,expected", _LIMIT_ROWS)
def test_the_host_bound_comes_from_the_environment_then_the_user_config_then_the_default(
    tmp_path: Path, env_value: str | None, config_text: str | None, expected: object
) -> None:
    if config_text is not None:
        (tmp_path / "config.yaml").write_text(config_text)
    env = {} if env_value is None else {locks.MAX_CONCURRENT_FULL_ENV_VAR: env_value}

    if isinstance(expected, str):
        with pytest.raises(locks.SlotLimitError) as caught:
            locks.host_limit(env, config_root=tmp_path)
        assert expected in str(caught.value)
    else:
        assert locks.host_limit(env, config_root=tmp_path) == expected


# declared prepare_when?, how the input changes between the two runs, how many times prepare ran
_SKIP_ROWS = [
    pytest.param(True, None, 1, id="declared-unchanged-skips"),
    pytest.param(True, "edit", 2, id="declared-edited-runs"),
    pytest.param(True, "delete", 2, id="declared-missing-runs"),
    pytest.param(False, None, 2, id="absent-always-runs"),
]


@pytest.mark.parametrize("declared,change,prepared_times", _SKIP_ROWS)
def test_prepare_is_skipped_only_when_its_declared_inputs_are_unchanged(
    tmp_path: Path, reports: Path, declared: bool, change: str | None, prepared_times: int
) -> None:
    repo = _repo(tmp_path / "repo", prepare_pause=0.0, prepare_when=["inputs/a.txt"] if declared else None)
    (repo / "inputs").mkdir()
    (repo / "inputs" / "a.txt").write_text("one")

    # Separate processes: a run id is a second and a pid, so two runs of one process can collide.
    first_code, first = _finish(_start(repo))
    if change == "edit":
        (repo / "inputs" / "a.txt").write_text("two")
    elif change == "delete":
        (repo / "inputs" / "a.txt").unlink()
    second_code, second = _finish(_start(repo))

    assert (first_code, second_code) == (exits.EXIT_OK, exits.EXIT_OK)
    assert (repo / "prepared-count.txt").read_text().count("x") == prepared_times
    assert first["prepare"]["exit_code"] == 0
    if prepared_times == 1:
        assert second["prepare"]["skipped"] is True and "unchanged" in second["prepare"]["reason"]
        assert "exit_code" not in second["prepare"]
    else:
        assert second["prepare"]["exit_code"] == 0 and "skipped" not in second["prepare"]


def test_a_run_with_a_declared_prepare_leaves_the_reports_root_holding_run_directories_only(
    tmp_path: Path, reports: Path
) -> None:
    repo = _repo(tmp_path / "repo", prepare_pause=0.0, prepare_when=["inputs/a.txt"])
    (repo / "inputs").mkdir()
    (repo / "inputs" / "a.txt").write_text("one")

    code, _ = _finish(_start(repo))

    assert code == exits.EXIT_OK
    entries = [entry.name for entry in reports.iterdir()]
    assert entries and all(store.RUN_ID_RE.match(name) for name in entries)
    assert locks.prepared_path(reports, repo).is_file()


# errno the flock reports, and what the acquire does about it (a deadline already past,
# so a contended lock ends the wait at once and an unsupported one must not wait at all)
_FLOCK_ROWS = [
    pytest.param(errno.EAGAIN, locks.LockWaitTimeout, id="again-is-contention"),
    pytest.param(errno.EACCES, locks.LockWaitTimeout, id="acces-is-contention"),
    pytest.param(errno.ENOSYS, locks.LockError, id="nosys-ends-the-acquire"),
    pytest.param(errno.ENOTSUP, locks.LockError, id="notsup-ends-the-acquire"),
    pytest.param(errno.EBADF, locks.LockError, id="badf-ends-the-acquire"),
]


@pytest.mark.parametrize("code,expected", _FLOCK_ROWS)
def test_only_contention_is_waited_out_any_other_flock_error_ends_the_acquire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, expected: type[Exception]
) -> None:
    def refuse(fd: int, operation: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(fcntl, "flock", refuse)
    held = locks.Held()

    with pytest.raises(expected) as caught:
        locks.acquire_checkout(held, tmp_path / "reports", tmp_path / "repo", time.monotonic() - 1)

    assert held.fds == []
    if expected is locks.LockError:
        assert "checkout-" in str(caught.value) and errno.errorcode[code] in str(caught.value)


def test_a_run_whose_lock_cannot_be_taken_is_unrunnable_not_a_wait(
    tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(fd: int, operation: int) -> None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))

    monkeypatch.setattr(fcntl, "flock", refuse)
    repo = _repo(tmp_path / "repo")

    code = main(["run", "full", "--repo-root", str(repo)])

    summary = json.loads(capsys.readouterr().out)
    assert code == exits.EXIT_UNRUNNABLE
    assert "ENOSYS" in summary["problem"] and "the tests were not run" in summary["problem"]


def test_a_failed_prepare_leaves_no_digest_to_skip_on_even_when_the_unlink_fails(
    tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path / "repo", prepare_pause=0.0, prepare_when=["inputs/a.txt"])
    (repo / "inputs").mkdir()
    (repo / "inputs" / "a.txt").write_text("one")
    assert _finish(_start(repo))[0] == exits.EXIT_OK

    # Second run: the input changed, the prepare fails, and the record cannot be unlinked.
    (repo / "inputs" / "a.txt").write_text("two")
    (repo / "prepare-fails.txt").write_text("1")
    real_unlink = Path.unlink

    def failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.parent.name == locks.PREPARED_DIR:
            raise PermissionError(errno.EPERM, "denied")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", failing_unlink)
        failed_code = main(["run", "full", "--repo-root", str(repo)])
    capsys.readouterr()
    assert failed_code != exits.EXIT_OK

    # Third run: the input is back to what the first prepare recorded, and prepare must run.
    (repo / "inputs" / "a.txt").write_text("one")
    (repo / "prepare-fails.txt").unlink()
    code, third = _finish(_start(repo))

    assert code == exits.EXIT_OK
    assert third["prepare"]["exit_code"] == 0 and "skipped" not in third["prepare"]
    assert (repo / "prepared-count.txt").read_text().count("x") == 2


def test_a_record_that_can_be_neither_removed_nor_overwritten_is_reported_and_never_trusted(
    tmp_path: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("one")
    digest = locks.inputs_digest(repo, ("a.txt",), ("prep",))
    locks.record_prepared(reports, repo, digest)
    assert locks.skip_reason(reports, repo, digest) is not None

    def refuse(*args: object, **kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "denied")

    monkeypatch.setattr(Path, "unlink", refuse)
    monkeypatch.setattr(locks, "write_json_atomic", refuse)
    problem = locks.forget_prepared(reports, repo)
    monkeypatch.setattr(os, "access", lambda *a, **k: False)

    assert problem is not None and str(locks.prepared_path(reports, repo)) in problem
    assert locks.skip_reason(reports, repo, digest) is None


@pytest.mark.parametrize(
    "value,fragment",
    [
        ("inputs/a.txt", "test.prepare_when must be a non-empty list"),
        ([], "test.prepare_when must be a non-empty list"),
        (["/etc/hosts"], "relative to the repository root"),
        (["../outside"], "relative to the repository root"),
        (["ok", 3], "test.prepare_when[1]"),
    ],
)
def test_an_invalid_prepare_when_names_its_key(value: object, fragment: str) -> None:
    with pytest.raises(TestBlockError) as caught:
        parse_test_block({"full": ["run", "{junit}"], "prepare": ["p"], "prepare_when": value})
    assert fragment in str(caught.value)


def test_prepare_when_without_prepare_is_refused() -> None:
    with pytest.raises(TestBlockError, match=r"test\.prepare_when needs test\.prepare"):
        parse_test_block({"full": ["run", "{junit}"], "prepare_when": ["a"]})
