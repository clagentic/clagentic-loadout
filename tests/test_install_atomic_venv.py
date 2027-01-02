"""Atomic per-release venv switch in scripts/install.sh (venv tier).

Every release is installed into DATA_DIR/venvs/<id>, verified, and only then
pointed at by the DATA_DIR/venv symlink with one rename. These tests run the
real installer against temp HOMEs and temp data dirs: migration from the old
real-directory layout, atomic switching with previous-release retention,
pruning, failure isolation, concurrent execution during a reinstall, and the
default caller shape (HOME set, no flags).

Sources are copies of this checkout with no .git, so each install gets a fresh
timestamp-pid release id and therefore a genuinely new release.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_install_script import (
    CHECKOUT,
    INSTALL_SH,
    _fake_externally_managed_python,
    _restricted_path_env,
)

from _install_support import git_source as _git_source
from _install_support import installable_source, installer_functions
from _install_support import source_copy as _source_copy

class _Layout:
    """Data dir, bin dir, HOME and env for one isolated install target."""

    def __init__(self, tmp_path: Path) -> None:
        self.data = tmp_path / "data"
        self.bin = tmp_path / "bin"
        self.skills = tmp_path / "skills"
        self.home = tmp_path / "home"
        self.home.mkdir(exist_ok=True)
        self.env = {**os.environ, "HOME": str(self.home)}
        for var in ("PIP_CACHE_DIR", "CLAGENTIC_LOADOUT_HOME", "CLAGENTIC_LOADOUT_BIN_DIR"):
            self.env.pop(var, None)

    def install(self, source: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "/bin/sh", str(INSTALL_SH),
                "--installer", "venv",
                "--source", str(source),
                "--data-dir", str(self.data),
                "--bin-dir", str(self.bin),
                "--skills-dir", str(self.skills),
                "--no-seed-config",
            ],
            capture_output=True,
            text=True,
            env=self.env,
        )

    @property
    def live(self) -> Path:
        return self.data / "venv"

    def live_release(self) -> str:
        assert self.live.is_symlink(), f"{self.live} is not a symlink"
        target = os.readlink(self.live)
        assert target.startswith("venvs/"), target
        return target[len("venvs/"):]

    def releases(self) -> list[str]:
        venvs = self.data / "venvs"
        return sorted(p.name for p in venvs.iterdir()) if venvs.is_dir() else []

    def assert_bin_links_work(self) -> None:
        link = self.bin / "clagentic-loadout"
        assert link.is_symlink()
        assert os.readlink(link) == str(self.live / "bin" / "clagentic-loadout")
        done = subprocess.run([str(link), "--help"], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr


@pytest.mark.usefixtures("stand_in_install")
def test_first_install_migrates_real_directory_venv(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    legacy = layout.data / "venv"
    legacy.mkdir(parents=True)
    (legacy / "legacy-marker").write_text("old\n")

    result = layout.install(_source_copy(tmp_path))

    assert result.returncode == 0, result.stderr
    assert "MIGRATION" in result.stderr
    new_release = layout.live_release()
    releases = layout.releases()
    assert new_release in releases
    legacy_dirs = [r for r in releases if r.startswith("legacy-")]
    assert len(legacy_dirs) == 1
    assert (layout.data / "venvs" / legacy_dirs[0] / "legacy-marker").is_file()
    layout.assert_bin_links_work()


@pytest.mark.usefixtures("stand_in_install")
def test_second_install_switches_atomically_keeps_previous_and_prunes(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    legacy = layout.data / "venv"
    legacy.mkdir(parents=True)

    first = layout.install(_source_copy(tmp_path, "src-1"))
    assert first.returncode == 0, first.stderr
    release_1 = layout.live_release()

    second = layout.install(_source_copy(tmp_path, "src-2"))
    assert second.returncode == 0, second.stderr
    assert "MIGRATION" not in second.stderr
    release_2 = layout.live_release()
    assert release_2 != release_1

    # Three installs in a row do not take a replaced release away.
    for name in ("src-3", "src-4"):
        done = layout.install(_source_copy(tmp_path, name))
        assert done.returncode == 0, done.stderr
    release_4 = layout.live_release()
    replaced = layout.data / "venvs" / release_1
    done = subprocess.run(
        [str(replaced / "bin" / "loadout-merge"), "--help"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    # The migrated legacy directory stays too: a process may still run from it.
    (legacy_dir,) = (r for r in layout.releases() if r.startswith("legacy-"))
    assert {release_1, release_2, release_4} <= set(layout.releases())

    # Noted as unused for more than 24 hours, it goes with the next install.
    day_ago = time.time() - 25 * 3600
    for release in (legacy_dir, release_1):
        os.utime(layout.data / "venvs" / release / "clagentic-loadout-unused-since", (day_ago, day_ago))
    fifth = layout.install(_source_copy(tmp_path, "src-5"))
    assert fifth.returncode == 0, fifth.stderr
    remaining = set(layout.releases())
    assert not remaining & {legacy_dir, release_1}
    assert {release_2, release_4, layout.live_release()} <= remaining
    layout.assert_bin_links_work()


def _stand_in_live_then_real(tmp_path: Path, request: pytest.FixtureRequest) -> _Layout:
    """A layout whose live release is a stand-in; the installs after it are real."""
    real_path = os.environ["PATH"]
    request.getfixturevalue("stand_in_install")
    layout = _Layout(tmp_path)
    good = layout.install(_source_copy(tmp_path, "src-good"))
    assert good.returncode == 0, good.stderr
    layout.env["PATH"] = real_path
    return layout


@pytest.mark.usefixtures("offline_packages")
def test_failed_build_leaves_live_venv_untouched(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    layout = _stand_in_live_then_real(tmp_path, request)
    live_before = layout.live_release()
    releases_before = layout.releases()

    broken = _source_copy(tmp_path, "src-broken")
    (broken / "pyproject.toml").write_text("[project\nname = \n")

    result = layout.install(broken)

    assert result.returncode == 3, result.stderr
    # pip itself refused it: the installer never got as far as its own check.
    assert "verification failed" not in result.stderr
    assert layout.live_release() == live_before
    assert layout.releases() == releases_before
    layout.assert_bin_links_work()


@pytest.mark.usefixtures("offline_packages")
def test_failed_verification_leaves_live_venv_untouched(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    layout = _stand_in_live_then_real(tmp_path, request)
    live_before = layout.live_release()
    releases_before = layout.releases()

    # Builds and installs fine, but every console script dies on import, so
    # --version exits non-zero and verification must refuse the release.
    unverifiable = _source_copy(tmp_path, "src-unverifiable")
    init = unverifiable / "src" / "clagentic_loadout" / "__init__.py"
    init.write_text(init.read_text() + "\nraise RuntimeError('broken release')\n")

    result = layout.install(unverifiable)

    assert result.returncode == 3, result.stderr
    assert "verification failed" in result.stderr
    assert layout.live_release() == live_before
    assert layout.releases() == releases_before
    layout.assert_bin_links_work()


@pytest.mark.usefixtures("copied_releases")
def test_console_script_never_fails_during_a_reinstall(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    first = layout.install(_source_copy(tmp_path, "src-1"))
    assert first.returncode == 0, first.stderr
    release_before = layout.live_release()

    stop = threading.Event()
    failures: list[str] = []
    runs: list[int] = []

    def hammer(script: str) -> None:
        while not stop.is_set():
            done = subprocess.run(
                [str(layout.bin / script), "--help"], capture_output=True, text=True
            )
            runs.append(done.returncode)
            if done.returncode != 0:
                failures.append(f"{script}: rc={done.returncode} {done.stderr[-300:]}")

    threads = [
        threading.Thread(target=hammer, args=(name,))
        for name in ("clagentic-loadout", "loadout-merge")
    ]
    for thread in threads:
        thread.start()
    try:
        second = layout.install(_source_copy(tmp_path, "src-2"))
    finally:
        stop.set()
        for thread in threads:
            thread.join()

    assert second.returncode == 0, second.stderr
    assert layout.live_release() != release_before
    assert len(runs) >= 10, "the loop barely ran; the test proves nothing"
    assert failures == []


def test_default_caller_shape_home_set_no_flags(tmp_path: Path) -> None:
    """HOME set, no flags, as the post-merge step invokes it: the venv tier is
    selected (no pipx/uv, PEP 668 interpreter) and the bin dir, data dir and
    console-script names are the documented defaults.

    This is the run's one install from the network, as a user does it: no folder
    of packages and no pip cache, so a package that can no longer be fetched
    fails here. Without network it fails."""
    stub_python = _fake_externally_managed_python(tmp_path)
    env = _restricted_path_env(tmp_path, extra_bin_dirs=(stub_python.parent,))
    home = tmp_path / "home"
    home.mkdir()
    env["HOME"] = str(home)
    for var in (
        "CLAGENTIC_LOADOUT_HOME", "CLAGENTIC_LOADOUT_BIN_DIR",
        "PIP_CACHE_DIR", "XDG_CACHE_HOME", "PIP_NO_INDEX", "PIP_FIND_LINKS",
    ):
        env.pop(var, None)

    # The installer's default source is the checkout it lives in; run the tracked-files
    # copy's own install.sh so the default source is the copy, never the live checkout
    # (see installable_source).
    result = subprocess.run(
        ["/bin/sh", str(installable_source() / "scripts" / "install.sh")],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, (
        f"the install from the network failed; this test needs network access:\n{result.stderr}"
    )
    data = home / ".local" / "share" / "clagentic" / "loadout"
    assert (data / "venv").is_symlink()
    assert os.readlink(data / "venv").startswith("venvs/")
    expected = {
        line.split("=")[0].strip()
        for line in (CHECKOUT / "pyproject.toml").read_text().split("[project.scripts]")[1]
        .split("[build-system]")[0].splitlines()
        if "=" in line
    }
    assert expected
    bin_dir = home / ".local" / "bin"
    for name in sorted(expected):
        link = bin_dir / name
        assert link.is_symlink(), name
        assert os.readlink(link) == str(data / "venv" / "bin" / name)
        done = subprocess.run([str(link), "--help"], capture_output=True, text=True)
        assert done.returncode == 0, f"{name}: {done.stderr}"
    assert (home / ".config" / "clagentic" / "loadout" / "config.yaml").is_file()


def _live_python(layout: _Layout, code: str) -> str:
    done = subprocess.run(
        [str(layout.live / "bin" / "python3"), "-c", code], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.usefixtures("offline_packages")
def test_release_is_built_from_the_commit_not_from_untracked_or_ignored_files(
    tmp_path: Path,
) -> None:
    layout = _Layout(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    layout.env["TMPDIR"] = str(scratch)
    src = _git_source(tmp_path, "src-dirty")
    package = src / "src" / "clagentic_loadout"
    sha12 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=src, check=True, capture_output=True, text=True
    ).stdout.strip()[:12]
    (package / "untracked_probe.py").write_text("VALUE = 'one'\n")
    # An ignored stale build dir with a module the commit does not have, plus its
    # bytecode: what setuptools would copy into a release built in place.
    stale = src / "build" / "lib" / "clagentic_loadout"
    (stale / "__pycache__").mkdir(parents=True)
    (stale / "ghost.py").write_text("VALUE = 'ghost'\n")
    (stale / "__pycache__" / "ghost.cpython-311.pyc").write_bytes(b"\0")
    (src / ".git" / "info" / "exclude").write_text("build/\n")

    result = layout.install(src)

    assert result.returncode == 0, result.stderr
    assert layout.live_release() == sha12
    present = _live_python(
        layout,
        "import importlib.util as u; print([m for m in ('untracked_probe', 'ghost') "
        "if u.find_spec('clagentic_loadout.' + m)])",
    )
    assert present == "[]"
    assert list(scratch.iterdir()) == [], "the export directory outlived the install"


@pytest.mark.usefixtures("stand_in_install")
def test_clean_commit_reuses_its_verified_release(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    src = _git_source(tmp_path, "src-clean")

    first = layout.install(src)
    assert first.returncode == 0, first.stderr
    release_1 = layout.live_release()

    second = layout.install(src)

    assert second.returncode == 0, second.stderr
    assert "already built and verified" in second.stderr
    assert "already points at release" in second.stderr
    assert layout.live_release() == release_1
    assert layout.releases() == [release_1]

    # A broken release that no link points at is not rebuilt in place either.
    assert layout.install(_source_copy(tmp_path, "src-other")).returncode == 0
    (layout.data / "venvs" / release_1 / "bin" / "loadout-merge").unlink()

    third = layout.install(src)

    assert third.returncode == 0, third.stderr
    assert "failed verification" in third.stderr
    assert layout.live_release().startswith(f"{release_1}-r")
    assert not (layout.data / "venvs" / release_1 / "bin" / "loadout-merge").exists()
    assert (layout.data / "venvs" / release_1 / "bin" / "loadout-push").is_file()


@pytest.mark.usefixtures("stand_in_install")
def test_missing_declared_script_fails_verification_and_release_is_rebuilt(
    tmp_path: Path,
) -> None:
    layout = _Layout(tmp_path)
    src = _git_source(tmp_path, "src-missing")

    first = layout.install(src)
    assert first.returncode == 0, first.stderr
    release_1 = layout.live_release()
    (layout.data / "venvs" / release_1 / "bin" / "loadout-merge").unlink()

    second = layout.install(src)

    # The reused release fails re-verification, so it is never trusted: a
    # sibling release is built and switched to, and the live venv is whole.
    assert second.returncode == 0, second.stderr
    assert "declared script" in second.stderr
    assert "failed verification" in second.stderr
    release_2 = layout.live_release()
    assert release_2 != release_1
    assert (layout.data / "venvs" / release_2 / "bin" / "loadout-merge").is_file()
    layout.assert_bin_links_work()


def _verify(release: Path, call: str) -> subprocess.CompletedProcess[str]:
    """Run the installer's own verification shell on *release*."""
    names = sorted(
        line.split("=")[0].strip()
        for line in (CHECKOUT / "pyproject.toml").read_text().split("[project.scripts]")[1]
        .split("[build-system]")[0].splitlines()
        if "=" in line
    )
    body = installer_functions("_scripts_answer_help", "_verify_release")
    return subprocess.run(
        ["/bin/sh", "-c",
         f'PROG=install.sh; SCRIPT_NAMES="{" ".join(names)}"; SCRIPT_NAMES_DECLARED=1\n'
         f'{body}\n{call}', "sh", str(release)],
        capture_output=True, text=True,
    )


