"""`clagentic-loadout update`: table-driven coverage over synthetic source
checkouts and temp data/bin/home dirs. Nothing here touches a real data dir,
bin dir, HOME or network-hosted source."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from _install_support import git_source
from clagentic_loadout.update import verb as update_verb
from clagentic_loadout.update.verb import (
    EXIT_INSTALL_FAILED,
    EXIT_INSTALLER_ERROR,
    EXIT_NO_PREVIOUS,
    EXIT_NO_SOURCE,
    EXIT_NOT_LIVE,
    EXIT_OK,
    EXIT_USAGE,
)


class _Host:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.data = tmp_path / "data"
        self.bin = tmp_path / "bin"
        self.home = tmp_path / "home"
        self.config = tmp_path / "config"
        self.home.mkdir()
        self.config.mkdir()
        for var in ("PIP_CACHE_DIR", "CLAGENTIC_LOADOUT_HOME", "CLAGENTIC_LOADOUT_BIN_DIR",
                    "CLAGENTIC_LOADOUT_SOURCE", "CLAGENTIC_LOADOUT_SKILLS_DIR",
                    "CLAGENTIC_LOADOUT_INSTALL_CHANNEL"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("CLAGENTIC_LOADOUT_SKILLS_DIR", str(tmp_path / "skills"))

    def run(self, capsys, *extra: str, source: Path | None = None):
        argv = ["--data-dir", str(self.data), "--bin-dir", str(self.bin),
                "--config-root", str(self.config), *extra]
        if source is not None:
            argv += ["--source", str(source)]
        rc = update_verb.main(argv)
        cap = capsys.readouterr()
        try:
            result = json.loads(cap.out) if cap.out.strip() else None
        except json.JSONDecodeError:
            result = None
        return rc, result, cap.err

    def live(self) -> str | None:
        link = self.data / "venv"
        return os.readlink(link).removeprefix("venvs/") if link.is_symlink() else None

    def releases(self) -> list[str]:
        venvs = self.data / "venvs"
        return sorted(p.name for p in venvs.iterdir()) if venvs.is_dir() else []

    def snapshot(self) -> list[str]:
        return sorted(
            str(p.relative_to(self.tmp))
            for root in (self.data, self.bin)
            if root.exists()
            for p in root.rglob("*")
        )


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    return _Host(tmp_path, monkeypatch)


def _commit_marker(src: Path, text: str) -> None:
    (src / "release-marker.txt").write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "add", "release-marker.txt"], cwd=src, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "marker"], cwd=src, check=True)


def _head(src: Path) -> str:
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()[:12]


@pytest.mark.usefixtures("stand_in_install")
def test_ac1_switch_keeps_previous_release(host: _Host, tmp_path: Path, capsys) -> None:
    src_a = git_source(tmp_path, "src-a")
    rc, first, err = host.run(capsys, source=src_a)
    assert rc == EXIT_OK, err
    assert host.live() == _head(src_a)
    assert first["switched"] is True and first["verified"] is True

    src_b = git_source(tmp_path, "src-b")
    _commit_marker(src_b, "b")
    rc, result, err = host.run(capsys, source=src_b)

    assert rc == EXIT_OK, err
    assert host.live() == _head(src_b)
    assert result["live_release"] == _head(src_b)
    assert result["previous_release"] == _head(src_a)
    assert result["switched"] is True and result["verified"] is True
    assert host.releases() == sorted([_head(src_a), _head(src_b)])
    done = subprocess.run([str(host.bin / "clagentic-loadout"), "--help"], capture_output=True)
    assert done.returncode == 0


@pytest.mark.usefixtures("offline_packages")
def test_ac2_failed_verification_leaves_live_release(
    host: _Host, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    real_path = os.environ["PATH"]
    request.getfixturevalue("stand_in_install")
    src_a = git_source(tmp_path, "src-a")
    assert host.run(capsys, source=src_a)[0] == EXIT_OK
    monkeypatch.setenv("PATH", real_path)  # the failing install is a real one
    releases_before = host.releases()

    broken = git_source(tmp_path, "src-broken")
    init = broken / "src" / "clagentic_loadout" / "__init__.py"
    init.write_text(init.read_text() + "\nraise RuntimeError('broken release')\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "add", str(init)], cwd=broken, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "break"], cwd=broken, check=True)

    rc, result, err = host.run(capsys, source=broken)

    assert rc == EXIT_INSTALL_FAILED
    assert result is None
    assert "failed" in err and _head(src_a) in err
    assert host.live() == _head(src_a)
    assert host.releases() == releases_before


def test_ac3_no_source_refuses_before_any_write(host: _Host, capsys) -> None:
    rc, result, err = host.run(capsys)

    assert rc == EXIT_NO_SOURCE
    assert "--source" in err and "update.source" in err
    assert str(host.config / "config.yaml") in err
    assert host.snapshot() == []


@pytest.mark.usefixtures("stand_in_install")
def test_configured_source_is_used(host: _Host, tmp_path: Path, capsys) -> None:
    src = git_source(tmp_path, "src-cfg")
    (host.config / "config.yaml").write_text(f"update:\n  source: '{src}'\n")

    rc, result, err = host.run(capsys)

    assert rc == EXIT_OK, err
    assert result["source"] == str(src.resolve())
    assert host.live() == _head(src)


@pytest.mark.usefixtures("stand_in_install")
def test_ac4_dry_run_changes_nothing(host: _Host, tmp_path: Path, capsys) -> None:
    src_a = git_source(tmp_path, "src-a")
    assert host.run(capsys, source=src_a)[0] == EXIT_OK
    before = host.snapshot()
    src_b = git_source(tmp_path, "src-b")
    _commit_marker(src_b, "b")

    rc, result, err = host.run(capsys, "--dry-run", source=src_b)

    assert rc == EXIT_OK, err
    assert result["dry_run"] is True and result["switched"] is False
    assert result["previous_release"] == _head(src_a)
    assert result["target_release"] == _head(src_b)
    assert result["data_dir"] == str(host.data) and result["bin_dir"] == str(host.bin)
    assert host.snapshot() == before
    assert host.live() == _head(src_a)


@pytest.mark.usefixtures("stand_in_install")
def test_ac5_same_release_is_nothing_to_switch(host: _Host, tmp_path: Path, capsys) -> None:
    src = git_source(tmp_path, "src-a")
    assert host.run(capsys, source=src)[0] == EXIT_OK
    before = host.snapshot()

    rc, result, err = host.run(capsys, source=src)

    assert rc == EXIT_OK, err
    assert result["switched"] is False
    assert "nothing to switch" in err
    assert "creating venv" not in err and "already built" not in err
    assert host.snapshot() == before


def test_source_without_installer_is_refused(host: _Host, tmp_path: Path, capsys) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()

    rc, _result, err = host.run(capsys, source=bare)

    assert rc == EXIT_NO_SOURCE
    assert str(bare) in err
    assert host.snapshot() == []


def test_missing_source_path_reports_resolved_value(host: _Host, tmp_path: Path, capsys) -> None:
    missing = tmp_path / "nope"

    rc, _result, err = host.run(capsys, source=missing)

    assert rc == EXIT_NO_SOURCE
    assert str(missing) in err


def _link(path: Path) -> str | None:
    return os.readlink(path) if path.is_symlink() else None


@pytest.mark.usefixtures("copied_releases")
def test_channel_install_then_promotion(host: _Host, tmp_path: Path, capsys) -> None:
    src = git_source(tmp_path, "src-chan")
    rc, first, err = host.run(capsys, source=src)
    assert rc == EXIT_OK, err
    assert first["channel"] == "live" and first["channel_source"] == "default"
    live_a = _head(src)
    live_bin = _link(host.bin / "clagentic-loadout")
    skill = tmp_path / "skills" / "loadout-init"
    assert skill.is_dir()
    shutil.rmtree(skill)

    _commit_marker(src, "b")
    cand = _head(src)
    rc, result, err = host.run(capsys, "--channel", "candidate", source=src)

    assert rc == EXIT_OK, err
    # Lanes read the skills dir whatever channel they follow, so only a release
    # going live may rewrite it.
    assert not skill.exists()
    assert (result["channel"], result["channel_release"]) == ("candidate", cand)
    assert result["live_release"] == live_a and result["switched"] is False
    assert _link(host.data / "venv-candidate") == f"venvs/{cand}"
    assert _link(host.data / "venv") == f"venvs/{live_a}"
    assert _link(host.bin / "clagentic-loadout") == live_bin
    chan_link = host.data / "channels" / "candidate" / "bin" / "clagentic-loadout"
    assert _link(chan_link) == str(host.data / "venv-candidate" / "bin" / "clagentic-loadout")
    assert host.releases() == sorted([live_a, cand])

    rc, promoted, err = host.run(capsys, "--promote", "candidate", "--build", "smoke 1", source=src)

    assert rc == EXIT_OK, err
    assert host.live() == cand
    assert promoted["previous_release"] == live_a and promoted["switched"] is True
    assert promoted["build"] == "smoke 1"
    assert len(promoted["promoted_commit"]) == 40 and len(promoted["replaced_live_commit"]) == 40
    assert promoted["promoted_commit_older_than_live"] is False
    # Skills copy from the source checkout, which need not match the promoted
    # release, so a promotion leaves them to a live install.
    assert not skill.exists()
    assert host.releases() == sorted([live_a, cand])
    assert "creating venv" not in err
    assert f"--replacing {cand}" in promoted["restore_command"]


@pytest.mark.usefixtures("stand_in_install")
def test_channel_install_over_a_real_directory_fails_and_leaves_it(
    host: _Host, tmp_path: Path, capsys
) -> None:
    src = git_source(tmp_path, "src-realdir")
    occupied = host.data / "venv-foo"
    occupied.mkdir(parents=True)
    (occupied / "keep.txt").write_text("mine")

    rc, result, err = host.run(capsys, "--channel", "foo", source=src)

    assert rc == EXIT_INSTALL_FAILED and result is None
    assert str(occupied) in err
    assert (occupied / "keep.txt").read_text() == "mine"
    assert host.live() is None and host.releases() == []


@pytest.mark.usefixtures("stand_in_install")
def test_promoting_an_older_commit_switches_and_says_so(host: _Host, tmp_path: Path, capsys) -> None:
    src = git_source(tmp_path, "src-old")
    older = _head(src)
    assert host.run(capsys, "--channel", "candidate", source=src)[0] == EXIT_OK
    _commit_marker(src, "newer")
    assert host.run(capsys, source=src)[0] == EXIT_OK
    newer = _head(src)

    rc, result, err = host.run(capsys, "--promote", "candidate", "--build", "b", source=src)

    assert rc == EXIT_OK, err
    assert host.live() == older and result["previous_release"] == newer
    assert result["promoted_commit_older_than_live"] is True
    assert "older than the live commit" in err


@pytest.mark.parametrize("flag", ["--channel", "--promote"])
def test_blank_channel_flag_is_a_usage_error(host: _Host, tmp_path: Path, capsys, flag: str) -> None:
    src = git_source(tmp_path, "src-blank")

    rc, result, err = host.run(capsys, flag, " ", source=src)

    assert rc == update_verb.EXIT_USAGE and result is None
    assert flag in err and "empty" in err
    assert host.snapshot() == []


@pytest.mark.usefixtures("stand_in_install")
def test_promotion_proceeds_and_says_order_unknown_when_git_cannot_run(
    host: _Host, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = git_source(tmp_path, "src-nogit")
    assert host.run(capsys, "--channel", "candidate", source=src)[0] == EXIT_OK
    _commit_marker(src, "newer")
    assert host.run(capsys, source=src)[0] == EXIT_OK
    real_run = update_verb._run

    def run_without_git(argv):
        if argv[0] == "git":
            raise FileNotFoundError("git")
        return real_run(argv)

    monkeypatch.setattr(update_verb, "_run", run_without_git)

    rc, result, err = host.run(capsys, "--promote", "candidate", "--build", "b", source=src)

    assert rc == EXIT_OK, err
    assert result["switched"] is True
    assert result["promoted_commit_older_than_live"] is None
    assert result["commit_order"] == "unknown"


@pytest.mark.usefixtures("stand_in_install")
def test_configured_channel_and_force_flag(host: _Host, tmp_path: Path, capsys) -> None:
    src = git_source(tmp_path, "src-cfg-chan")
    (host.config / "config.yaml").write_text("update:\n  channel: candidate\n")

    rc, result, err = host.run(capsys, source=src)
    assert rc == EXIT_OK, err
    assert (result["channel"], result["channel_source"]) == ("candidate", "config")
    assert host.live() is None

    rc, forced, err = host.run(capsys, "--channel", "live", source=src)
    assert rc == EXIT_OK, err
    assert (forced["channel"], forced["channel_source"]) == ("live", "flag")
    assert host.live() == _head(src)


@pytest.mark.usefixtures("stand_in_install")
def test_prune_keeps_live_previous_live_and_channel_releases(
    host: _Host, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_a = git_source(tmp_path, "src-a")
    assert host.run(capsys, source=src_a)[0] == EXIT_OK
    venvs = host.data / "venvs"
    note = "clagentic-loadout-unused-since"
    for name in ("prev-live", "cand-rel", "old-1", "old-2"):
        (venvs / name).mkdir()
    (host.data / "previous-live").write_text("prev-live\n")
    os.symlink("venvs/cand-rel", host.data / "venv-candidate")
    src_b = git_source(tmp_path, "src-b")
    _commit_marker(src_b, "b")

    rc, _result, err = host.run(capsys, "--channel", "other", source=src_b)

    assert rc == EXIT_OK, err
    everything = [_head(src_a), "prev-live", "cand-rel", "old-1", "old-2", _head(src_b)]
    assert host.releases() == sorted(everything)
    assert [n for n in everything if (venvs / n / note).exists()] == ["old-1", "old-2"]

    # old-1 was noted a day ago; old-2's note is ahead of the clock; the kept
    # release carries an old note from a time it was unused; old-3 cannot be noted.
    now = time.time()
    for name, age in (("old-1", 25), ("old-2", -25), ("cand-rel", 25)):
        (venvs / name / note).touch()
        os.utime(venvs / name / note, (now - age * 3600, now - age * 3600))
    (venvs / "old-3").mkdir()
    no_touch = tmp_path / "no-touch"
    no_touch.mkdir()
    (no_touch / "touch").write_text("#!/bin/sh\nexit 1\n")
    (no_touch / "touch").chmod(0o755)
    monkeypatch.setenv("PATH", f"{no_touch}{os.pathsep}{os.environ['PATH']}")
    _commit_marker(src_b, "c")

    rc, _result, err = host.run(capsys, "--channel", "other", source=src_b)

    assert rc == EXIT_OK, err
    left = host.releases()
    assert "old-1" not in left and {"old-2", "old-3", "cand-rel"} <= set(left)
    assert not (venvs / "cand-rel" / note).exists()
    assert err.count(f"could not write {venvs / 'old-3' / note}") == 1


@pytest.mark.usefixtures("stand_in_install")
def test_empty_home_without_compensation_is_installer_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    src = git_source(tmp_path, "src-a")
    monkeypatch.setenv("HOME", "")
    for var in ("CLAGENTIC_LOADOUT_HOME", "CLAGENTIC_LOADOUT_BIN_DIR"):
        monkeypatch.delenv(var, raising=False)

    rc = update_verb.main(["--source", str(src), "--config-root", str(tmp_path / "cfg")])

    assert rc == EXIT_INSTALLER_ERROR
    assert "HOME" in capsys.readouterr().err


def _full_head(src: Path) -> str:
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()


def _break_scripts(release: Path) -> dict[Path, bytes]:
    """Make every console script of *release* exit 1; returns the originals."""
    scripts = [release / "bin" / "clagentic-loadout", *(release / "bin").glob("loadout-*")]
    saved = {script: script.read_bytes() for script in scripts}
    for script in scripts:
        script.write_text("#!/bin/sh\nexit 1\n")
    return saved


def _mend(saved: dict[Path, bytes]) -> None:
    for script, content in saved.items():
        script.write_bytes(content)


@pytest.mark.usefixtures("copied_releases")
def test_previous_restores_the_kept_release(host: _Host, tmp_path: Path, capsys) -> None:
    src = git_source(tmp_path, "src-restore")
    a = _head(src)
    rc, first, err = host.run(capsys, source=src)
    assert rc == EXIT_OK, err
    assert first["restore_command"] is None and "no previous" in first["restore_command_reason"]

    _commit_marker(src, "b")
    b = _head(src)
    rc, second, err = host.run(capsys, source=src)
    assert rc == EXIT_OK, err
    release_a, release_b = host.data / "venvs" / a, host.data / "venvs" / b
    command = shlex.split(second["restore_command"])
    assert command[0] == str(release_a / "bin" / "clagentic-loadout")

    before = host.snapshot()
    rc, plan, err = host.run(capsys, "--previous", "--replacing", b, "--dry-run")
    assert rc == EXIT_OK, err
    assert (plan["live_release"], plan["target_release"], plan["switched"]) == (b, a, False)
    assert host.snapshot() == before

    # Each row leaves live on B: (arrange, undo, text the refusal names).
    record = host.data / "previous-live"
    broken: dict[Path, bytes] = {}
    for arrange, undo, named in (
        (record.unlink, lambda: record.write_text(a + "\n"), "no previous release is recorded"),
        (lambda: record.write_text("gone\n"), lambda: record.write_text(a + "\n"), "is gone"),
        (lambda: broken.update(_break_scripts(release_a)), lambda: _mend(broken), "not usable"),
    ):
        arrange()
        rc, result, err = host.run(capsys, "--previous", "--replacing", b)
        assert (rc, result, host.live()) == (EXIT_NO_PREVIOUS, None, b), err
        assert named in err and str(host.data) in err
        undo()

    # A kept release without the command: the install result says so.
    kept = release_a / "bin" / "clagentic-loadout"
    original = kept.read_bytes()
    kept.write_text("#!/bin/sh\necho usage: update\n")
    rc, same, err = host.run(capsys, source=src)
    assert rc == EXIT_OK, err
    assert same["restore_command"] is None
    assert "does not have the restore command" in same["restore_command_reason"]
    kept.write_bytes(original)

    # The live release's own scripts are unusable; the printed command still runs.
    _break_scripts(release_b)
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    done = subprocess.run(
        command, capture_output=True, text=True, env={"HOME": str(empty_home), "PATH": "/usr/bin:/bin"}
    )
    assert done.returncode == EXIT_OK, done.stderr
    restored = json.loads(done.stdout)
    assert (restored["live_release"], restored["previous_release"]) == (a, b)
    assert restored["data_dir"] == str(host.data) and restored["switched"] is True
    assert host.live() == a and record.read_text().strip() == b
    assert host.releases() == sorted([a, b])

    rc, result, err = host.run(capsys, "--previous", "--replacing", b)
    assert (rc, result, host.live()) == (EXIT_NOT_LIVE, None, a)
    assert a in err and b in err

    _commit_marker(src, "c")
    c, full_c = _head(src), _full_head(src)
    rc, third, err = host.run(capsys, source=src)
    assert rc == EXIT_OK, err
    assert (host.live(), record.read_text().strip()) == (c, a)

    rc, result, err = host.run(capsys, "--previous", "--replacing", full_c)
    assert rc == EXIT_OK, err
    assert host.live() == a


@pytest.mark.parametrize(
    "flags, code, named",
    [
        (["--previous"], EXIT_USAGE, "--replacing"),
        (["--replacing", "abc"], EXIT_USAGE, "--previous"),
        (["--previous", "--replacing", "abc", "--source", "x"], EXIT_USAGE, "--source"),
        (["--previous", "--replacing", "abc", "--channel", "c"], EXIT_USAGE, "--channel"),
        (["--previous", "--replacing", "abc", "--promote", "c"], EXIT_USAGE, "--promote"),
        (["--previous", "--replacing", "abc"], EXIT_NO_PREVIOUS, "no live link"),
    ],
)
def test_previous_refusals_that_need_no_install(
    host: _Host, capsys, flags: list[str], code: int, named: str
) -> None:
    rc, result, err = host.run(capsys, *flags)

    assert (rc, result) == (code, None)
    assert named in err
    assert host.snapshot() == []
