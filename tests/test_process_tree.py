"""end_process_tree's result and its last-resort group kill."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from clagentic_loadout import process_tree


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (None, True),
        (ProcessLookupError(), True),
        (PermissionError(), False),
        (OSError(), False),
    ],
)
def test_without_proc_the_group_kill_result_is_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raised: OSError | None, expected: bool
) -> None:
    def fake_killpg(_pid: int, _sig: int) -> None:
        if raised is not None:
            raise raised

    monkeypatch.setattr(process_tree, "_PROC", tmp_path / "no-proc")
    monkeypatch.setattr(os, "killpg", fake_killpg)

    assert process_tree.end_process_tree(2**22 + 5) is expected


def test_a_process_whose_name_is_not_utf8_does_not_stop_the_tree_being_ended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The folder stands for /proc: the odd process is only a written file there, so no
    # real process on the host carries such a name.
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    try:
        other = 2**22 + 7
        (tmp_path / str(proc.pid)).symlink_to(f"/proc/{proc.pid}")
        (tmp_path / str(other)).mkdir()
        (tmp_path / str(other) / "stat").write_bytes(
            b"%d (\xff) S 9 9 9\x0c) S 1 %d %d %s 5" % (other, other, other, b"0 " * 15)
        )
        monkeypatch.setattr(process_tree, "_PROC", tmp_path)

        assert process_tree.end_process_tree(proc.pid) is True
        assert proc.wait(timeout=10) == -signal.SIGKILL
        # The odd process is read with the kernel's fields, not those in its name.
        assert process_tree._read(other) == process_tree._Proc(other, 1, other, other, 5, "S")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_handler_not_installed_from_python_is_restored_as_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, object]] = []

    def fake_signal(number: int, handler: object) -> None:
        calls.append((number, handler))
        return None

    monkeypatch.setattr(signal, "signal", fake_signal)

    with process_tree.raise_on_termination():
        pass

    restored = [handler for _number, handler in calls[len(calls) // 2 :]]
    assert restored and all(handler == signal.SIG_DFL for handler in restored)


def test_a_refused_sweep_still_kills_the_leaders_group_before_returning_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    try:

        def refuse(_pid: int, _sig: int) -> None:
            raise PermissionError

        monkeypatch.setattr(os, "kill", refuse)

        assert process_tree.end_process_tree(proc.pid) is False
        monkeypatch.undo()
        assert proc.wait(timeout=10) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_child_left_holding_the_output_does_not_hold_the_caller(tmp_path: Path) -> None:
    leaves_a_child = (
        "import subprocess; print(subprocess.Popen(['sleep', '120']).pid, flush=True)"
    )
    started = time.monotonic()

    code, out = process_tree.run_to_tail(
        # The limit only has to cover starting two processes on a busy host.
        [sys.executable, "-c", leaves_a_child], timeout=60, limit=100, cwd=str(tmp_path)
    )

    # A caller held by the child would be here only once the child's sleep ends.
    assert time.monotonic() - started < 90
    assert code == 0
    # Killed, and waiting at most to be reaped by whoever adopted it.
    stat = Path(f"/proc/{int(out.value())}/stat")
    for _ in range(100):
        if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            break
        time.sleep(0.05)
    else:
        pytest.fail("the child is still running")
