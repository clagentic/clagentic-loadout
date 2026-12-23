"""`clagentic-loadout test run`: profile-driven runs, recorded under the reports root."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from _repo_test_support import FAKE_RUNNER, git, make_repo, profile_text, recorded_bases, write_run

from clagentic_loadout.repo_test import exits, report_cmd, run_cmd, store
from clagentic_loadout.repo_test.verb import main


def _sha(owner: str) -> str:
    return hashlib.sha256(owner.encode()).hexdigest()


def _owner(owner: str) -> dict[str, object]:
    """The owner keys a current record holds: exact and lowercased digests, never text."""
    return {"owner_digest": _sha(owner), "owner_digest_exact": True, "owner_digest_lower": _sha(owner.lower())}


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    return root


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict | None, str]:
    code = main(["run", *argv])
    captured = capsys.readouterr()
    return code, (json.loads(captured.out) if captured.out.strip() else None), captured.err


def test_full_run_records_a_passing_run_with_provenance(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_OK
    assert summary["state"] == "complete"
    assert summary["counts"] == {"collected": 3, "passed": 2, "failed": 0, "skipped": 1}
    run = store.load_run(reports, summary["run_id"])
    assert run.head_sha == head
    assert run.dirty is False
    assert run.repo["path"] == str(repo.resolve())
    assert run.result["failing_ids"] == []
    assert stat.S_IMODE(reports.stat().st_mode) == 0o700


def test_two_runs_in_one_second_keep_their_own_directory_and_provenance(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, 0, 0, 0, tzinfo=tz)

    monkeypatch.setattr(store, "datetime", FixedClock)
    repo = make_repo(tmp_path / "repo")

    first = _run(capsys, "full", "--repo-root", str(repo))[1]
    second = _run(capsys, "full", "--repo-root", str(repo))[1]

    assert first["run_id"] != second["run_id"]
    for summary in (first, second):
        assert store.RUN_ID_RE.match(summary["run_id"])
        assert (reports / summary["run_id"] / store.PROVENANCE_FILE).is_file()
    assert sorted(store.run_sort_key(r.run_id) for r in store.list_runs(reports)) == sorted(
        store.run_sort_key(s["run_id"]) for s in (first, second)
    )


def test_a_failing_test_gives_the_failed_exit_and_lists_its_id(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "fail.txt").write_text("x")

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_TESTS_FAILED
    assert summary["failing_id_count"] == 1
    run = store.load_run(reports, summary["run_id"])
    assert run.result["failing_ids"] == ["suite.alpha::test_broken"]
    assert run.dirty is True


def test_files_mode_appends_the_named_files_to_the_declared_command(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")

    code, summary, _ = _run(capsys, "files", "test_good.py", "test_bad.py", "--repo-root", str(repo))

    assert code == exits.EXIT_TESTS_FAILED
    run = store.load_run(reports, summary["run_id"])
    assert run.result["failing_ids"] == ["suite.files::test_bad.py"]
    assert run.result["command"][-2:] == ["test_good.py", "test_bad.py"]


def test_options_and_file_paths_may_come_in_any_order(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")

    code, summary, _ = _run(capsys, "files", "--repo-root", str(repo), "test_good.py", "--timeout", "60", "test_bad.py")

    assert code == exits.EXIT_TESTS_FAILED
    assert summary["command"][-2:] == ["test_good.py", "test_bad.py"]


@pytest.mark.parametrize("raw", ["-x", "missing.py", "../outside.py"])
def test_files_mode_refuses_options_missing_files_and_paths_outside_the_root(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    repo = make_repo(tmp_path / "repo")
    (tmp_path / "outside.py").write_text("")

    code, summary, err = _run(capsys, "files", "--repo-root", str(repo), "--", raw)

    assert code == exits.EXIT_USAGE and summary is None
    assert repr(raw) in err
    assert not reports.exists()


def test_files_mode_needs_a_path_and_the_other_modes_take_none(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")

    assert _run(capsys, "files", "--repo-root", str(repo))[0] == exits.EXIT_USAGE
    assert _run(capsys, "full", "test_good.py", "--repo-root", str(repo))[0] == exits.EXIT_USAGE


def test_impacted_substitutes_the_resolved_base_sha_and_records_it(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD")

    code, summary, _ = _run(capsys, "impacted", "--base", "main", "--repo-root", str(repo))

    assert code == exits.EXIT_OK, summary
    run = store.load_run(reports, summary["run_id"])
    assert run.provenance["base_sha"] == base
    assert recorded_bases(reports / summary["run_id"]) == [base]


def test_impacted_uses_the_profiles_default_base(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo", profile=profile_text(base="main"))

    code, summary, _ = _run(capsys, "impacted", "--repo-root", str(repo))

    assert code == exits.EXIT_OK, summary
    main_sha = git(repo, "rev-parse", "main")
    assert store.load_run(reports, summary["run_id"]).provenance["base_sha"] == main_sha
    assert recorded_bases(reports / summary["run_id"]) == [main_sha]


def test_the_seed_commit_dates_are_pinned(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")

    assert git(repo, "log", "-1", "--format=%aI %cI") == "2026-01-01T00:00:00+00:00 2026-01-01T00:00:00+00:00"


def test_the_stand_in_runner_never_mistakes_a_base_value_for_a_failing_file(tmp_path: Path) -> None:
    # A SHA-shaped base that happens to contain "bad" must not fail the run.
    runner = tmp_path / "runner.py"
    runner.write_text(FAKE_RUNNER)
    junit = tmp_path / "junit.xml"
    forced_base = "0123bad" + "0" * 33

    done = subprocess.run(
        [sys.executable, str(runner), str(junit), f"--base={forced_base}"], capture_output=True, text=True
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert "<failure" not in junit.read_text()
    assert forced_base in junit.read_text()


def test_impacted_without_any_base_names_both_places_to_set_it(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")

    code, _, err = _run(capsys, "impacted", "--repo-root", str(repo))

    assert code == exits.EXIT_NOT_DECLARED
    assert "--base" in err and "test.base" in err


def test_an_unresolvable_base_is_refused_with_the_value(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")

    code, _, err = _run(capsys, "impacted", "--base", "no-such-rev", "--repo-root", str(repo))

    assert code == exits.EXIT_USAGE
    assert "'no-such-rev'" in err


def test_a_mode_the_profile_does_not_declare_is_refused_naming_the_key(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo", profile=profile_text(files=None))

    code, _, err = _run(capsys, "files", "test_good.py", "--repo-root", str(repo))

    assert code == exits.EXIT_NOT_DECLARED
    assert "test.files" in err
    assert not reports.exists()


def test_no_profile_no_test_block_and_an_invalid_profile_are_refused_cleanly(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    assert _run(capsys, "full", "--repo-root", str(bare))[0] == exits.EXIT_PROFILE

    no_block = make_repo(tmp_path / "no-block", profile="class: internal\n")
    code, _, err = _run(capsys, "full", "--repo-root", str(no_block))
    assert code == exits.EXIT_NOT_DECLARED and "`test` block" in err

    invalid = make_repo(tmp_path / "invalid", profile="class: internal\ntest: {full: [run]}\n")
    code, _, err = _run(capsys, "full", "--repo-root", str(invalid))
    assert code == exits.EXIT_PROFILE and "test.full" in err

    assert _run(capsys, "full", "--repo-root", str(tmp_path / "nope"))[0] == exits.EXIT_USAGE
    assert not reports.exists()


def test_a_command_that_writes_no_report_is_unrunnable_and_shows_its_output(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(
        tmp_path / "repo",
        profile=profile_text(full=[sys.executable, "-c", "print('collection exploded')", "{junit}"]),
    )

    code, summary, err = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_UNRUNNABLE
    assert summary["state"] == "unrunnable"
    assert "collection exploded" in err
    assert store.load_run(reports, summary["run_id"]).state == "unrunnable"


def test_a_missing_executable_is_unrunnable_and_names_it(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo", profile=profile_text(full=["no-such-binary-here", "{junit}"]))

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_UNRUNNABLE
    assert "no-such-binary-here" in summary["problem"]


def test_a_timeout_ends_the_command_and_records_a_timed_out_run(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(
        tmp_path / "repo",
        profile=profile_text(full=[sys.executable, "-c", "import time; time.sleep(60)", "{junit}"]),
    )

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo), "--timeout", "0.5")

    assert code == exits.EXIT_UNRUNNABLE
    assert summary["state"] == "timed_out"
    assert "timed out" in summary["problem"]


def test_a_repo_outside_a_git_work_tree_runs_with_null_commit_fields(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "plain", git_init=False)

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_OK
    run = store.load_run(reports, summary["run_id"])
    assert run.head_sha is None and run.dirty is None
    assert run.repo["is_git"] is False and run.repo["path"] == str(repo.resolve())


@pytest.mark.parametrize(
    ("origin", "recorded"),
    [
        (
            "https://user:secret-value@git.example.test:8443/o/r.git",
            {
                "host": "git.example.test",
                "port": 8443,
                "owner": None,
                **_owner("o"),
                "name": "r",
            },
        ),
        (
            "https://secret-value@git.example.test/Mixed-Case/r.git",
            {
                "host": "git.example.test",
                "port": None,
                "owner": None,
                **_owner("Mixed-Case"),
                "name": "r",
            },
        ),
        (
            "https://git.example.test/secret-value/r.git",
            {
                "host": "git.example.test",
                "port": None,
                "owner": None,
                **_owner("secret-value"),
                "name": "r",
            },
        ),
        ("https://git.example.test/o/r.git?access_token=secret-value", None),
        ("https://git.example.test/o/r.git#secret-value", None),
        (
            "https://user:secret-value@gitlab.example.test/group/sub/repo.git",
            {
                "host": "gitlab.example.test",
                "port": None,
                "owner": None,
                **_owner("group/sub"),
                "name": "repo",
            },
        ),
        (
            "https://secret-value@dev.example.test/org/project/_git/repo",
            {
                "host": "dev.example.test",
                "port": None,
                "owner": None,
                **_owner("org/project/_git"),
                "name": "repo",
            },
        ),
        (
            "https://git.example.test/secret-value/o/r.git",
            {
                "host": "git.example.test",
                "port": None,
                "owner": None,
                **_owner("secret-value/o"),
                "name": "r",
            },
        ),
    ],
    ids=[
        "userinfo-password-port",
        "mixed-case-owner",
        "token-like-owner",
        "query",
        "fragment",
        "gitlab-subgroup",
        "azure-git",
        "path",
    ],
)
def test_the_remote_is_recorded_as_parts_and_never_as_text(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], origin: str, recorded: dict[str, str] | None
) -> None:
    repo = make_repo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", origin)

    _, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    run = store.load_run(reports, summary["run_id"])
    assert run.repo["remote"] == recorded and "remote_url" not in run.repo
    assert run.provenance["schema"] == 4
    result_text = (reports / summary["run_id"] / "result.json").read_text()
    assert "secret-value" not in result_text
    assert "secret-value" not in json.dumps(dict(run.provenance))
    assert "secret-value" not in json.dumps(summary)
    if recorded and recorded.get("owner_digest"):
        assert not any(segment in json.dumps(run.repo["remote"]) for segment in ("group", "sub", "org", "project"))


def test_a_malformed_remote_is_recorded_as_null_and_the_run_proceeds(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://[")

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_OK
    assert store.load_run(reports, summary["run_id"]).repo["remote"] is None


def test_the_child_exit_code_is_never_the_verbs_exit_code(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(
        tmp_path / "repo",
        profile=profile_text(
            full=[sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('<testsuite/>'); sys.exit(64)", "{junit}"]
        ),
    )

    code, summary, _ = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_TESTS_FAILED
    assert summary["command_exit_code"] == 64
    assert summary["failing_id_count"] == 0
    assert "exited 64" in summary["problem"]


def test_an_unwritable_reports_root_is_a_clean_store_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the reports root should be")
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(blocker / "reports"))
    repo = make_repo(tmp_path / "repo")

    code, _, err = _run(capsys, "full", "--repo-root", str(repo))

    assert code == exits.EXIT_STORE_WRITE
    assert "cannot record run" in err


@pytest.mark.parametrize(
    ("options", "named"),
    [
        (["--env", "PATH=/elsewhere"], "'PATH'"),
        (["--env", "TMPDIR=/elsewhere"], "'TMPDIR'"),
        (["--env", "HOME=/elsewhere"], "--isolated-home"),
        (["--env", "LD_PRELOAD=/elsewhere"], "'LD_PRELOAD'"),
        (["--env", "lowercase=x"], "'lowercase'"),
        (["--env", "NOT_A_PAIR"], "'NOT_A_PAIR'"),
        (["--env", "=x"], "''"),
        (["--env", "EXAMPLE_NAME=a", "--env", "EXAMPLE_NAME=b"], "EXAMPLE_NAME"),
    ],
)
def test_a_reserved_or_malformed_env_override_is_refused_before_any_run_is_recorded(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], options: list[str], named: str
) -> None:
    repo = make_repo(tmp_path / "repo")

    code, summary, err = _run(capsys, "full", "--repo-root", str(repo), *options)

    assert code == exits.EXIT_USAGE and summary is None
    assert named in err
    assert not reports.exists()


@pytest.mark.parametrize(
    ("options", "isolated", "names"),
    [
        ([], False, []),
        (["--isolated-home"], True, []),
        (["--env", "EXAMPLE_SECRET=hunter2", "--env", "EXAMPLE_OTHER=x"], False, ["EXAMPLE_SECRET", "EXAMPLE_OTHER"]),
    ],
)
@pytest.mark.parametrize("mode", ["full", "impacted", "files", "tier"])
def test_the_options_reach_the_sandbox_in_every_mode_and_the_record_holds_names_only(
    tmp_path: Path,
    reports: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    options: list[str],
    isolated: bool,
    names: list[str],
) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(
        run_cmd, "sandboxed_argv", lambda argv, **kwargs: seen.append(kwargs) or list(argv)
    )
    runner = [sys.executable, "runner.py", "{junit}"]
    repo = make_repo(tmp_path / "repo", profile=profile_text(tiers={"slow": runner}))
    target = {"files": ["test_good.py"], "tier": ["slow"]}.get(mode, [])
    base = ["--base", "HEAD"] if mode == "impacted" else []

    code, summary, _ = _run(capsys, mode, *target, "--repo-root", str(repo), *base, *options)

    assert code == exits.EXIT_OK
    assert summary["isolated_home"] is isolated and summary["env_overrides"] == names
    assert seen[0]["isolated_home"] is isolated
    assert list(seen[0]["env_overrides"]) == names
    run = store.load_run(reports, summary["run_id"])
    assert run.provenance["isolated_home"] is isolated and run.provenance["env_overrides"] == names
    stored = "".join(path.read_text(errors="replace") for path in reports.rglob("*") if path.is_file())
    assert "hunter2" not in stored and "hunter2" not in json.dumps(summary)


def test_a_record_from_before_the_options_reads_as_neither_used(reports: Path) -> None:

    reports.mkdir()
    write_run(reports, "20260101T000000Z-10")
    summary = report_cmd.summary_of(store.load_run(reports, "20260101T000000Z-10"))

    assert summary["isolated_home"] is False and summary["env_overrides"] == []
