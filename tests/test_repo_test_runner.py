"""run_command reports how the command ended and every user id its leader held,
including one it dropped to just before exiting."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest
from _repo_test_support import make_repo, own_session_child_program, pid_is_gone, profile_text, wait_for_file

from clagentic_loadout.repo_test import runner, store
from clagentic_loadout.repo_test.run_cmd import execute_run
from clagentic_loadout.repo_test.runner import run_command

_DROP_AND_EXIT = "import os; os.setgid(65534); os.setuid(65534)"


def _run(tmp_path: Path, argv: list[str], timeout: float | None = None) -> runner.CommandOutcome:
    return run_command(argv, tmp_path, tmp_path / "log.txt", timeout)


@pytest.mark.skipif(os.geteuid() != 0, reason="switching user needs a root caller")
def test_a_leader_that_drops_user_and_exits_at_once_has_the_dropped_user_seen(tmp_path: Path) -> None:
    # No sleep in the command: only the final sample of the unreaped leader can see it.
    for _ in range(20):
        outcome = _run(tmp_path, [sys.executable, "-c", _DROP_AND_EXIT])

        assert outcome.exit_code == 0
        assert 65534 in outcome.process_uids


def test_the_exit_code_is_passed_through(tmp_path: Path) -> None:
    outcome = _run(tmp_path, [sys.executable, "-c", "raise SystemExit(7)"])

    assert outcome.exit_code == 7
    assert outcome.problem is None
    assert os.geteuid() in outcome.process_uids


def test_a_timeout_kills_the_command_and_returns_the_user_ids_seen(tmp_path: Path) -> None:
    outcome = _run(tmp_path, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)

    assert outcome.exit_code is None
    assert "timed out after 0.5 seconds" in (outcome.problem or "")
    assert os.geteuid() in outcome.process_uids


def test_a_timeout_says_so_when_the_process_tree_could_not_be_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = runner.end_process_tree

    def refused(pid: int) -> bool:
        real(pid)
        return False

    monkeypatch.setattr(runner, "end_process_tree", refused)

    outcome = _run(tmp_path, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)

    assert outcome.timed_out
    assert "process tree could not be ended" in (outcome.problem or "")


def test_a_timeout_ends_a_child_the_command_started_in_its_own_session(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    code = own_session_child_program(pidfile)

    outcome = _run(tmp_path, [sys.executable, "-c", code], timeout=3)

    assert outcome.timed_out
    assert pid_is_gone(int(wait_for_file(pidfile)))


# A spawn FileNotFoundError names what is actually missing: the executable, or the working directory.
_NOT_FOUND_ROWS = [
    pytest.param(False, "command not found", "loadout-test-command", id="missing-executable"),
    pytest.param(True, "working directory not found", "gone-checkout", id="missing-working-directory"),
]


@pytest.mark.parametrize("remove_cwd,fragment,named", _NOT_FOUND_ROWS)
def test_a_command_that_is_not_found_is_reported_without_an_exit_code(
    tmp_path: Path, remove_cwd: bool, fragment: str, named: str
) -> None:
    cwd = tmp_path / "gone-checkout"
    cwd.mkdir()
    if remove_cwd:
        cwd.rmdir()
    # An executable that exists, so only the working directory can be what is missing.
    argv = [sys.executable, "-c", "pass"] if remove_cwd else ["/nonexistent/loadout-test-command"]
    outcome = run_command(argv, cwd, tmp_path / "log.txt", None)

    assert outcome.exit_code is None
    assert fragment in (outcome.problem or "") and named in (outcome.problem or "")
    assert outcome.process_uids == frozenset()


def test_without_waitid_the_exit_code_is_still_passed_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(os, "waitid")

    outcome = _run(tmp_path, [sys.executable, "-c", "raise SystemExit(5)"])

    assert outcome.exit_code == 5
    assert outcome.problem is None


@pytest.mark.parametrize("err", [errno.ENOSYS, errno.EINVAL])
def test_a_waitid_oserror_falls_back_to_a_plain_wait_and_stops_the_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
) -> None:
    def broken(*_args: object) -> None:
        raise OSError(err, os.strerror(err))

    stops: list[object] = []
    real_stop = runner.UidWatcher.stop

    def counting_stop(self: runner.UidWatcher, *args: object, **kwargs: object) -> frozenset[int]:
        stops.append(self)
        return real_stop(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "waitid", broken)
    monkeypatch.setattr(runner.UidWatcher, "stop", counting_stop)

    outcome = _run(tmp_path, [sys.executable, "-c", "raise SystemExit(9)"])

    assert outcome.exit_code == 9
    assert outcome.problem is None
    assert len(stops) == 1


def test_a_waitid_oserror_does_not_extend_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> None:
        raise OSError(errno.ENOSYS, "unsupported")

    monkeypatch.setattr(os, "waitid", broken)

    outcome = _run(tmp_path, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)

    assert outcome.exit_code is None
    assert "timed out" in (outcome.problem or "")


def test_the_watcher_is_stopped_once_when_waiting_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stops: list[object] = []
    real_stop = runner.UidWatcher.stop

    def counting_stop(self: runner.UidWatcher, *args: object, **kwargs: object) -> frozenset[int]:
        stops.append(self)
        return real_stop(self, *args, **kwargs)  # type: ignore[arg-type]

    def boom(*_args: object) -> None:
        raise RuntimeError("wait failed")

    monkeypatch.setattr(runner.UidWatcher, "stop", counting_stop)
    monkeypatch.setattr(runner, "_await_exit", boom)

    with pytest.raises(RuntimeError):
        _run(tmp_path, [sys.executable, "-c", "pass"])

    assert len(stops) == 1


def test_without_waitid_a_timeout_still_ends_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "waitid")

    outcome = _run(tmp_path, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)

    assert outcome.exit_code is None
    assert "timed out" in (outcome.problem or "")


# What the watcher may find at the report path; none of it may be followed, opened, waited
# on or counted as a user id the command ran as.
_ROOT_ONLY = pytest.mark.skipif(os.geteuid() != 0, reason="giving a file to another user needs a root caller")
_REPORT_PATH_ROWS = [
    pytest.param("os.symlink('/nonexistent', path)", id="symlink"),
    pytest.param("os.mkfifo(path)", id="fifo"),
    pytest.param("os.mkdir(path)", id="directory"),
    pytest.param("open(path, 'w').close(); time.sleep(0.1); os.unlink(path)", id="appears-and-disappears"),
    pytest.param("open(path, 'w').close(); os.chown(path, 65534, 65534)", id="owned-by-an-unseen-user", marks=_ROOT_ONLY),
]


@pytest.mark.parametrize("action", _REPORT_PATH_ROWS)
def test_looking_at_the_report_path_adds_no_user_id(tmp_path: Path, action: str) -> None:
    code = f"import os, sys, time; path = sys.argv[1]; {action}; time.sleep(0.1)"
    report = tmp_path / "junit.xml"

    outcome = run_command(
        [sys.executable, "-c", code, str(report)], tmp_path, tmp_path / "log.txt", 30, report_path=report
    )

    assert outcome.exit_code == 0, (tmp_path / "log.txt").read_text()
    assert outcome.process_uids == frozenset({os.geteuid()})


def _refused_pidfd(*_args: object) -> int:
    raise OSError(errno.EPERM, "refused")


@pytest.mark.parametrize(
    "pidfd_open", [pytest.param(None, id="no-pidfd"), pytest.param(_refused_pidfd, id="pidfd-refused")]
)
def test_without_a_pidfd_the_exit_the_timeout_and_the_user_ids_are_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pidfd_open: object
) -> None:
    if pidfd_open is None:
        monkeypatch.delattr(os, "pidfd_open", raising=False)
    else:
        monkeypatch.setattr(os, "pidfd_open", pidfd_open, raising=False)

    ended = _run(tmp_path, [sys.executable, "-c", "raise SystemExit(5)"])
    expired = _run(tmp_path, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)

    assert (ended.exit_code, ended.process_uids) == (5, frozenset({os.geteuid()}))
    assert expired.timed_out and os.geteuid() in expired.process_uids


@pytest.mark.parametrize(
    "report_format,report_paths",
    [pytest.param(None, [store.JUNIT_FILE], id="junit"), pytest.param("go-test-json", [], id="go-test-json")],
)
def test_only_a_run_with_a_report_to_check_is_sampled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report_format: str | None, report_paths: list[str]
) -> None:
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(tmp_path / "reports"))
    watched: list[Path] = []
    real = runner.UidWatcher

    def recording(pid: int, report_path: Path) -> runner.UidWatcher:
        watched.append(report_path)
        return real(pid, report_path)

    monkeypatch.setattr(runner, "UidWatcher", recording)
    keys: dict[str, object] = {"prepare": [sys.executable, "-c", "pass"]}
    if report_format:
        keys.update(report_format=report_format, full=[sys.executable, "-c", "pass"], impacted=None, files=None)
    repo = make_repo(tmp_path / "repo", profile=profile_text(**keys))

    outcome = execute_run(mode="full", paths=[], repo_root=repo, base=None, timeout_seconds=30)

    assert outcome.summary["prepare"]["exit_code"] == 0
    assert [path.name for path in watched] == report_paths
