"""The watcher keeps the user ids a command's session ran as."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path

import pytest

from clagentic_loadout.repo_test import process_uids
from clagentic_loadout.repo_test.process_uids import UidWatcher


def test_the_watcher_sees_the_user_id_of_the_command_and_its_child() -> None:
    code = "import subprocess, sys, time; subprocess.run([sys.executable, '-c', 'import time; time.sleep(0.3)'])"
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    watcher = UidWatcher(proc.pid)
    watcher.start()
    proc.wait()

    assert os.geteuid() in watcher.stop()


def test_the_watcher_returns_nothing_for_a_process_that_does_not_exist() -> None:
    watcher = UidWatcher(2**22 + 12345)
    watcher.start()

    assert watcher.stop() == frozenset()


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(b"\xff\xfe", id="not-utf8"),
        pytest.param(b"x)\x0cUid:\t31337", id="a-line-end-only-to-text-splitting"),
    ],
)
def test_the_leaders_user_ids_are_seen_whatever_its_name_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: bytes
) -> None:
    # A written file stands for the leader's /proc entry: no real process gets the name.
    leader = 2**22 + 7
    (tmp_path / str(leader)).mkdir()
    (tmp_path / str(leader) / "status").write_bytes(b"Name:\t" + name + b"\nUid:\t1000\t1001\t1002\t1003\n")
    monkeypatch.setattr(process_uids, "_PROC", tmp_path)
    watcher = UidWatcher(leader)
    watcher.start()
    time.sleep(0.05)

    assert watcher._thread.is_alive()
    assert watcher.stop() == frozenset({1000, 1001, 1002, 1003})


def test_a_stable_session_is_scanned_host_wide_far_less_often_than_the_fast_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scans = []
    monkeypatch.setattr(process_uids, "_START_WINDOW", 0.0)
    monkeypatch.setattr(process_uids, "_session_members", lambda session: scans.append(session) or [session])
    monkeypatch.setattr(process_uids, "_uids_of", lambda pid: {1000})
    watcher = UidWatcher(777)
    watcher.start()
    time.sleep(0.6)
    watcher.stop()

    # Fixed-rate scanning every fourth tick would be well over a hundred scans.
    assert 1 <= len(scans) <= 20


def test_a_process_that_appears_late_in_a_stable_session_is_still_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = time.monotonic()

    def members(session: int) -> list[int]:
        late = time.monotonic() - started > 0.4
        return [session, 888] if late else [session]

    monkeypatch.setattr(process_uids, "_START_WINDOW", 0.0)
    monkeypatch.setattr(process_uids, "_session_members", members)
    monkeypatch.setattr(process_uids, "_uids_of", lambda pid: {4242} if pid == 888 else {1000})
    watcher = UidWatcher(777)
    watcher.start()
    time.sleep(0.8)

    assert watcher.stop() == frozenset({1000, 4242})


def test_a_known_process_changing_user_resets_a_backed_off_scan_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scans: list[int] = []
    uid = {"value": 1000}
    monkeypatch.setattr(process_uids, "_session_members", lambda session: scans.append(session) or [session])
    monkeypatch.setattr(process_uids, "_uids_of", lambda pid: {uid["value"]})
    watcher = UidWatcher(777)
    watcher._sample()
    watcher._scan_wait = process_uids._FULL_SCAN_MAX
    watcher._next_scan = time.monotonic() + 3600
    before = len(scans)

    uid["value"] = 65534
    watcher._sample()

    assert len(scans) == before + 1
    assert watcher._scan_wait == process_uids._FULL_SCAN_MIN


def test_a_known_pid_that_left_the_session_contributes_no_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions = {777: 777, 888: 777}
    uids = {777: {1000}, 888: {1000}}
    monkeypatch.setattr(process_uids, "_session_members", lambda session: [777, 888])
    monkeypatch.setattr(process_uids, "_uids_of", lambda pid: uids[pid])
    monkeypatch.setattr(process_uids, "_session_of", lambda pid: sessions[pid])
    watcher = UidWatcher(777)
    watcher._sample()
    assert 888 in watcher._known

    sessions[888] = 4000
    uids[888] = {31337}
    watcher._sample()

    assert 888 not in watcher._known
    assert watcher._uids == {1000}


def test_a_known_process_that_switches_user_is_seen_at_the_fast_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    started = time.monotonic()
    monkeypatch.setattr(process_uids, "_session_members", lambda session: [session])
    monkeypatch.setattr(
        process_uids, "_uids_of", lambda pid: {65534} if time.monotonic() - started > 0.3 else {0}
    )
    watcher = UidWatcher(777)
    watcher.start()
    time.sleep(0.4)

    assert 65534 in watcher.stop()


def _same_times(path: Path, change: Callable[[], object]) -> None:
    before = path.stat()
    change()
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


# How the report differs between two looks at it; each row changes one thing only.
_REPORT_CHANGES = [
    pytest.param(False, lambda path: path.write_text("x"), True, id="appears"),
    pytest.param(
        True,
        lambda path: os.chown(path, 65534, -1),
        True,
        id="owner",
        marks=pytest.mark.skipif(os.geteuid() != 0, reason="giving a file to another user needs a root caller"),
    ),
    pytest.param(True, lambda path: _same_times(path, lambda: path.write_text("longer")), True, id="size"),
    pytest.param(True, lambda path: os.utime(path, ns=(1, 1)), True, id="modification-time"),
    pytest.param(True, lambda path: None, False, id="no-change"),
]


@pytest.mark.parametrize("exists,change,sampled", _REPORT_CHANGES)
def test_a_changed_report_takes_a_full_sample_while_no_pass_is_due(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exists: bool,
    change: Callable[[Path], object],
    sampled: bool,
) -> None:
    report = tmp_path / "junit.xml"
    if exists:
        report.write_text("x")
    # A member the watcher does not know yet, running as another user.
    monkeypatch.setattr(process_uids, "_session_members", lambda session: [777, 888])
    monkeypatch.setattr(process_uids, "_uids_of", lambda pid: {4242} if pid == 888 else {1000})
    watcher = UidWatcher(777, report)
    watcher._look_at_report()
    watcher._known_wait, watcher._scan_wait = process_uids._INTERVAL_MAX, process_uids._FULL_SCAN_MAX
    watcher._next_known = watcher._next_scan = time.monotonic() + 3600
    # One turn of the watcher's own loop, on this thread: its sleep ends it.
    monkeypatch.setattr(
        process_uids, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: watcher._stop.set())
    )

    change(report)
    watcher._run()

    assert watcher._uids == ({1000, 4242} if sampled else set())


def test_neither_pass_backs_off_inside_the_start_window_and_both_do_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(process_uids, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(process_uids, "_session_members", lambda session: [777])
    monkeypatch.setattr(process_uids, "_uids_of", lambda pid: {1000})
    watcher = UidWatcher(777)
    watcher._thread = types.SimpleNamespace(start=lambda: None)
    watcher.start()

    def waits_at(elapsed: float) -> tuple[float, float]:
        now[0] = 100.0 + elapsed
        watcher._sample()
        return watcher._known_wait, watcher._scan_wait

    fast = (process_uids._INTERVAL, process_uids._FULL_SCAN_MIN)
    assert [waits_at(elapsed) for elapsed in (0.2, 0.5, 0.999)] == [fast] * 3

    known, scan = waits_at(process_uids._START_WINDOW + 0.1)
    assert (known, scan) == (2 * fast[0], 2 * fast[1])
    later_known, later_scan = waits_at(process_uids._START_WINDOW + 0.2)
    assert later_known > known and later_scan > scan
