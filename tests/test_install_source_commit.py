"""The installed release records the source commit it was built from.

Runs the real installer (venv tier) against temp data dirs and reads the result
back through `clagentic-loadout --source-commit`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from test_install_atomic_venv import _Layout
from test_install_script import INSTALL_SH

from _install_support import git_source, source_copy
from clagentic_loadout._source_commit import (
    RECORD_FILENAME,
    SourceCommit,
    get_source_commit,
    parse_record,
)
from clagentic_loadout.cli import main as umbrella_main

SHA = "0123456789abcdef0123456789abcdef01234567"


def _head(src: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=src, check=True, capture_output=True, text=True
    ).stdout.strip()


def _porcelain(src: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=src, check=True, capture_output=True, text=True,
    ).stdout


def _live_record(layout: _Layout) -> SourceCommit:
    """The live release's record through the product's reader: a stand-in release
    has no installed command to ask."""
    return get_source_commit(layout.live)


def _read_installed(layout: _Layout) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(layout.live / "bin" / "clagentic-loadout"), "--source-commit"],
        capture_output=True, text=True,
    )


@pytest.mark.usefixtures("stand_in_install")
def test_clean_checkout_records_full_sha_and_clean(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = git_source(tmp_path, "src")
    result = layout.install(src)
    assert result.returncode == 0, result.stderr

    assert _live_record(layout) == SourceCommit(_head(src), "false")
    assert len(_head(src)) == 40


@pytest.mark.usefixtures("offline_packages")
def test_dirty_checkout_release_is_head_only_and_records_clean(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = git_source(tmp_path, "src")
    (src / "scratch-untracked.txt").write_text("x\n")
    tracked = src / "src" / "clagentic_loadout" / "_source_commit.py"
    committed = tracked.read_text()
    tracked.write_text(committed + "\nEDITED_AFTER_COMMIT = True\n")
    result = layout.install(src)
    assert result.returncode == 0, result.stderr

    read = _read_installed(layout)

    assert read.returncode == 0, read.stderr
    assert read.stdout == f"commit={_head(src)}\ndirty=false\n"
    assert layout.live_release() == _head(src)[:12]
    assert "uncommitted changes" in result.stderr and "not in this release" in result.stderr
    installed = layout.live / "lib"
    assert not list(installed.glob("python*/site-packages/scratch-untracked.txt"))
    edited = list(installed.glob("python*/site-packages/clagentic_loadout/_source_commit.py"))
    assert edited and all("EDITED_AFTER_COMMIT" not in p.read_text() for p in edited)


@pytest.mark.usefixtures("stand_in_install")
def test_non_git_source_reports_unknown_and_exits_zero(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    result = layout.install(source_copy(tmp_path, "plain"))
    assert result.returncode == 0, result.stderr
    assert "not from a commit export" in result.stderr

    assert _live_record(layout) == SourceCommit("unknown", "unknown")


@pytest.mark.usefixtures("offline_packages")
def test_editable_install_records_nothing_and_reports_unknown(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = git_source(tmp_path, "src")
    result = subprocess.run(
        [
            "/bin/sh", str(INSTALL_SH), "--installer", "venv", "--editable",
            "--source", str(src), "--data-dir", str(layout.data),
            "--bin-dir", str(layout.bin), "--skills-dir", str(layout.skills),
            "--no-seed-config",
        ],
        capture_output=True, text=True, env=layout.env,
    )
    assert result.returncode == 0, result.stderr

    read = _read_installed(layout)

    assert read.returncode == 0, read.stderr
    assert read.stdout == "commit=unknown\ndirty=unknown\n"
    assert not (layout.live / RECORD_FILENAME).exists()
    assert layout.live_release() == f"{_head(src)[:12]}-e"


def test_dry_run_exports_nothing_even_with_an_unwritable_tmpdir(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = git_source(tmp_path, "src")
    # A missing directory is unwritable for root too, unlike a chmod-ed one.
    missing_tmp = tmp_path / "no-such-tmp"
    layout.env["TMPDIR"] = str(missing_tmp)

    result = subprocess.run(
        [
            "/bin/sh", str(INSTALL_SH), "--installer", "venv", "--dry-run",
            "--source", str(src), "--data-dir", str(layout.data),
            "--bin-dir", str(layout.bin), "--skills-dir", str(layout.skills),
            "--no-seed-config",
        ],
        capture_output=True, text=True, env=layout.env,
    )

    assert result.returncode == 0, result.stderr
    assert not missing_tmp.exists()
    assert not layout.data.exists()


@pytest.mark.usefixtures("offline_packages")
def test_install_leaves_source_checkout_status_unchanged(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = git_source(tmp_path, "src")
    before = _porcelain(src)

    result = layout.install(src)

    assert result.returncode == 0, result.stderr
    assert _porcelain(src) == before == ""


@pytest.mark.usefixtures("stand_in_install")
def test_reinstall_of_clean_sha_keeps_the_record(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = git_source(tmp_path, "src")
    assert layout.install(src).returncode == 0
    assert layout.install(src).returncode == 0

    assert _live_record(layout) == SourceCommit(_head(src), "false")


def test_reader_without_record_is_unknown_and_does_not_raise(tmp_path: Path) -> None:
    assert get_source_commit(tmp_path) == SourceCommit("unknown", "unknown")


def test_reader_rejects_malformed_records(tmp_path: Path) -> None:
    unknown = SourceCommit("unknown", "unknown")
    assert parse_record("") == unknown
    assert parse_record("commit=abc123\ndirty=false\n") == unknown
    assert parse_record(f"commit={SHA.upper()}\ndirty=false\n") == unknown
    assert parse_record(f"commit={SHA}\ndirty=maybe\n") == SourceCommit(SHA, "unknown")
    assert parse_record(f"commit={SHA}\ndirty=true\n") == SourceCommit(SHA, "true")


def test_invalid_utf8_record_reads_as_unknown_and_exits_zero(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / RECORD_FILENAME).write_bytes(b"commit=\xff\xfe\ndirty=false\n")

    assert get_source_commit(tmp_path) == SourceCommit("unknown", "unknown")

    monkeypatch.setattr("sys.prefix", str(tmp_path))
    assert umbrella_main(["--source-commit"]) == 0
    assert capsys.readouterr().out == "commit=unknown\ndirty=unknown\n"


@pytest.mark.usefixtures("stand_in_install")
def test_exported_release_id_and_record_do_not_depend_on_checkout_dirt(tmp_path: Path) -> None:
    for dirty in (False, True):
        root = tmp_path / f"d{int(dirty)}"
        root.mkdir()
        layout = _Layout(root)
        src = git_source(root, "src")
        if dirty:
            (src / "scratch-untracked.txt").write_text("x\n")
        assert layout.install(src).returncode == 0

        assert layout.live_release() == _head(src)[:12]
        assert _live_record(layout) == SourceCommit(_head(src), "false")


def test_umbrella_flag_prints_record_and_exits_zero(capsys) -> None:
    assert umbrella_main(["--source-commit"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("commit=") and "\ndirty=" in out
