"""`clagentic-loadout test report`: reading recorded runs by id, read-only."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from _repo_test_support import make_repo, tree_snapshot, write_run, write_unfinished_run

from clagentic_loadout.repo_test import exits, store
from clagentic_loadout.repo_test.provenance import remote_parts
from clagentic_loadout.repo_test.verb import main

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_A2 = "a" * 7 + "c" * 33


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    root.mkdir()
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    # Not inside any git work tree, so `latest` is not scoped by the caller's repository.
    outside = tmp_path / "outside-git"
    outside.mkdir()
    monkeypatch.chdir(outside)
    return root


def _report(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["report", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_latest_is_the_newest_finished_run_and_summary_is_the_default(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, "20260102T000000Z-11", head_sha=SHA_B, failing=["t::a"])
    write_run(reports, "20260103T000000Z-12", head_sha=SHA_B, finished=False)

    code, out, _ = _report(capsys)

    summary = json.loads(out)
    assert code == exits.EXIT_OK
    assert summary["run_id"] == "20260102T000000Z-11"
    assert summary["head_sha"] == SHA_B and summary["dirty"] is False and summary["commit_known"]
    assert summary["failing_id_count"] == 1
    assert summary["repo"]["path"] == "/repos/alpha"


def test_latest_is_filtered_by_repo_path_name_or_remote(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", repo_path="/repos/alpha", remote_url="https://h.example.test/o/alpha.git")
    write_run(reports, "20260102T000000Z-11", repo_path="/repos/beta", remote_url="https://h.example.test/o/beta.git")

    for wanted, expected in [
        ("alpha", "20260101T000000Z-10"),
        ("/repos/beta", "20260102T000000Z-11"),
        ("https://h.example.test/o/alpha.git", "20260101T000000Z-10"),
    ]:
        code, out, _ = _report(capsys, "latest", "--repo", wanted)
        assert code == exits.EXIT_OK and json.loads(out)["run_id"] == expected

    code, _, err = _report(capsys, "latest", "--repo", "gamma")
    assert code == exits.EXIT_NO_RUNS and "'gamma'" in err


RUNNING_ID = "20260102T000000Z-11"


@pytest.mark.parametrize(
    ("finished", "running", "scoped", "code", "stderr_has"),
    [
        ([], [("alpha", RUNNING_ID)], False, exits.EXIT_STILL_RUNNING, [RUNNING_ID, "2026-01-01T00:00:00", "still running"]),
        ([], [("alpha", RUNNING_ID)], True, exits.EXIT_STILL_RUNNING, [RUNNING_ID, "still running"]),
        ([], [("beta", RUNNING_ID)], False, exits.EXIT_NO_RUNS, ["no finished test run for repository 'alpha'"]),
        ([], [], False, exits.EXIT_NO_RUNS, ["no finished test run for repository 'alpha'"]),
        ([("alpha", "20260101T000000Z-10")], [("alpha", RUNNING_ID)], False, exits.EXIT_OK, []),
        ([("alpha", "20260101T000000Z-10")], [("beta", RUNNING_ID)], None, exits.EXIT_OK, []),
    ],
    ids=[
        "running-only-repo",
        "running-only-cwd",
        "other-repo-running",
        "no-run",
        "finished-and-newer-running",
        "no-git-cwd-other-repo-running",
    ],
)
def test_latest_with_no_finished_run_names_a_running_one_and_exits_still_running(
    tmp_path: Path,
    reports: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    finished: list[tuple[str, str]],
    running: list[tuple[str, str]],
    scoped: bool | None,
    code: int,
    stderr_has: list[str],
) -> None:
    project = make_repo(tmp_path / "alpha")
    paths = {"alpha": str(project.resolve()), "beta": "/repos/beta"}
    for name, run_id in finished:
        write_run(reports, run_id, repo_path=paths[name])
    for name, run_id in running:
        write_unfinished_run(reports, run_id, paths[name], alive=True)
    if scoped:
        monkeypatch.chdir(project)

    # None: no --repo and a directory in no git tree (the `reports` fixture's).
    argv = ["latest"] if scoped is not False else ["latest", "--repo", "alpha"]
    got, out, err = _report(capsys, *argv)

    assert got == code
    assert all(text in err for text in stderr_has)
    if code == exits.EXIT_OK:
        assert json.loads(out)["run_id"] == finished[0][1]


def test_latest_wait_returns_the_run_that_finishes_while_waiting_and_names_a_running_one_at_the_deadline(
    reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_unfinished_run(reports, RUNNING_ID, "/repos/alpha", alive=True)

    code, _, err = _report(capsys, "latest", "--repo", "alpha", "--wait", "0")
    assert code == exits.EXIT_STILL_RUNNING and RUNNING_ID in err

    def finish(_seconds: float) -> None:
        (reports / RUNNING_ID / store.RESULT_FILE).write_text(
            json.dumps({"schema": 1, "run_id": RUNNING_ID, "state": store.STATE_COMPLETE, "failing_ids": []})
        )

    monkeypatch.setattr("time.sleep", finish)
    code, out, _ = _report(capsys, "latest", "--repo", "alpha", "--wait", "30")
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == RUNNING_ID


def test_the_run_id_may_follow_the_options(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10", repo_path="/repos/alpha")
    write_run(reports, "20260102T000000Z-11", repo_path="/repos/beta")

    code, out, _ = _report(capsys, "--repo", "alpha", "latest")
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"

    code, out, _ = _report(capsys, "--failing-ids", "20260102T000000Z-11")
    assert code == exits.EXIT_OK and out == ""


def test_an_explicit_run_id_is_loaded_and_a_missing_one_is_named(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10")

    assert _report(capsys, "20260101T000000Z-10")[0] == exits.EXIT_OK
    code, _, err = _report(capsys, "20260101T000000Z-99")
    assert code == exits.EXIT_BAD_RUN_ID and "20260101T000000Z-99" in err


@pytest.mark.parametrize(
    "run_id",
    ["../escape", "..", "/etc", "20260101T000000Z-10/../..", "20260101T000000Z-10\n", "x", "20260101T000000Z-"],
)
def test_a_run_id_outside_the_grammar_is_refused_before_it_touches_a_path(
    reports: Path, capsys: pytest.CaptureFixture[str], run_id: str
) -> None:
    code, _, err = _report(capsys, "--", run_id)

    assert code == exits.EXIT_BAD_RUN_ID
    assert "is not a run id" in err


def test_a_run_directory_that_is_a_symlink_is_refused(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "elsewhere").mkdir()
    elsewhere = write_run(tmp_path / "elsewhere", "20260101T000000Z-10")
    (reports / "20260101T000000Z-10").symlink_to(elsewhere, target_is_directory=True)

    code, _, err = _report(capsys, "20260101T000000Z-10")

    assert code == exits.EXIT_BAD_RUN_ID and "symlink" in err


def test_an_unfinished_run_is_not_a_report(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10", finished=False)

    code, _, err = _report(capsys, "20260101T000000Z-10")

    assert code == exits.EXIT_BAD_RUN_ID and "not finished" in err


def test_a_missing_reports_root_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(tmp_path / "never-created"))

    code, out, err = _report(capsys)

    assert code == exits.EXIT_NO_RUNS and out == ""
    assert str(tmp_path / "never-created") in err
    assert not (tmp_path / "never-created").exists()


def test_failing_ids_are_printed_sorted_one_per_line(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10", failing=["z::t", "a::t"])

    code, out, _ = _report(capsys, "--failing-ids")

    assert code == exits.EXIT_OK and out == "a::t\nz::t\n"


def test_an_unrunnable_run_refuses_failing_ids_and_diff_instead_of_reporting_an_empty_set(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", state=store.STATE_UNRUNNABLE)
    write_run(reports, "20260102T000000Z-11")

    code, out, err = _report(capsys, "20260101T000000Z-10", "--failing-ids")
    assert code == exits.EXIT_DIFF_REFUSED and out == "" and "unrunnable" in err

    code, _, err = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")
    assert code == exits.EXIT_DIFF_REFUSED and "unrunnable" in err


def test_sha_selects_the_newest_clean_run_for_that_commit_by_full_sha_or_prefix(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, "20260102T000000Z-11", head_sha=SHA_A)
    write_run(reports, "20260103T000000Z-12", head_sha=SHA_B)

    for sha in (SHA_A, SHA_A[:7], SHA_A[:12].upper()):
        code, out, _ = _report(capsys, "latest", "--sha", sha)
        assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260102T000000Z-11"


def test_sha_never_falls_back_to_latest_and_names_what_exists(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, "20260102T000000Z-11", head_sha=None, dirty=None)

    code, out, err = _report(capsys, "latest", "--sha", SHA_B)

    assert code == exits.EXIT_SHA_NO_MATCH and out == ""
    assert SHA_A[:12] in err and "commit unknown" in err


def test_sha_skips_dirty_runs_and_runs_that_recorded_no_commit(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A, dirty=True)
    write_run(reports, "20260102T000000Z-11", head_sha=None, dirty=None)

    code, _, err = _report(capsys, "--sha", SHA_A)

    assert code == exits.EXIT_SHA_NO_MATCH and "dirty" in err


def test_an_ambiguous_sha_prefix_is_refused(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, "20260102T000000Z-11", head_sha=SHA_A2)

    code, _, err = _report(capsys, "--sha", SHA_A[:7])

    assert code == exits.EXIT_SHA_NO_MATCH and "ambiguous" in err


@pytest.mark.parametrize("sha", ["abc", "xyz1234", "a" * 41])
def test_a_malformed_sha_is_a_usage_error(reports: Path, capsys: pytest.CaptureFixture[str], sha: str) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)

    assert _report(capsys, "--sha", sha)[0] == exits.EXIT_USAGE


def test_repo_and_sha_cannot_be_combined_with_an_explicit_run_id(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)

    assert _report(capsys, "20260101T000000Z-10", "--sha", SHA_A)[0] == exits.EXIT_USAGE


def test_diff_lists_head_only_base_only_and_the_shared_count(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = "https://h.example.test/o/alpha.git"
    write_run(reports, "20260101T000000Z-10", failing=["t::both", "t::old"], remote_url=remote)
    write_run(reports, "20260102T000000Z-11", failing=["t::both", "t::new"], remote_url=remote)

    code, out, _ = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")

    assert code == exits.EXIT_OK
    assert json.loads(out) == {
        "head_run": "20260102T000000Z-11",
        "base_run": "20260101T000000Z-10",
        "head_only": ["t::new"],
        "base_only": ["t::old"],
        "shared_count": 1,
        "repo_check": "same",
    }


PARTS = {"host": "h.example.test", "owner": "o", "name": "alpha"}


CURRENT_O = remote_parts("https://h.example.test/o/alpha.git")
LEGACY_GS = {**PARTS, "owner": None, "owner_digest": hashlib.sha256(b"g/s").hexdigest()}


@pytest.mark.parametrize(
    ("remote", "wanted"),
    [
        (PARTS, "alpha"),
        (PARTS, "o/alpha"),
        (PARTS, "h.example.test/o/alpha"),
        (PARTS, "https://h.example.test/o/alpha.git"),
        (PARTS, "/repos/alpha"),
        (CURRENT_O, "o/alpha"),
        (CURRENT_O, "https://h.example.test/o/alpha.git"),
        (LEGACY_GS, "https://h.example.test/G/S/alpha"),
    ],
    ids=[
        "legacy-plaintext-name",
        "legacy-plaintext-owner-name",
        "legacy-plaintext-host-form",
        "legacy-plaintext-url",
        "legacy-plaintext-path",
        "current-owner-name",
        "current-url",
        "legacy-lowercased-nested",
    ],
)
def test_latest_finds_a_run_whose_remote_is_recorded_as_parts(
    reports: Path, capsys: pytest.CaptureFixture[str], remote: dict, wanted: str
) -> None:
    write_run(reports, "20260101T000000Z-10", repo_path="/repos/alpha", remote=remote)
    write_run(reports, "20260102T000000Z-11", repo_path="/repos/beta", remote={**PARTS, "name": "beta"})

    code, out, _ = _report(capsys, "latest", "--repo", wanted)

    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"


def test_diff_compares_an_old_format_run_with_a_new_format_run_of_the_same_remote(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", failing=["t::a"], remote_url="https://h.example.test/o/alpha.git")
    write_run(reports, "20260102T000000Z-11", failing=["t::a"], remote=PARTS)
    write_run(reports, "20260103T000000Z-12", failing=["t::a"], remote={**PARTS, "name": "beta"})

    code, out, _ = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")
    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "same"

    code, _, err = _report(capsys, "20260103T000000Z-12", "--diff", "20260101T000000Z-10")
    assert code == exits.EXIT_DIFF_REFUSED and "different repositories" in err

    code, out, _ = _report(capsys, "20260101T000000Z-10")
    assert code == exits.EXIT_OK and json.loads(out)["repo"]["remote_url"] == "https://h.example.test/o/alpha.git"


def test_diff_reads_schema_2_and_3_records_and_distinct_ports_are_distinct_repositories(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    digest = hashlib.sha256(b"g/s").hexdigest()
    nested = {"host": "h.example.test", "owner": None, "owner_digest": digest, "name": "alpha"}
    write_run(reports, "20260105T000000Z-14", failing=["t::a"], remote={**nested, "owner_digest": "0" * 64})
    write_run(reports, "20260101T000000Z-10", failing=["t::a"], remote=PARTS)
    write_run(reports, "20260102T000000Z-11", failing=["t::a"], remote={**PARTS, "port": 8443})
    write_run(reports, "20260103T000000Z-12", failing=["t::a"], remote=nested)
    write_run(reports, "20260104T000000Z-13", failing=["t::a"], remote=nested, repo_path="/elsewhere/alpha")
    write_run(reports, "20260106T000000Z-15", failing=["t::a"], remote={**PARTS, "port": None})

    code, out, _ = _report(capsys, "20260104T000000Z-13", "--diff", "20260103T000000Z-12")
    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "same"

    # A schema 2 record never stored a port: its port is unknown, so it matches h:8443.
    code, out, _ = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")
    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "same"

    # Two schema 3 records with known, different ports stay distinct.
    code, _, err = _report(capsys, "20260102T000000Z-11", "--diff", "20260106T000000Z-15")
    assert code == exits.EXIT_DIFF_REFUSED and "h.example.test:8443/o/alpha" in err

    code, _, err = _report(capsys, "20260105T000000Z-14", "--diff", "20260103T000000Z-12")
    assert code == exits.EXIT_DIFF_REFUSED and "h.example.test/.../alpha" in err
    assert "0" * 64 not in err and digest not in err


def _schema3_lowercased(owner: str) -> dict:
    """A schema 3 nested-owner record: the digest of the lowercased owner, no exact marker."""
    digest = hashlib.sha256(owner.lower().encode()).hexdigest()
    return {"host": "h.example.test", "port": None, "owner": None, "owner_digest": digest, "name": "alpha"}


def _schema4(owner: str) -> dict | None:
    return remote_parts(f"https://h.example.test/{owner}/alpha.git")


@pytest.mark.parametrize(
    ("head", "base", "same"),
    [
        (_schema4("Group/Sub"), _schema3_lowercased("Group/Sub"), True),
        (_schema3_lowercased("Group/Sub"), _schema4("Group/Sub"), True),
        (_schema4("Group/Sub"), _schema3_lowercased("other/sub"), False),
        (_schema4("Org"), _schema4("Org"), True),
        (_schema4("Org"), _schema4("org"), False),
        (_schema4("Group/Sub"), _schema4("group/sub"), False),
    ],
    ids=["new-vs-legacy", "legacy-vs-new", "legacy-other-owner", "same-case", "case-distinct", "nested-case-distinct"],
)
def test_diff_matches_owners_across_schema_3_and_4_and_keeps_case_distinct_owners_apart(
    reports: Path, capsys: pytest.CaptureFixture[str], head: dict, base: dict, same: bool
) -> None:
    write_run(reports, "20260101T000000Z-10", failing=["t::a"], remote=base)
    write_run(reports, "20260102T000000Z-11", failing=["t::a"], remote=head)

    code, out, err = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")

    if same:
        assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "same"
    else:
        assert code == exits.EXIT_DIFF_REFUSED and "different repositories" in err


def test_diff_refuses_runs_from_different_repositories(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10", remote_url="https://h.example.test/o/alpha.git")
    write_run(reports, "20260102T000000Z-11", remote_url="https://h.example.test/o/beta.git")
    write_run(reports, "20260103T000000Z-12", repo_path="/repos/alpha")
    write_run(reports, "20260104T000000Z-13", repo_path="/repos/gamma")

    for head, base in [("20260102T000000Z-11", "20260101T000000Z-10"), ("20260104T000000Z-13", "20260103T000000Z-12")]:
        code, out, err = _report(capsys, head, "--diff", base)
        assert code == exits.EXIT_DIFF_REFUSED and out == ""
        assert "different repositories" in err


def test_diff_against_a_run_with_no_recorded_repo_is_marked_unverified(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", repo_path=None, failing=["t::a"])
    write_run(reports, "20260102T000000Z-11", failing=["t::a"])

    code, out, _ = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")

    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "unverified"


def test_diff_with_a_remote_on_only_one_run_compares_paths_and_never_refuses_a_clone(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = "https://h.example.test/o/alpha.git"
    write_run(reports, "20260101T000000Z-10", repo_path="/repos/alpha", remote_url=remote)
    write_run(reports, "20260102T000000Z-11", repo_path="/repos/alpha")
    write_run(reports, "20260103T000000Z-12", repo_path="/elsewhere/alpha")

    code, out, _ = _report(capsys, "20260102T000000Z-11", "--diff", "20260101T000000Z-10")
    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "same"

    code, out, _ = _report(capsys, "20260103T000000Z-12", "--diff", "20260101T000000Z-10")
    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "unverified"

    code, out, _ = _report(capsys, "20260101T000000Z-10", "--diff", "20260103T000000Z-12")
    assert code == exits.EXIT_OK and json.loads(out)["repo_check"] == "unverified"


def test_diff_base_must_be_an_explicit_existing_run_id(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10")

    assert _report(capsys, "--diff", "latest")[0] == exits.EXIT_USAGE
    code, _, err = _report(capsys, "--diff", "20260101T000000Z-77")
    assert code == exits.EXIT_BAD_RUN_ID and "20260101T000000Z-77" in err


# What the run records while queued for the host slot (the run ids queued ahead, None when
# it holds no place) and the position and text a reader sees.
_QUEUE_POSITION_ROWS = [
    pytest.param(["r1", "r2"], 3, "queue position 3, behind run r1, r2", id="two-ahead"),
    pytest.param([], 1, "queue position 1", id="first-in-line"),
    pytest.param(None, None, "waiting on a holder that is not recorded", id="no-place"),
]


@pytest.mark.parametrize("ahead,position,text", _QUEUE_POSITION_ROWS)
def test_a_run_queued_for_the_host_slot_reports_its_position_and_the_runs_ahead(
    reports: Path, capsys: pytest.CaptureFixture[str], ahead: list[str] | None, position: int | None, text: str
) -> None:
    write_unfinished_run(reports, RUNNING_ID, "/repos/alpha", alive=True)
    store.write_wait(reports / RUNNING_ID, store.PHASE_QUEUED, scope="host", queue_ahead=ahead)

    code, out, err = _report(capsys, RUNNING_ID, "--summary")

    waiting = json.loads(out)["waiting_on"]
    assert code == exits.EXIT_STILL_RUNNING or code == exits.EXIT_OK
    assert (waiting["position"], waiting["runs_ahead"]) == (position, ahead)
    assert text in err

    # Once the run takes the slot, the record no longer says it waits.
    store.write_wait(reports / RUNNING_ID, store.PHASE_STARTING)
    _, out, _ = _report(capsys, RUNNING_ID, "--summary")
    assert json.loads(out)["waiting_on"] is None


def test_report_changes_nothing_under_the_reports_root_or_beside_it(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A, failing=["t::a"])
    write_run(reports, "20260102T000000Z-11", head_sha=SHA_B)
    before = tree_snapshot(tmp_path)

    for argv in (
        [],
        ["latest", "--sha", SHA_A],
        ["--failing-ids"],
        ["20260102T000000Z-11", "--diff", "20260101T000000Z-10"],
        ["--sha", "c" * 40],
        ["../x"],
    ):
        _report(capsys, *argv)

    assert tree_snapshot(tmp_path) == before


@pytest.fixture
def removed_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()


def test_an_explicit_run_id_reports_from_a_removed_working_directory(
    reports: Path, removed_cwd: None, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", repo_path="/repos/alpha")
    write_run(reports, "20260102T000000Z-11", repo_path="/repos/beta")

    code, out, _ = _report(capsys, "20260101T000000Z-10")
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"

    code, out, _ = _report(capsys, "latest", "--repo", "beta")
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260102T000000Z-11"


def test_latest_from_a_removed_working_directory_follows_the_outside_git_rule(
    reports: Path, removed_cwd: None, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", repo_path="/repos/alpha")
    code, out, _ = _report(capsys)
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"

    write_run(reports, "20260102T000000Z-11", repo_path="/repos/beta")
    code, _, err = _report(capsys)
    assert code == exits.EXIT_REPO_MISMATCH
    assert "alpha" in err and "beta" in err


FUTURE_ID = "29990101T000000Z-3207341"


def test_latest_skips_a_future_dated_run_and_names_it(reports: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, FUTURE_ID, head_sha=SHA_B)
    write_run(reports, "20260102T000000Z-11", head_sha=SHA_A)
    before = tree_snapshot(reports)

    code, out, err = _report(capsys)

    assert code == exits.EXIT_OK
    assert json.loads(out)["run_id"] == "20260102T000000Z-11"
    assert err.count(f"skipped run {FUTURE_ID}: dated 2999-01-01T00:00:00+00:00, later than now") == 1
    assert tree_snapshot(reports) == before


def test_sha_skips_a_future_dated_match_and_picks_the_newest_present_one(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, FUTURE_ID, head_sha=SHA_A)

    code, out, err = _report(capsys, "latest", "--sha", SHA_A)

    assert code == exits.EXIT_OK
    assert json.loads(out)["run_id"] == "20260101T000000Z-10"
    assert f"skipped run {FUTURE_ID}" in err


def test_a_run_whose_recorded_start_is_in_the_future_is_skipped_too(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10")
    skewed = write_run(reports, "20260102T000000Z-11")
    result = json.loads((skewed / store.RESULT_FILE).read_text())
    result["started_at"] = "2999-01-01T00:00:00+00:00"
    (skewed / store.RESULT_FILE).write_text(json.dumps(result))

    code, out, err = _report(capsys)

    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"
    assert "skipped run 20260102T000000Z-11" in err


def test_only_future_dated_runs_refuse_latest_and_sha_and_name_them(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, FUTURE_ID, head_sha=SHA_A)

    code, out, err = _report(capsys)
    assert code == exits.EXIT_NO_RUNS and out == "" and FUTURE_ID in err

    code, out, err = _report(capsys, "latest", "--sha", SHA_A)
    assert code == exits.EXIT_SHA_NO_MATCH and out == ""
    assert f"skipped future-dated: {FUTURE_ID}" in err


def test_an_explicit_future_dated_run_id_opens_with_a_note(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, FUTURE_ID)
    write_run(reports, "20260101T000000Z-10")

    code, out, err = _report(capsys, FUTURE_ID)
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == FUTURE_ID
    assert f"opening run {FUTURE_ID}: dated" in err

    code, _, err = _report(capsys, "20260101T000000Z-10", "--diff", FUTURE_ID)
    assert code == exits.EXIT_OK and f"opening run {FUTURE_ID}" in err


def test_the_clock_is_a_seam_and_the_tolerance_absorbs_small_drift(reports: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from clagentic_loadout.repo_test import report_cmd

    write_run(reports, "20260101T001000Z-10")
    write_run(reports, "20260101T000000Z-9")
    just_before = datetime(2026, 1, 1, 0, 10, 0, tzinfo=timezone.utc) - store.FUTURE_TOLERANCE
    assert report_cmd.select_run(reports, "latest", repo=None, sha=None, now=just_before).run_id == (
        "20260101T001000Z-10"
    )
    earlier = just_before - timedelta(seconds=1)
    assert report_cmd.select_run(reports, "latest", repo=None, sha=None, now=earlier).run_id == (
        "20260101T000000Z-9"
    )


def test_latest_and_sha_skip_a_run_whose_id_is_not_a_real_date_and_name_it(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_id = "20261301T000000Z-5"
    write_run(reports, "20260101T000000Z-10", head_sha=SHA_A)
    write_run(reports, bad_id, head_sha=SHA_A)

    code, out, err = _report(capsys)
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"
    assert f"skipped run {bad_id}: its date cannot be read" in err

    code, out, err = _report(capsys, "latest", "--sha", SHA_A)
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"
    assert f"skipped run {bad_id}: its date cannot be read" in err

    code, out, err = _report(capsys, bad_id)
    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == bad_id
    assert f"opening run {bad_id}: its date cannot be read" in err


def test_latest_skips_a_run_whose_recorded_start_is_not_a_timestamp_and_names_it(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20260101T000000Z-10")
    broken = write_run(reports, "20260102T000000Z-11")
    result = json.loads((broken / store.RESULT_FILE).read_text())
    result["started_at"] = "not a timestamp"
    (broken / store.RESULT_FILE).write_text(json.dumps(result))

    code, out, err = _report(capsys)

    assert code == exits.EXIT_OK and json.loads(out)["run_id"] == "20260101T000000Z-10"
    assert "skipped run 20260102T000000Z-11: its date cannot be read" in err


def test_only_undatable_runs_refuse_latest_and_name_them(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(reports, "20261301T000000Z-5")

    code, out, err = _report(capsys)

    assert code == exits.EXIT_NO_RUNS and out == "" and "20261301T000000Z-5" in err


# One mixed store for the lookups that read many runs: `list`, `latest` and `--sha`.
SHA_C, SHA_NONE = "c" * 40, "d" * 40
OLD_ONLY = "20250101T000000Z-1"
UNDATABLE_OLD = "20251301T000000Z-21"
A1, BETA = "20260101T000000Z-10", "20260102T000000Z-10"
# Two runs of one second with process numbers of different length.
A2, A3 = "20260103T000000Z-900", "20260103T000000Z-1000"
TIMED_OUT, STOPPED, NOT_STARTED = "20260104T000000Z-11", "20260105T000000Z-12", "20260106T000000Z-13"
INTERRUPTED, DIRTY, RUNNING = "20260107T000000Z-14", "20260108T000000Z-19", "20260109T000000Z-22"
NO_RECORD, BAD_RESULT = "20260110T000000Z-15", "20260111T000000Z-16"
BAD_PROVENANCE, NO_PROVENANCE = "20260112T000000Z-17", "20260113T000000Z-18"
HALTED, BUSY = "20260114T000000Z-30", "20260115T000000Z-31"
UNDATABLE, FUTURE = "20261301T000000Z-20", "29990101T000000Z-23"


def _mixed_store(tmp_path: Path, reports: Path) -> dict[str, str]:
    """The store, and the git work trees its runs name: alpha (many runs), delta (only
    the oldest run of the store), empty (none), halted (one stopped), busy (one running)."""
    trees = {
        name: str(make_repo(tmp_path / name).resolve())
        for name in ("alpha", "delta", "empty", "halted", "busy")
    }
    alpha = trees["alpha"]

    def run(run_id: str, repo: str = alpha, **keys: object) -> Path:
        return write_run(reports, run_id, repo_path=repo, **keys)

    run(OLD_ONLY, trees["delta"], head_sha=SHA_C)
    run(UNDATABLE_OLD)
    run(A1, head_sha=SHA_A)
    run(BETA, "/repos/beta", head_sha=SHA_A)
    run(A2, head_sha=SHA_B, state=store.STATE_UNRUNNABLE)
    # Made before the answer and started after it, as a run that waited in the queue does.
    queued = run(A3, head_sha=SHA_B) / store.RESULT_FILE
    queued.write_text(json.dumps({**json.loads(queued.read_text()), "started_at": "2026-06-01T00:00:00+00:00"}))
    run(TIMED_OUT, head_sha=SHA_B, state=store.STATE_TIMED_OUT)
    run(STOPPED, head_sha=SHA_B, state=store.STATE_STOPPED)
    run(NOT_STARTED, head_sha=SHA_B, state=store.STATE_NOT_STARTED)
    write_unfinished_run(reports, INTERRUPTED, alpha, alive=False)
    run(DIRTY, head_sha=SHA_B, dirty=True)
    write_unfinished_run(reports, RUNNING, alpha, alive=True)
    run(NO_RECORD, head_sha=SHA_A, finished=False)
    (run(BAD_RESULT, head_sha=SHA_A) / store.RESULT_FILE).write_text("{")
    (run(BAD_PROVENANCE, head_sha=SHA_A) / store.PROVENANCE_FILE).write_text("{")
    (run(NO_PROVENANCE, head_sha=SHA_A) / store.PROVENANCE_FILE).unlink()
    run(HALTED, trees["halted"], state=store.STATE_STOPPED)
    write_unfinished_run(reports, BUSY, trees["busy"], alive=True)
    run(UNDATABLE)
    run(FUTURE, head_sha=SHA_A)
    return trees


def _scoped_to(tree: str, subject: str = "`latest`") -> str:
    return f"{subject} is scoped to the repository at '{{{tree}}}'; pass --repo to name another"


def _none_for_tree(tree: str) -> str:
    return (
        f"no finished test run for the repository at '{{{tree}}}' under the reports root; "
        "pass --repo to name another repository"
    )


_SKIPPED = [
    f"skipped run {UNDATABLE_OLD}: its date cannot be read",
    f"skipped run {UNDATABLE}: its date cannot be read",
    f"skipped run {FUTURE}: dated 2999-01-01T00:00:00+00:00, later than now",
]
_IN_ALPHA = [_scoped_to("alpha"), *_SKIPPED]
_LISTED = _scoped_to("alpha", "the run list")
_ALPHA_ROWS = [
    (FUTURE, "complete", "future-dated"),
    (UNDATABLE, "complete", "undatable"),
    (RUNNING, "running", None),
    (DIRTY, "complete", None),
    (INTERRUPTED, "interrupted", None),
    (NOT_STARTED, "not_started", None),
    (STOPPED, "stopped", None),
    (TIMED_OUT, "timed_out", None),
    (A3, "complete", None),
    (A2, "unrunnable", None),
    (A1, "complete", None),
    (UNDATABLE_OLD, "complete", "undatable"),
]
_NOT_IN_GIT = "the current directory is not in a git work tree and runs are recorded for {n} repositories"

# (tree to run in or None for outside git, argv, exit code, the run or rows answered, the stderr lines)
_LOOKUPS = {
    "latest in the tree": ("alpha", ["report"], exits.EXIT_OK, DIRTY, _IN_ALPHA),
    "latest by name": (None, ["report", "latest", "--repo", "alpha"], exits.EXIT_OK, DIRTY, _SKIPPED),
    "latest by name from another tree": ("empty", ["report", "--repo", "alpha"], exits.EXIT_OK, DIRTY, _SKIPPED),
    "latest of the other repository": ("alpha", ["report", "--repo", "beta"], exits.EXIT_OK, BETA, []),
    "latest of a repository whose run is the oldest": (
        "delta", ["report"], exits.EXIT_OK, OLD_ONLY, [_scoped_to("delta")],
    ),
    "latest by name of the oldest": (None, ["report", "--repo", "delta"], exits.EXIT_OK, OLD_ONLY, []),
    "latest in a tree with no run": (
        "empty", ["report"], exits.EXIT_NO_RUNS, None, [_scoped_to("empty"), _none_for_tree("empty")],
    ),
    "latest in a tree with only a stopped run": (
        "halted", ["report"], exits.EXIT_NO_RUNS, None, [_scoped_to("halted"), _none_for_tree("halted")],
    ),
    "latest in a tree with only a running run": (
        "busy", ["report"], exits.EXIT_STILL_RUNNING, None,
        [_scoped_to("busy"),
         f"no finished test run yet: run {BUSY} is still running (started 2026-01-01T00:00:00+00:00); "
         "read it again when it ends, or pass --wait"],
    ),
    "latest of no such name": (
        None, ["report", "--repo", "gamma"], exits.EXIT_NO_RUNS, None,
        ["no finished test run for repository 'gamma' under reports root '{reports}'"],
    ),
    "latest outside git": (None, ["report"], exits.EXIT_REPO_MISMATCH, None, [_NOT_IN_GIT.format(n=4)]),
    "sha in the tree": ("alpha", ["report", "--sha", SHA_B], exits.EXIT_OK, A3, _IN_ALPHA),
    "sha by name": (None, ["report", "--repo", "alpha", "--sha", SHA_A], exits.EXIT_OK, A1, _SKIPPED),
    "sha prefix": ("alpha", ["report", "--sha", SHA_A[:7]], exits.EXIT_OK, A1, _IN_ALPHA),
    "sha with no run": (
        "alpha", ["report", "--sha", SHA_NONE], exits.EXIT_SHA_NO_MATCH, None,
        [*_IN_ALPHA,
         f"no clean test run recorded for commit '{SHA_NONE}'; runs on record: {A1} (aaaaaaaaaaaa), "
         f"{A2} (bbbbbbbbbbbb), {A3} (bbbbbbbbbbbb), {DIRTY} (bbbbbbbbbbbb, dirty); "
         f"skipped future-dated: {FUTURE}; skipped undatable: {UNDATABLE_OLD}, {UNDATABLE}"],
    ),
    "sha in a tree with no run": (
        "empty", ["report", "--sha", SHA_A], exits.EXIT_NO_RUNS, None,
        [_scoped_to("empty"), _none_for_tree("empty")],
    ),
    "sha outside git": (None, ["report", "--sha", SHA_A], exits.EXIT_REPO_MISMATCH, None, [_NOT_IN_GIT.format(n=4)]),
    "list in the tree": ("alpha", ["list"], exits.EXIT_OK, _ALPHA_ROWS, [_LISTED]),
    "list with a limit": ("alpha", ["list", "--limit", "4"], exits.EXIT_OK, _ALPHA_ROWS[:4], [_LISTED]),
    "list by name with a limit": (None, ["list", "--repo", "alpha", "--limit", "4"], exits.EXIT_OK, _ALPHA_ROWS[:4], []),
    "list of the oldest": ("delta", ["list"], exits.EXIT_OK, [(OLD_ONLY, "complete", None)],
                           [_scoped_to("delta", "the run list")]),
    "list in a tree with no run": (
        "empty", ["list"], exits.EXIT_NO_RUNS, [],
        [_scoped_to("empty", "the run list"), _none_for_tree("empty")],
    ),
    "list in a tree with only a stopped run": (
        "halted", ["list"], exits.EXIT_OK, [(HALTED, "stopped", None)], [_scoped_to("halted", "the run list")],
    ),
    "list of no such name": (
        None, ["list", "--repo", "gamma"], exits.EXIT_NO_RUNS, [],
        ["no test run for repository 'gamma' under reports root '{reports}'"],
    ),
    "list outside git": (None, ["list"], exits.EXIT_REPO_MISMATCH, [], [_NOT_IN_GIT.format(n=6)]),
}


@pytest.mark.parametrize("name", list(_LOOKUPS))
def test_lookups_over_a_mixed_store(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    tree, argv, code, answer, lines = _LOOKUPS[name]
    trees = _mixed_store(tmp_path, reports)
    if tree is not None:
        monkeypatch.chdir(trees[tree])

    got = main(argv)
    out, err = capsys.readouterr()

    assert got == code, err
    if argv[0] == "list":
        rows = [json.loads(line) for line in out.splitlines()]
        assert [(row["run_id"], row["state"], row["date_mark"]) for row in rows] == answer
    else:
        assert (json.loads(out)["run_id"] if out else None) == answer
    expected = [f"clagentic-loadout test: {line.format(reports=reports, **trees)}" for line in lines]
    got_lines = err.splitlines()
    if lines and lines[-1].startswith("the current directory"):
        # The refusal goes on to name each repository; their paths are the test's own.
        got_lines = [line.partition(" (")[0] for line in got_lines]
    assert got_lines == expected


# Twenty runs of another repository that are older than this one's, and two newer.
_OLDER_OTHERS = [f"20250101T0000{n:02d}Z-1" for n in range(20)]
_MINE = ["20260101T000000Z-1", "20260102T000000Z-1", "20260103T000000Z-1"]
_NEWER_OTHERS = ["20260104T000000Z-1", "20260105T000000Z-1"]
_SHAS = dict(zip(_MINE, [SHA_C, SHA_B, SHA_A]))


def _count_opened(monkeypatch: pytest.MonkeyPatch, before=lambda: None) -> dict[str, set[str]]:
    """The run ids whose records the call reads, by file name. *before* runs once, at
    the first read: something else happening to the store meanwhile."""
    opened: dict[str, set[str]] = {store.PROVENANCE_FILE: set(), store.RESULT_FILE: set()}
    read, pending = store._read_json_object, [before]

    def counting(path: Path, run_id: str) -> dict:
        while pending:
            pending.pop()()
        opened[path.name].add(run_id)
        return read(path, run_id)

    monkeypatch.setattr(store, "_read_json_object", counting)
    return opened


# (argv, run ids answered, run ids whose provenance is read, run ids whose result is read)
@pytest.mark.parametrize(
    ("argv", "answer", "provenance", "results"),
    [
        (["list", "--limit", "2"], _MINE[:0:-1], [*_NEWER_OTHERS, *_MINE[1:]], _MINE[1:]),
        (["report"], _MINE[2:], [*_NEWER_OTHERS, _MINE[2]], _MINE[2:]),
        (["report", "--sha", SHA_B], _MINE[1:2], [*_NEWER_OTHERS, *_MINE[1:]], _MINE[1:]),
    ],
    ids=["list-with-a-limit", "latest", "sha-40"],
)
def test_a_scoped_lookup_reads_no_further_than_its_answer(
    reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    argv: list[str], answer: list[str], provenance: list[str], results: list[str],
) -> None:
    for run_id in [*_OLDER_OTHERS, *_NEWER_OTHERS]:
        write_run(reports, run_id, repo_path="/repos/beta")
    for run_id in _MINE:
        write_run(reports, run_id, head_sha=_SHAS[run_id])
    opened = _count_opened(monkeypatch)

    assert main([*argv, "--repo", "alpha"]) == exits.EXIT_OK

    out = capsys.readouterr().out
    rows = [json.loads(line) for line in out.splitlines()] if argv[0] == "list" else [json.loads(out)]
    assert [row["run_id"] for row in rows] == answer
    assert opened == {store.PROVENANCE_FILE: set(provenance), store.RESULT_FILE: set(results)}


@pytest.mark.parametrize("argv", [["list"], ["report"]], ids=["list", "latest"])
def test_a_run_that_vanishes_or_ends_between_the_names_and_its_turn_is_no_error(
    reports: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    oldest, ending, vanishing, newest = (f"2026010{day}T000000Z-1" for day in range(1, 5))
    write_run(reports, oldest)
    write_unfinished_run(reports, ending, "/repos/alpha", alive=True)
    write_run(reports, vanishing)
    # Unfit as an answer, so the search goes past it to the two below.
    write_run(reports, newest, state=store.STATE_STOPPED)

    def meanwhile() -> None:
        shutil.rmtree(reports / vanishing)
        (reports / ending / store.RESULT_FILE).write_text(
            json.dumps({"schema": 1, "run_id": ending, "state": store.STATE_COMPLETE})
        )

    _count_opened(monkeypatch, meanwhile)

    assert main([*argv, "--repo", "alpha"]) == exits.EXIT_OK

    out = capsys.readouterr().out
    if argv == ["list"]:
        rows = [json.loads(line) for line in out.splitlines()]
        assert [(row["run_id"], row["state"]) for row in rows] == [
            (newest, "stopped"), (ending, "complete"), (oldest, "complete"),
        ]
    else:
        assert json.loads(out)["run_id"] == ending


# Where the run with the unfit start lies: further back than the answer, or newer than it.
@pytest.mark.parametrize(
    ("skewed_id", "why"),
    [("20260101T000000Z-10", None), ("20260103T000000Z-12", "newer")],
    ids=["older-than-the-answer", "newer-than-the-answer"],
)
@pytest.mark.parametrize(
    ("started", "told"),
    [
        ("2999-01-01T00:00:00+00:00", "dated 2999-01-01T00:00:00+00:00, later than now"),
        ("not a timestamp", "its date cannot be read"),
    ],
    ids=["future", "unreadable"],
)
def test_latest_names_an_unfit_start_only_on_the_way_to_its_answer(
    reports: Path, capsys: pytest.CaptureFixture[str], started: str, told: str, skewed_id: str, why: str | None
) -> None:
    skewed = write_run(reports, skewed_id) / store.RESULT_FILE
    skewed.write_text(json.dumps({**json.loads(skewed.read_text()), "started_at": started}))
    write_run(reports, "20260102T000000Z-11")

    code, out, err = _report(capsys, "latest", "--repo", "alpha")

    assert (code, json.loads(out)["run_id"]) == (exits.EXIT_OK, "20260102T000000Z-11")
    assert err == ("" if why is None else f"clagentic-loadout test: skipped run {skewed_id}: {told}\n")