def test_a_script_that_fails_is_named_and_an_older_release_is_checked_one_by_one(
    tmp_path: Path, copied_releases: None
) -> None:
    layout = _Layout(tmp_path)
    src = _git_source(tmp_path, "src-verify")
    assert layout.install(src).returncode == 0
    broken = layout.data / "venvs" / layout.live_release()
    with next(broken.glob("lib/python*/site-packages/clagentic_loadout/transcript/verb.py")).open("a") as module:
        module.write("raise RuntimeError('broken script module')\n")

    second = layout.install(src)

    assert second.returncode == 0, second.stderr
    assert f"verification failed: {broken}/bin/loadout-transcript --help did not exit 0." in second.stderr
    release = layout.data / "venvs" / layout.live_release()
    assert release != broken

    answer = '_scripts_answer_help "$1/bin/python3" "$1"/bin/loadout-*'
    assert _verify(release, answer).returncode == 0, "the check with one load gave no answer"
    # A release from before that check: no answer, and verified script by script.
    check = next(release.glob("lib/python*/site-packages/clagentic_loadout/_install_check.py"))
    check.write_text(check.read_text().replace("def help_scripts(", "def absent("))
    assert _verify(release, answer).returncode == 1
    older = _verify(release, '_verify_release "$1"')
    assert older.returncode == 0, older.stderr

    (release / "bin" / "loadout-merge").chmod(0o644)
    refused = _verify(release, '_verify_release "$1"')
    assert refused.returncode == 1
    assert f"declared script {release}/bin/loadout-merge is missing." in refused.stderr


