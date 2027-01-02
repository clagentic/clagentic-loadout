"""The sweep of old writable run directories, over a temp location of the test's own."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from _repo_test_support import make_repo, profile_text

from clagentic_loadout import child_sandbox, scratch_sweep
from clagentic_loadout.push import verb as push_verb
from clagentic_loadout.repo_test import exits, run_cmd, store
from clagentic_loadout.repo_test.verb import main

SRC = Path(__file__).resolve().parents[1] / "src"
PREFIX = child_sandbox.WORK_DIR_PREFIX
_LATER = 25 * 60 * 60

_HOLD = """
import os, sys, time
if len(sys.argv) > 1:
    fd = os.open(sys.argv[1], os.O_RDONLY)
print("ready", flush=True)
time.sleep(120)
"""

# Put before the deleting child's source: it stops after its first deletion.
_SLOW = """
import os, shutil, time
_unlink = os.unlink
def _slow(*args, **kwargs):
    _unlink(*args, **kwargs)
    time.sleep(60)
os.unlink = _slow
"""


@pytest.fixture
def base() -> Path:
    return Path(os.environ["TMPDIR"])


def _age(monkeypatch: pytest.MonkeyPatch, seconds: float = _LATER) -> None:
    """Every directory made so far is now *seconds* old, by default more than 24
    hours; a ctime cannot be set back, so the sweep's clock is put forward."""
    clock = SimpleNamespace(time=lambda: time.time() + seconds, monotonic=time.monotonic)
    monkeypatch.setattr(scratch_sweep, "time", clock)


def _dir(base: Path, name: str, *files: str) -> Path:
    directory = base / f"{PREFIX}{name}"
    directory.mkdir()
    for relative in files:
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x")
    return directory


def _large(base: Path) -> Path:
    """A directory for a slowed deletion, under a name of its own: the sweep takes
    any process on the host that holds a name as using it, and tests run side by side."""
    return _dir(base, f"large-{uuid.uuid4().hex}", "a", "b", "c")


def _using(path: Path) -> list[int]:
    """The processes whose command line names *path*."""
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):
            if os.fsencode(path) in Path(f"/proc/{pid}/cmdline").read_bytes():
                found.append(int(pid))
    return found


def _wait(condition: Callable[[], object], seconds: float = 60.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.02)


