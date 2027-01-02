"""Shared fixtures-as-functions for tests that run scripts/install.sh against a
copy of this checkout.

Installing straight from the live checkout makes a test depend on the checkout's
state: install.sh gives a dirty tree a fresh nonce release id, a build in place
writes build/ and *.egg-info into it (so two suites running in one checkout step on
each other), and untracked content (a nested worktree, scratch files) would be
copied into the installed release. Tests install from a copy built here that holds
the tracked files only."""

from __future__ import annotations

import atexit
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import _release_copy

CHECKOUT = Path(__file__).resolve().parent.parent

# Tracked top-level directories an installer source does not need.
_SKIPPED_TOP_LEVEL = frozenset({"tests", "docs"})


def tracked_paths(root: Path) -> list[str]:
    """The paths the git index of *root* lists, repo-relative. Raises when *root* is
    not a git work tree: a tracked-files copy has nothing to copy from otherwise."""
    done = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=False
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"cannot list the tracked files of {str(root)!r}: "
            f"{done.stderr.decode(errors='replace').strip()}"
        )
    return [entry for entry in done.stdout.decode().split("\0") if entry]


def copy_tracked(root: Path, dst: Path) -> Path:
    """Copy the tracked files of the work tree at *root* into *dst*, with their
    working-tree content, so an edit to a tracked file is tested and nothing
    untracked or ignored (nested worktrees, build output, scratch) comes along. A
    tracked path deleted in the work tree is skipped."""
    dst.mkdir(parents=True)
    for rel in tracked_paths(root):
        if rel.split("/", 1)[0] in _SKIPPED_TOP_LEVEL:
            continue
        source = root / rel
        if not (source.is_symlink() or source.is_file()):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
        else:
            shutil.copy2(source, target)
    return dst


def source_copy(tmp_path: Path, name: str = "src-copy") -> Path:
    """A tracked-files copy of this checkout with no .git, so each install gets a
    fresh timestamp-pid release id."""
    return copy_tracked(CHECKOUT, tmp_path / name)