def _check_install(layout: _Layout, *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(layout.live / "bin" / "clagentic-loadout"), "--check-install", *flags],
        capture_output=True,
        text=True,
    )


def _uninstall_from_release(layout: _Layout, release: str, *dists: str) -> None:
    subprocess.run(
        [str(layout.data / "venvs" / release / "bin" / "pip"), "uninstall", "-y", *dists],
        check=True,
        capture_output=True,
    )


@pytest.mark.usefixtures("offline_packages")
def test_release_missing_declared_dependency_is_refused_and_live_untouched(
    tmp_path: Path,
) -> None:
    layout = _Layout(tmp_path)
    good = layout.install(_source_copy(tmp_path, "src-good"))
    assert good.returncode == 0, good.stderr
    live_before = layout.live_release()
    releases_before = layout.releases()

    # A declared dependency that installs as metadata only: every console
    # script still exits 0 on --help, so only the dependency check can refuse it.
    lonely = tmp_path / "lonely-dep"
    lonely.mkdir()
    (lonely / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n'
        '[project]\nname = "lonely-dep"\nversion = "1.0"\n'
        "[tool.setuptools]\npy-modules = []\n"
    )
    incomplete = _source_copy(tmp_path, "src-incomplete")
    pyproject = incomplete / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            '"cryptography>=42",', f'"cryptography>=42",\n    "lonely-dep @ {lonely.as_uri()}",'
        )
    )

    result = layout.install(incomplete)

    assert result.returncode == 3, result.stderr
    assert "verification failed" in result.stderr
    assert "lonely-dep" in result.stderr and "lonely_dep" in result.stderr
    assert layout.live_release() == live_before
    assert layout.releases() == releases_before


