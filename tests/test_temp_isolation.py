"""No test, and no process a test starts, reaches the host's temp location."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _repo_test_support import make_repo

from clagentic_loadout import child_sandbox
from clagentic_loadout.push import verify_run
from clagentic_loadout.push.verify_config import VerifyEntry
from clagentic_loadout.repo_test import exits, store
from clagentic_loadout.repo_test.verb import main

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(tmp_path / "reports"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), os.environ["PYTHONPATH"]]))
    return Path(os.environ["TMPDIR"])


@pytest.mark.parametrize("detach", [False, True], ids=["foreground", "detached supervisor"])
def test_a_run_makes_its_directory_in_the_private_location(
    tmp_path: Path, private: Path, capsys: pytest.CaptureFixture[str], detach: bool
) -> None:
    repo = make_repo(tmp_path / "repo")

    code = main(["run", "full", "--repo-root", str(repo), *(["--detach"] if detach else [])])
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert code == exits.EXIT_OK
    assert main(["report", run_id, "--wait", "120"]) == exits.EXIT_OK

    scratch = json.loads((tmp_path / "reports" / run_id / store.SCRATCH_FILE).read_text())
    assert Path(scratch["path"]).parent == private


@pytest.mark.real_child_sandbox
def test_a_sandboxed_push_verification_gets_a_directory_in_the_private_location(
    tmp_path: Path, private: Path
) -> None:
    entry = VerifyEntry(
        name="where", argv=(sys.executable, "-c", "import os; print(os.environ['TMPDIR'])"), timeout_seconds=60
    )

    result = verify_run.run_verify_entry(entry, tmp_path)

    assert result.passed, (result.exit_code, result.start_error, result.stderr_tail)
    assert Path(result.stdout_tail.strip()).parent == private


@pytest.mark.parametrize("where", ["test process", "started process"])
def test_a_run_that_would_reach_the_hosts_temp_location_fails(
    monkeypatch: pytest.MonkeyPatch, private: Path, _private_temp_root: Path, where: str
) -> None:
    host = _private_temp_root.parent
    before = sorted(host.glob(f"{child_sandbox.WORK_DIR_PREFIX}*"))
    monkeypatch.setenv("TMPDIR", str(host))
    monkeypatch.setattr("tempfile.tempdir", None)

    if where == "test process":
        with pytest.raises(AssertionError, match="would reach the temp location"):
            child_sandbox.OutputDir.create()
    else:
        # The source names the package, which is what makes the shim guard it.
        done = subprocess.run(
            [sys.executable, "-c", "from clagentic_loadout import child_sandbox; child_sandbox.OutputDir.create()"],
            capture_output=True,
            text=True,
        )
        assert done.returncode != 0 and "would reach the temp location" in done.stderr

    assert sorted(host.glob(f"{child_sandbox.WORK_DIR_PREFIX}*")) == before