def installable_source() -> Path:
    """A fresh writable tracked-files copy of this checkout, for a real pip install.

    pip builds a local directory in place and setuptools writes its metadata
    (build/, *.egg-info) into that directory, so a run whose filesystem is read-only
    outside its temp directory (the sandbox of `test run`) cannot install straight
    from the live checkout, and a build there would collide with any other run in
    it. Each call gets its own copy, so one install's build output never shows up
    in another caller's source. The copy lives under the temp directory and is
    removed at exit."""
    root = Path(tempfile.mkdtemp(prefix="loadout-src-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return copy_tracked(CHECKOUT, root / "checkout")


# The python3 an installer under test finds first on PATH. Only `-m venv DIR` is
# answered here; every other call goes to the real interpreter.
_STAND_IN_PYTHON = """#!/bin/sh
if [ "$1" = -m ] && [ "$2" = venv ]; then
    mkdir -p "$3/bin" && cp "{parts}"/* "$3/bin/"
    exit
fi
exec "{real}" "$@"
"""

# The interpreter of a stand-in release: its console scripts and the installer's
# completeness checks succeed, the permission-rule helper runs for real from the
# source that was "installed", and any other call fails loudly.
_STAND_IN_RELEASE_PYTHON = """#!/bin/sh
case "$*" in
    "-c "*) exit 1 ;;  # the help check with one load: no answer, so script by script
    "-I -m pip check") exit 0 ;;
    "-I -m clagentic_loadout._install_check") exit 0 ;;
    "-m clagentic_loadout.repo_test.permission"*)
        PYTHONPATH="$(cat "$(dirname "$0")/../stand-in-source")/src" exec "{real}" "$@" ;;
    /*) exit 0 ;;
esac
echo "stand-in release python: unexpected call: $*" >&2
exit 97
"""

# Writes the source's declared console scripts, in the wrapper form pip uses, and
# builds and fetches nothing. Records the cache directory it was handed.
_STAND_IN_PIP = """#!/bin/sh
bin="$(dirname "$0")"
for source in "$@"; do :; done
if [ "$1" != install ] || [ ! -f "$source/pyproject.toml" ]; then
    echo "stand-in pip: unexpected call: $*" >&2
    exit 97
fi
printf '%s' "$source" > "$bin/../stand-in-source"
printf '%s' "${PIP_CACHE_DIR-}" > "$bin/../stand-in-pip-cache"
sed -n '/^\\[project\\.scripts\\]/,/^\\[build-system\\]/s/^\\([A-Za-z0-9_-]*\\)[ \\t]*=.*/\\1/p' \\
    "$source/pyproject.toml" |
while read -r name; do
    cat > "$bin/$name" <<SCRIPT
#!/bin/sh
'\'\'exec' "$bin/python3" "\\$0" "\\$@"
' '\'\'
SCRIPT
    chmod 755 "$bin/$name"
done
"""


def _builder(root: Path, release_files: dict[str, str]) -> Path:
    """Write under *root* a python3 whose `-m venv DIR` puts *release_files* in
    DIR/bin, and return the directory to put first on PATH."""
    real = shutil.which("python3")
    assert real, "no python3 on PATH to back the stand-in"
    bin_dir, parts = root / "bin", root / "release"
    bin_dir.mkdir()
    parts.mkdir()
    written = [(bin_dir / "python3", _STAND_IN_PYTHON)]
    written += [(parts / name, text) for name, text in release_files.items()]
    for path, text in written:
        path.write_text(text.replace("{parts}", str(parts)).replace("{real}", real))
        path.chmod(0o755)
    return bin_dir


def stand_in_builder(root: Path) -> Path:
    """A stand-in for the environment builder and pip under *root*; returns the
    directory to put first on PATH. A venv-tier install run with it goes through
    the installer script whole (release directory, verification, switch, links,
    skills, config) while no package is built or fetched."""
    return _builder(root, {"python3": _STAND_IN_RELEASE_PYTHON, "pip": _STAND_IN_PIP})


def copying_builder(root: Path, template: Path) -> Path:
    """As stand_in_builder, but its pip gives a complete, working release: a copy
    of the real one *template* describes (see _release_copy)."""
    real = shutil.which("python3")
    module = Path(_release_copy.__file__).read_text()
    pip = f"#!{real}\nTEMPLATE_INFO = {str(template)!r}\n"
    # A __future__ import has to stay the first statement of the written file.
    pip += module.replace("from __future__ import annotations\n", "")
    return _builder(root, {"pip": pip})


def package_template(root: Path, packages: Path) -> Path:
    """The run's one real install whose release the copying builder copies, built
    by the installer from the folder *packages* once under *root*, whoever asks
    first. Returns the file that describes it."""
    root.mkdir(parents=True, exist_ok=True)
    info = root / "template.json"
    with open(root / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if info.exists():
            return info
        source = installable_source()
        # Taken before the build, which writes its own metadata into the source.
        digest = _release_copy.fingerprint(source)
        (root / "home").mkdir(exist_ok=True)
        done = subprocess.run(
            [
                "/bin/sh", str(source / "scripts" / "install.sh"), "--installer", "venv",
                "--data-dir", str(root / "data"), "--bin-dir", str(root / "bin"),
                "--skills-dir", str(root / "skills"), "--no-seed-config",
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ, "HOME": str(root / "home"),
                "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(packages),
            },
        )
        if done.returncode != 0:
            raise RuntimeError(f"the run's template install failed:\n{done.stderr}")
        release = root / "data" / os.readlink(root / "data" / "venv")
        info.write_text(json.dumps({"release": str(release), "fingerprint": digest}))
    return info


def installer_functions(*names: str) -> str:
    """The shell functions *names* of scripts/install.sh, verbatim."""
    lines = (CHECKOUT / "scripts" / "install.sh").read_text().splitlines()
    found = []
    for name in names:
        start = lines.index(f"{name}() {{")
        found.extend(lines[start : lines.index("}", start) + 1])
    return "\n".join(found)


def _build_requirements(pyproject: Path) -> list[str]:
    """The build-system.requires entries of *pyproject*."""
    table = pyproject.read_text().split("[build-system]", 1)[1]
    listed = re.search(r"(?m)^requires\s*=\s*\[(.*?)\]", table, re.S)
    assert listed, f"no build-system.requires in {pyproject}"
    return re.findall(r"""["']([^"']+)["']""", listed.group(1))


def package_folder(root: Path) -> Path:
    """A folder of wheels a pip install of this package needs: its dependencies and
    build requirements. Built once under *root*, whoever asks first; the others
    wait for it. Building it needs the network."""
    root.mkdir(parents=True, exist_ok=True)
    wheels = root / "wheels"
    built = root / "built"
    with open(root / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if built.exists():
            return wheels
        # The same python3 the installer under test makes its venvs with, and a
        # pip cache of this folder's own, so nothing under HOME is written.
        builder = root / "builder"
        subprocess.run(["python3", "-m", "venv", str(builder)], check=True)
        source = installable_source()
        env = {**os.environ, "PIP_CACHE_DIR": str(root / "pip-cache")}
        for name in ("PIP_NO_INDEX", "PIP_FIND_LINKS"):
            env.pop(name, None)
        done = subprocess.run(
            [
                str(builder / "bin" / "pip"), "wheel", "--wheel-dir", str(wheels),
                str(source), *_build_requirements(source / "pyproject.toml"),
            ],
            capture_output=True, text=True, env=env,
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"building the folder of packages failed (it needs network access):\n{done.stderr}"
            )
        built.write_text("built\n")
    return wheels


def git_source(tmp_path: Path, name: str) -> Path:
    """A source copy committed as a clean git work tree, so release ids are
    sha-based and independent of the live checkout's state."""
    src = source_copy(tmp_path, name)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q"], cwd=src, check=True)
    subprocess.run(["git", "add", "-A"], cwd=src, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=src, check=True)
    return src