@pytest.mark.usefixtures("copied_releases")
def test_reused_release_missing_a_dependency_is_never_switched_live_as_is(
    tmp_path: Path,
) -> None:
    layout = _Layout(tmp_path)
    src = _git_source(tmp_path, "src-reuse")
    first = layout.install(src)
    assert first.returncode == 0, first.stderr
    release_1 = layout.live_release()
    _uninstall_from_release(layout, release_1, "jsonschema")

    second = layout.install(src)

    assert second.returncode == 0, second.stderr
    assert "failed verification" in second.stderr
    assert "jsonschema" in second.stderr
    assert layout.live_release() != release_1
    assert _live_python(layout, "import jsonschema, referencing") == ""


@pytest.mark.usefixtures("copied_releases")
def test_check_install_verb_lists_dependencies_on_a_complete_release(tmp_path: Path) -> None:
    """One release for both states: read complete, then with a dependency taken out."""
    layout = _Layout(tmp_path)
    assert layout.install(_source_copy(tmp_path, "src-complete")).returncode == 0

    plain = _check_install(layout)
    as_json = _check_install(layout, "--json")

    assert plain.returncode == 0, plain.stdout + plain.stderr
    payload = json.loads(as_json.stdout)
    assert as_json.returncode == 0 and payload["ok"] is True
    declared = {dep["distribution"].lower() for dep in payload["dependencies"]}
    assert {"jsonschema", "referencing", "pyyaml", "pyjwt", "cryptography"} <= declared
    for name in declared:
        assert name in plain.stdout.lower()

    _uninstall_from_release(layout, layout.live_release(), "jsonschema")

    plain = _check_install(layout)
    as_json = _check_install(layout, "--json")

    assert plain.returncode == 65
    assert "jsonschema" in plain.stdout
    payload = json.loads(as_json.stdout)
    assert as_json.returncode == 65 and payload["ok"] is False
    assert any("jsonschema" in failure for failure in payload["failures"])