@contextlib.contextmanager
def _started(argv: list[str], **kwargs: object) -> Iterator[subprocess.Popen]:
    """A process that has printed ``ready``, ended with its group on the way out."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, start_new_session=True, **kwargs)
    try:
        assert proc.stdout.readline().strip() == b"ready"
        yield proc
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()


@contextlib.contextmanager
def _holder(tie: str, directory: Path, elsewhere: Path) -> Iterator[subprocess.Popen]:
    """A live process that uses *directory* through *tie* alone."""
    argv, kwargs = [sys.executable, "-c", _HOLD], {"cwd": elsewhere}
    if tie == "working directory":
        kwargs["cwd"] = directory
    elif tie == "open descriptor":
        argv.append(str(directory))
    elif tie == "environment":
        kwargs["env"] = {**os.environ, "EXAMPLE_DIR": str(directory)}
    else:
        bwrap = child_sandbox.resolve_primitive()
        bind = ["--bind", str(directory), str(directory)]
        argv = [bwrap, "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", *bind, "--", *argv]
    with _started(argv, **kwargs) as proc:
        yield proc


def test_old_unused_directories_of_every_shape_are_removed(monkeypatch: pytest.MonkeyPatch, base: Path) -> None:
    left = [
        _dir(base, "empty"),
        _dir(base, "report", "junit.xml"),
        _dir(base, "nested", "cache/GOCACHE/a/b", "home/.config/c"),
        _dir(base, "shared", "junit.xml"),
        _dir(base, f"begun{scratch_sweep.MARK}", "junit.xml"),
    ]
    left[3].chmod(child_sandbox.WORK_DIR_MODE)
    _age(monkeypatch)

    assert scratch_sweep.sweep() == "scratch sweep: removed 5, kept 0"
    assert list(base.iterdir()) == []


@pytest.mark.parametrize("tie", ["working directory", "open descriptor", "environment", "mount table"])
def test_a_directory_a_live_process_uses_stays(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path, tie: str
) -> None:
    used = _dir(base, "used", "junit.xml")
    _dir(base, "unused")
    with _holder(tie, used, tmp_path):
        # Changed lately inside, on the sweep's clock; the directory's own times stay.
        lately = time.time() + _LATER
        os.utime(used / "junit.xml", (lately, lately))
        _age(monkeypatch)

        assert scratch_sweep.sweep() == "scratch sweep: removed 1, kept 1 (in use 1)"
    assert list(base.iterdir()) == [used]


@pytest.mark.real_child_sandbox
def test_the_directory_of_a_command_whose_supervisor_is_gone_stays(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path
) -> None:
    out = child_sandbox.OutputDir.create()
    argv = child_sandbox.sandboxed_argv(
        [sys.executable, "-c", _HOLD], cwd=tmp_path, out=out, network=False
    )
    env, fds = child_sandbox.launcher_env(argv), child_sandbox.spawn_fds(argv)
    with _started(argv, env=env, pass_fds=fds):
        child_sandbox.close_args(argv)
        # What a dead supervisor no longer holds.
        os.close(out.handle)
        os.close(out.work_handle)
        _age(monkeypatch)

        assert scratch_sweep.sweep() == "scratch sweep: removed 0, kept 1 (in use 1)"
        assert out.work.is_dir()


@pytest.mark.parametrize("entry", ["link", "file", "another user"])
def test_an_entry_that_is_not_a_directory_of_the_callers_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path, entry: str
) -> None:
    target = _dir(tmp_path, "target", "kept")
    path = base / f"{PREFIX}entry"
    if entry == "link":
        path.symlink_to(target)
    elif entry == "file":
        path.write_text("x")
    else:
        if os.geteuid() != 0:
            pytest.skip("giving a directory to another user needs a root caller")
        path.mkdir()
        os.chown(path, 65534, 65534)
    _age(monkeypatch)

    assert scratch_sweep.sweep() is None
    assert os.path.lexists(path) and (target / "kept").exists()


def test_a_process_that_cannot_be_read_keeps_nothing_by_itself(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path
) -> None:
    used, unused = _dir(base, "used"), _dir(base, "unused")
    with _holder("working directory", used, tmp_path), _holder("working directory", used, tmp_path) as hidden:
        refused = f"/proc/{hidden.pid}/"
        readlink, read_bytes = os.readlink, Path.read_bytes

        def refuse(read: Callable[..., object]) -> Callable[..., object]:
            def checked(path: object, *args: object, **kwargs: object) -> object:
                if str(path).startswith(refused) and not str(path).endswith("/stat"):
                    raise PermissionError("refused")
                return read(path, *args, **kwargs)

            return checked

        monkeypatch.setattr(os, "readlink", refuse(readlink))
        monkeypatch.setattr(Path, "read_bytes", refuse(read_bytes))
        _age(monkeypatch)

        assert scratch_sweep.sweep() == "scratch sweep: removed 1, kept 1 (in use 1)"
    assert used.is_dir() and not unused.exists()


@pytest.mark.parametrize("proc", ["absent", "empty"])
def test_without_a_process_table_nothing_is_removed(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path, proc: str
) -> None:
    old = _dir(base, "old")
    table = tmp_path / "proc"
    if proc == "empty":
        table.mkdir()
    monkeypatch.setattr(scratch_sweep, "_PROC", table)
    _age(monkeypatch)

    assert scratch_sweep.sweep() == "scratch sweep: removed 0, kept 1 (processes cannot be listed 1)"
    assert old.is_dir()


@pytest.mark.parametrize(
    "names,hours",
    [([], 0), (["young"], 0), (["young"], 23)],
    ids=["nothing there", "a young directory", "just under 24 hours"],
)
def test_nothing_old_or_marked_writes_no_line(
    monkeypatch: pytest.MonkeyPatch, base: Path, names: list[str], hours: int
) -> None:
    made = [_dir(base, name) for name in names]
    _age(monkeypatch, hours * 60 * 60)

    assert scratch_sweep.sweep() is None
    assert all(path.is_dir() for path in made)


def test_a_marked_directory_and_its_plain_name_are_both_gone_within_two_sweeps(
    monkeypatch: pytest.MonkeyPatch, base: Path
) -> None:
    _dir(base, "twin", "a")
    _dir(base, f"twin{scratch_sweep.MARK}", "b")
    _age(monkeypatch)

    scratch_sweep.sweep()
    scratch_sweep.sweep()

    assert list(base.iterdir()) == []


@pytest.mark.parametrize("meanwhile", ["another sweep", "a directory vanishes"])
def test_what_happens_beside_a_sweep_is_no_error(
    monkeypatch: pytest.MonkeyPatch, base: Path, meanwhile: str
) -> None:
    for name in ("one", "two", "three"):
        _dir(base, name, *(f"f{index}" for index in range(200)))
    _age(monkeypatch)
    failures: list[BaseException] = []

    def sweep() -> None:
        try:
            scratch_sweep.sweep()
        except BaseException as exc:  # collected: a thread's exception would be lost
            failures.append(exc)

    if meanwhile == "another sweep":
        threads = [threading.Thread(target=sweep) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    else:
        in_use = scratch_sweep._in_use

        def vanish(*args: object) -> set[str]:
            subprocess.run(["rm", "-r", "--", str(base / f"{PREFIX}two")], check=True)
            return in_use(*args)

        monkeypatch.setattr(scratch_sweep, "_in_use", vanish)
        sweep()

    assert failures == []
    assert list(base.iterdir()) == []


def test_the_bound_ends_the_child_inside_a_directory_and_the_next_sweep_takes_the_rest(
    monkeypatch: pytest.MonkeyPatch, base: Path
) -> None:
    large = _large(base)
    marked = Path(f"{large}{scratch_sweep.MARK}")
    with monkeypatch.context() as slow:
        _age(slow)
        # Room for the child to start and delete one file on a busy host.
        slow.setattr(scratch_sweep, "SWEEP_SECONDS", 10.0)
        slow.setattr(scratch_sweep, "_DELETE", _SLOW + scratch_sweep._DELETE)

        assert scratch_sweep.sweep() == "scratch sweep: removed 0, kept 1 (time bound 1)"

    assert _using(base) == [], "the deleting child outlived the sweep"
    assert len(list(marked.iterdir())) == 2
    # With the real clock: the marked directory was changed just now and is still taken.
    assert scratch_sweep.sweep() == "scratch sweep: removed 1, kept 0"
    assert list(base.iterdir()) == []


def test_a_look_that_passes_the_bound_removes_nothing(monkeypatch: pytest.MonkeyPatch, base: Path) -> None:
    old = _dir(base, "old")
    _age(monkeypatch)
    monkeypatch.setattr(scratch_sweep, "SWEEP_SECONDS", 0.0)

    assert scratch_sweep.sweep() == "scratch sweep: removed 0, kept 1 (time bound 1)"
    assert old.is_dir()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("replaced by a link", "could not be removed"),
        ("no child can be started", "could not be removed"),
        ("the child fails", "could not be removed"),
        # The bound again, seen first by the child: a parent that looks late.
        ("the child's own alarm ends it", "time bound"),
    ],
)
def test_a_deletion_that_cannot_happen_touches_nothing_and_raises_nothing(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path, fault: str, reason: str
) -> None:
    chosen = _dir(base, "chosen", "a")
    target = _dir(tmp_path, "target", "kept")
    _age(monkeypatch)
    if fault == "replaced by a link":
        in_use = scratch_sweep._in_use

        def replace(*args: object) -> set[str]:
            chosen.rename(tmp_path / "moved")
            chosen.symlink_to(target)
            return in_use(*args)

        monkeypatch.setattr(scratch_sweep, "_in_use", replace)
    elif fault == "no child can be started":
        monkeypatch.setattr(scratch_sweep, "sys", SimpleNamespace(executable=str(tmp_path / "absent")))
    elif fault == "the child fails":
        monkeypatch.setattr(scratch_sweep, "_DELETE", "raise SystemExit(3)")
    else:
        monkeypatch.setattr(scratch_sweep, "_DELETE", "import os, signal; os.kill(os.getpid(), signal.SIGALRM)")

    assert scratch_sweep.sweep() == f"scratch sweep: removed 0, kept 1 ({reason} 1)"
    assert os.path.lexists(chosen) and (target / "kept").exists()


def test_the_child_of_a_sweep_that_is_killed_outright_ends_at_the_bound(base: Path) -> None:
    large = _large(base)
    marked = Path(f"{large}{scratch_sweep.MARK}")
    source = f"""
