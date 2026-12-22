"""A pre_check declared `detached_recorded: true` runs as a recorded run that
outlives the merge call, and a later `loadout-merge` reads the record.

Every case drives the real `loadout-merge` entry point against a real git repo
and a real supervisor process; the checks are short real commands. Only the git
host's HTTP surface is a canned double."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from clagentic_loadout.merge import detached_pre_check, verb
from clagentic_loadout.merge.detached_pre_check import ROOT_ENV_VAR
from clagentic_loadout.merge.post_merge import PostMergeConfigError, validate_post_merge_steps
from tests._gate_repo import GateRepo, commit_files, init_gate_repo
from tests._support.gate_merge import run_gate_merge as _merge

pytestmark = pytest.mark.usefixtures("processes_ended")

_PY = sys.executable
_SRC = str(Path(__file__).resolve().parents[1] / "src")
_PENDING = verb.EXIT_PRE_CHECK_PENDING


@pytest.fixture(autouse=True)
def _supervisor_can_import_the_package(monkeypatch):
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(filter(None, [_SRC, os.environ.get("PYTHONPATH", "")]))
    )


def _step(code: str, **extra) -> dict:
    return {"cmd": [_PY, "-c", code], "on_failure": "fail", "detached_recorded": True, **extra}


def _counting(marker: Path, then: str = "") -> dict:
    return _step(f"open({str(marker)!r}, 'a').write('x'); {then}")


def _repo(tmp_path, steps) -> GateRepo:
    gate = {"required_reviewer_roles": [], "pre_checks": steps}
    return init_gate_repo(tmp_path / "shared", tracked_gate=gate)


def _key_dirs() -> list[Path]:
    root = Path(os.environ[ROOT_ENV_VAR])
    return sorted(
        path
        for path in root.glob("pr*/*")
        if path.is_dir() and not path.name.startswith((".", "retired-"))
    )


def _retired_dirs() -> list[Path]:
    return sorted(Path(os.environ[ROOT_ENV_VAR]).glob("pr*/retired-*"))


def _provenance(directory: Path) -> dict:
    return json.loads((directory / "provenance.json").read_text(encoding="utf-8"))


def _wait_for_result(directory: Path) -> None:
    deadline = time.monotonic() + 30
    while not (directory / "result.json").exists():
        assert time.monotonic() < deadline, "the run did not end"
        time.sleep(0.05)


class TestAC1AFirstMergeStartsOneRunAndExitsPending:
    def test_one_run_is_started_nothing_is_merged_and_the_run_and_key_are_printed(
        self, tmp_path, capsys
    ):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker, "import time; time.sleep(2)")])
        calls: list[str] = []
        assert _merge(repo, calls) == _PENDING
        assert calls == []
        (directory,) = _key_dirs()
        provenance = _provenance(directory)
        err = capsys.readouterr().err
        assert provenance["run_id"] in err
        for value in (repo.base_sha, repo.head_sha, provenance["key"]["gate_blob"], provenance["key"]["tree_sha"]):
            assert value in err
        # The clone is the fixed child of the run directory while the run lasts, and
        # no clone path is recorded anywhere for a cleanup to read back.
        assert (directory / "clone").is_dir()
        assert "clone" not in provenance
        _wait_for_result(directory)
        assert not (directory / "clone").exists()
        assert marker.read_text(encoding="utf-8") == "x"


class TestAC2ACleanRecordPassesWithoutASecondRun:
    def test_the_second_call_passes_merges_and_names_the_run_and_key(self, tmp_path, capsys):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker)])
        assert _merge(repo) == _PENDING
        (directory,) = _key_dirs()
        run_id = _provenance(directory)["run_id"]
        _wait_for_result(directory)
        calls: list[str] = []
        capsys.readouterr()
        assert _merge(repo, calls) == verb.EXIT_OK
        assert len(calls) == 1
        assert marker.read_text(encoding="utf-8") == "x", "no second run"
        assert _key_dirs() == [directory]
        records = "".join(
            path.read_text(encoding="utf-8")
            for path in Path(os.environ["CLAGENTIC_LOADOUT_VERDICT_RECORDS_DIR"]).rglob("*.json")
        )
        assert f"detached run {run_id} at base {repo.base_sha}" in records
        assert run_id in capsys.readouterr().err


class TestAC3AChangedKeyIsStale:
    def test_a_moved_base_reports_both_keys_and_starts_a_new_run(self, tmp_path, capsys):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker)])
        assert _merge(repo) == _PENDING
        (old,) = _key_dirs()
        _wait_for_result(old)
        old_key = _provenance(old)["key"]
        repo.base_sha = commit_files(repo.path, {"base-only.txt": "b\n"}, "base moves")
        capsys.readouterr()
        calls: list[str] = []
        assert _merge(repo, calls) == _PENDING
        assert calls == []
        err = capsys.readouterr().err
        assert "is stale" in err and "recorded key" in err and "live key" in err
        assert old_key["base_sha"] in err and repo.base_sha in err
        new = [path for path in _key_dirs() if path != old]
        assert len(new) == 1
        assert _provenance(new[0])["key"]["base_sha"] == repo.base_sha
        _wait_for_result(new[0])


_TIMED_OUT = "import time; time.sleep(30)"


def _kill_supervisor(directory: Path) -> None:
    deadline = time.monotonic() + 30
    while not (directory / "process.json").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    pid = json.loads((directory / "process.json").read_text(encoding="utf-8"))["pid"]
    os.killpg(pid, signal.SIGKILL)
    deadline = time.monotonic() + 30
    while Path(f"/proc/{pid}/stat").exists() and "Z" not in Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]:
        assert time.monotonic() < deadline
        time.sleep(0.05)


class TestAC4AFailedRecordRefusesOnceAndIsRetired:
    @pytest.mark.parametrize("how", ["failed", "timed_out", "interrupted"])
    def test_the_refusal_names_the_record_retires_it_and_the_next_call_starts_afresh(
        self, tmp_path, capsys, how
    ):
        if how == "failed":
            step = _counting(tmp_path / "ran", "raise SystemExit(1)")
        elif how == "timed_out":
            step = _counting(tmp_path / "ran", _TIMED_OUT) | {"timeout_seconds": 1}
        else:
            step = _counting(tmp_path / "ran", _TIMED_OUT)
        repo = _repo(tmp_path, [step])
        assert _merge(repo) == _PENDING
        (directory,) = _key_dirs()
        first_run = _provenance(directory)["run_id"]
        if how == "interrupted":
            _kill_supervisor(directory)
        capsys.readouterr()
        calls: list[str] = []
        assert _merge(repo, calls, ("--wait-pre-check", "30")) == verb.EXIT_PRE_CHECKS_FAILED
        assert calls == []
        err = capsys.readouterr().err
        assert first_run in err and str(directory) in err and how in err
        assert _key_dirs() == []
        assert len(_retired_dirs()) == 1
        assert not (_retired_dirs()[0] / "clone").exists()
        assert _merge(repo) == _PENDING
        (fresh,) = _key_dirs()
        assert _provenance(fresh)["run_id"] != first_run
        if how == "interrupted":
            _kill_supervisor(fresh)


class TestAC4AnUnexpectedSupervisorErrorIsNeverAPass:
    def test_a_type_error_records_a_non_passing_state_and_the_next_merge_refuses(
        self, tmp_path, capsys, monkeypatch
    ):
        # The supervisor runs in this process so the error can be injected; it dies
        # with the error exactly as the real one would, after its finally block ran.
        def boom(*args, **kwargs):
            raise TypeError("unexpected shape")

        class _Supervisor:
            def __init__(self, argv, **kwargs):
                self.pid = os.getpid()
                with pytest.raises(TypeError):
                    detached_pre_check.main(argv[3:])

        monkeypatch.setattr(detached_pre_check, "run_post_merge_steps", boom)
        monkeypatch.setattr(
            detached_pre_check,
            "subprocess",
            types.SimpleNamespace(
                **{
                    **{name: getattr(subprocess, name) for name in dir(subprocess)},
                    "Popen": _Supervisor,
                }
            ),
        )
        repo = _repo(tmp_path, [_counting(tmp_path / "ran")])
        capsys.readouterr()
        # The in-process supervisor has ended by the time the starting call reads
        # the record, so that same call refuses; a pass would merge.
        calls: list[str] = []
        assert _merge(repo, calls) == verb.EXIT_PRE_CHECKS_FAILED
        assert calls == []
        (retired,) = _retired_dirs()
        result = json.loads((retired / "result.json").read_text(encoding="utf-8"))
        assert result["state"] != "complete"
        assert str(retired) in capsys.readouterr().err


class TestARecordsRootInsideAnUntrustedPathRefusesOnTheReadPath:
    def test_a_record_already_present_there_is_never_read_as_a_pass(
        self, tmp_path, capsys, monkeypatch
    ):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker)])
        assert _merge(repo) == _PENDING
        (directory,) = _key_dirs()
        _wait_for_result(directory)
        # Move the clean record under the repository path, where it would count as a pass.
        planted_root = repo.path / "planted-records"
        planted_root.mkdir()
        directory.parent.rename(planted_root / directory.parent.name)
        monkeypatch.setenv(ROOT_ENV_VAR, str(planted_root))
        capsys.readouterr()
        calls: list[str] = []
        assert _merge(repo, calls) == verb.EXIT_PRE_CHECKS_FAILED
        assert calls == []
        assert "cannot use the detached pre_check root" in capsys.readouterr().err
        assert marker.read_text(encoding="utf-8") == "x", "no second run"


class TestAC5ARunningRecordStartsNoSecondRun:
    def test_pending_without_the_wait_and_resolved_with_it(self, tmp_path):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker, "import time; time.sleep(3)")])
        assert _merge(repo) == _PENDING
        assert _merge(repo) == _PENDING
        assert len(_key_dirs()) == 1
        calls: list[str] = []
        assert _merge(repo, calls, ("--wait-pre-check", "30")) == verb.EXIT_OK
        assert len(calls) == 1
        assert marker.read_text(encoding="utf-8") == "x"


class TestAC6AnUndeclaredPreCheckIsUnchanged:
    def test_an_in_call_check_runs_in_call_and_leaves_no_record(self, tmp_path):
        marker = tmp_path / "ran"
        step = {"cmd": [_PY, "-c", f"open({str(marker)!r}, 'w').write('x')"], "on_failure": "fail"}
        repo = _repo(tmp_path, [step])
        calls: list[str] = []
        assert _merge(repo, calls) == verb.EXIT_OK
        assert marker.read_text(encoding="utf-8") == "x" and len(calls) == 1
        assert not Path(os.environ[ROOT_ENV_VAR]).exists()


class TestInCallChecksRunBeforeARecordedOneIsStarted:
    def test_a_failing_in_call_check_declared_after_a_recorded_one_starts_no_run(self, tmp_path):
        recorded_marker = tmp_path / "recorded-ran"
        in_call = {"cmd": [_PY, "-c", "raise SystemExit(1)"], "on_failure": "fail"}
        repo = _repo(tmp_path, [_counting(recorded_marker), in_call])
        calls: list[str] = []
        assert _merge(repo, calls) == verb.EXIT_PRE_CHECKS_FAILED
        assert calls == []
        assert not Path(os.environ[ROOT_ENV_VAR]).exists()
        assert not recorded_marker.exists()


class TestAC7ReportOnlyStartsNoRun:
    def test_no_record_is_pending_and_a_clean_record_reports_passed(self, tmp_path, capsys):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker)])
        assert _merge(repo, None, ("--report-only",)) == _PENDING
        assert not Path(os.environ[ROOT_ENV_VAR]).exists()
        assert not marker.exists()
        assert _merge(repo) == _PENDING
        (directory,) = _key_dirs()
        _wait_for_result(directory)
        capsys.readouterr()
        calls: list[str] = []
        assert _merge(repo, calls, ("--report-only",)) == verb.EXIT_OK
        assert calls == []
        assert "pre_check passed" in capsys.readouterr().err

    def test_a_stale_record_is_reported_and_no_run_is_started(self, tmp_path, capsys):
        repo = _repo(tmp_path, [_counting(tmp_path / "ran")])
        assert _merge(repo) == _PENDING
        (old,) = _key_dirs()
        _wait_for_result(old)
        repo.base_sha = commit_files(repo.path, {"base-only.txt": "b\n"}, "base moves")
        capsys.readouterr()
        assert _merge(repo, None, ("--report-only",)) == _PENDING
        assert "is stale" in capsys.readouterr().err
        assert _key_dirs() == [old]


class TestAC8RacingCallsStartOneRun:
    def test_two_invocations_for_one_key_start_exactly_one_run(self, tmp_path):
        marker = tmp_path / "ran"
        repo = _repo(tmp_path, [_counting(marker, "import time; time.sleep(2)")])
        codes: list[int] = []
        barrier = threading.Barrier(2)

        def call() -> None:
            barrier.wait()
            codes.append(_merge(repo))

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert codes == [_PENDING, _PENDING]
        (directory,) = _key_dirs()
        assert len(list(directory.parent.iterdir())) == 1
        _wait_for_result(directory)
        assert marker.read_text(encoding="utf-8") == "x"


class TestAC9TheKeyIsForPreChecksOnly:
    _STEP = {"cmd": ["true"], "detached_recorded": "not-a-bool"}

    def test_post_merge_validation_does_not_know_the_key(self):
        validate_post_merge_steps([self._STEP])

    def test_the_pre_checks_loader_validates_it(self):
        with pytest.raises(PostMergeConfigError, match="detached_recorded"):
            validate_post_merge_steps([self._STEP], allow_detached_recorded=True)
        with pytest.raises(PostMergeConfigError, match="incompatible"):
            validate_post_merge_steps(
                [{"cmd": ["true"], "detached_recorded": True, "detaches": True}],
                allow_detached_recorded=True,
            )