import time, types
from clagentic_loadout import scratch_sweep
scratch_sweep.time = types.SimpleNamespace(time=lambda: time.time() + {_LATER}, monotonic=time.monotonic)
scratch_sweep.SWEEP_SECONDS = 10.0
scratch_sweep._DELETE = {_SLOW!r} + scratch_sweep._DELETE
scratch_sweep.sweep()
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC), os.environ["PYTHONPATH"]])}
    sweeping = subprocess.Popen([sys.executable, "-c", source], env=env)
    try:
        _wait(lambda: marked.is_dir() and len(list(marked.iterdir())) == 2)
    finally:
        sweeping.kill()
        sweeping.wait()
    assert _using(base), "the child was already gone, so its own limit was not what ended it"

    # Well under the 60 s the slowed child would otherwise sleep.
    _wait(lambda: not _using(base), seconds=30.0)

    assert scratch_sweep.sweep() == "scratch sweep: removed 1, kept 0"
    assert list(base.iterdir()) == []


@pytest.mark.parametrize("place", ["no writable directory", "no sandbox command"])
def test_a_run_that_ends_unrunnable_before_its_command_records_the_line(
    monkeypatch: pytest.MonkeyPatch, base: Path, tmp_path: Path, place: str
) -> None:
    reports = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(reports))
    repo = make_repo(tmp_path / "repo")
    _dir(base, "old")
    _age(monkeypatch)

    def refuse(*args: object, **kwargs: object) -> None:
        raise child_sandbox.SandboxUnavailable("refused")

    target = (run_cmd.OutputDir, "create") if place == "no writable directory" else (run_cmd, "sandboxed_argv")
    monkeypatch.setattr(*target, refuse)

    assert main(["run", "full", "--repo-root", str(repo)]) == exits.EXIT_UNRUNNABLE

    (result,) = reports.glob(f"*/{store.RESULT_FILE}")
    record = json.loads(result.read_text())
    assert (record["state"], record["scratch_sweep"]) == ("unrunnable", "scratch sweep: removed 1, kept 0")


# -- through the two entry points, with the real sandbox -----------------------

_ENTRIES = ["test run", "push verification"]
_KINDS = [
    "complete", "failed", "timed-out", "stopped", "killed-with-command-record",
    "killed-without-command-record", "sigterm-result-written", "push-no-run-record",
]


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    # A detached supervisor takes its user config root, and its output root, from HOME.
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), os.environ["PYTHONPATH"]]))
    return root


def _enter(
    entry: str, root: Path, capsys: pytest.CaptureFixture[str], *, sleep: float = 0, timeout: int = 60
) -> str | None:
    """One passing test run or push verification whose command sleeps *sleep*
    seconds; returns the sweep's line, or None when there is none."""
    repo = make_repo(root)
    if entry == "test run":
        source = (repo / "runner.py").read_text()
        (repo / "runner.py").write_text(f"import time\ntime.sleep({sleep})\n{source}")
        code = main(["run", "full", "--repo-root", str(repo), "--timeout", str(timeout)])
        summary = json.loads(capsys.readouterr().out)
        assert (code, summary["state"]) == (exits.EXIT_OK, "complete"), summary["problem"]
        assert summary["counts"] == {"collected": 3, "passed": 2, "failed": 0, "skipped": 1}
        reports = Path(os.environ[store.REPORTS_DIR_ENV_VAR])
        record = json.loads((reports / summary["run_id"] / store.RESULT_FILE).read_text())
        assert record.get("scratch_sweep") == summary.get("scratch_sweep")
        return record.get("scratch_sweep")
    check = {"name": "unit", "argv": [sys.executable, "-c", f"import time; time.sleep({sleep})"]}
    config = repo / ".clagentic" / "loadout" / "config.yaml"
    config.write_text(yaml.safe_dump({"push": {"verify": [{**check, "timeout_seconds": timeout}]}}))
    section = push_verb._run_verification(repo, body=None, skip=False)
    assert "**unit**: PASS" in section
    lines = [line for line in capsys.readouterr().err.splitlines() if "scratch sweep" in line]
    assert len(lines) <= 1
    return lines[0].removeprefix("push: ") if lines else None


@pytest.mark.real_child_sandbox
@pytest.mark.parametrize("entry", _ENTRIES)
def test_an_entry_point_with_nothing_old_writes_nothing(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    assert _enter(entry, tmp_path / "repo", capsys) is None


@pytest.mark.real_child_sandbox
@pytest.mark.parametrize("entry", _ENTRIES)
def test_an_entry_point_removes_what_ended_runs_left_and_keeps_a_run_at_work(
    tmp_path: Path, base: Path, reports: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, processes_ended: None, entry: str
) -> None:
    # A real detached run at work, in another checkout.
    sleeper = [sys.executable, "-c", "import time; time.sleep(120)", "{junit}"]
    working = make_repo(tmp_path / "working", profile=profile_text(full=sleeper))
    assert main(["run", "full", "--repo-root", str(working), "--detach"]) == exits.EXIT_OK
    run_dir = reports / json.loads(capsys.readouterr().out)["run_id"]
    _wait(lambda: (run_dir / store.COMMAND_FILE).exists())
    at_work = Path(json.loads((run_dir / store.SCRATCH_FILE).read_text())["path"])
    supervisor = json.loads((run_dir / store.PROVENANCE_FILE).read_text())[store.PROCESS_KEY]["pid"]
    try:
        # The sweep reads no record, so what a kind of run left is a directory.
        left = [_dir(base, kind, "junit.xml") for kind in _KINDS]
        _age(monkeypatch)

        line = _enter(entry, tmp_path / "first", capsys)

        assert line == f"scratch sweep: removed {len(_KINDS)}, kept 1 (in use 1)"
        assert not any(path.exists() for path in left) and at_work.is_dir()
    finally:
        # A supervisor killed outright leaves its directory, with its command record.
        os.kill(supervisor, signal.SIGKILL)
    _wait(lambda: not _using(at_work))

    assert _enter(entry, tmp_path / "second", capsys) == "scratch sweep: removed 1, kept 0"
    assert not at_work.exists()


@pytest.mark.real_child_sandbox
@pytest.mark.parametrize("entry", _ENTRIES)
def test_the_sweep_does_not_count_toward_the_commands_timeout(
    tmp_path: Path, base: Path, reports: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    large = _large(base)
    _age(monkeypatch)
    monkeypatch.setattr(scratch_sweep, "SWEEP_SECONDS", 10.0)
    monkeypatch.setattr(scratch_sweep, "_DELETE", _SLOW + scratch_sweep._DELETE)

    # The sweep takes its 10 seconds and the command over 1, within a timeout of 10:
    # counted, the sweep would leave the command nothing; not counted, it has 9 to spare.
    line = _enter(entry, tmp_path / "repo", capsys, sleep=1, timeout=10)

    assert line == "scratch sweep: removed 0, kept 1 (time bound 1)"
    assert _using(base) == []
    assert len(list(Path(f"{large}{scratch_sweep.MARK}").iterdir())) == 2
