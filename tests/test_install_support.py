"""Installer tests build from a tracked-files copy, never from the live checkout."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

from _install_support import CHECKOUT, copy_tracked, installable_source, tracked_paths

_TESTS = Path(__file__).resolve().parent
_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def test_the_copy_holds_tracked_files_only(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    for rel in ("pyproject.toml", "src/pkg/mod.py", "tests/test_x.py", ".gitignore"):
        (root / rel).write_text("tracked\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "pyproject.toml", "src/pkg/mod.py", "tests/test_x.py", ".gitignore"], cwd=root, check=True)
    subprocess.run([*_GIT, "commit", "-q", "-m", "seed"], cwd=root, check=True)
    (root / ".gitignore").write_text("ignored.txt\n")
    # Untracked, ignored and nested-worktree content, and a tracked file edited since.
    (root / "scratch.py").write_text("untracked\n")
    (root / "ignored.txt").write_text("ignored\n")
    (root / ".claude" / "worktrees" / "other" / "src").mkdir(parents=True)
    (root / ".claude" / "worktrees" / "other" / "src" / "mod.py").write_text("nested\n")
    (root / "src" / "pkg" / "mod.py").write_text("edited\n")

    copy = copy_tracked(root, tmp_path / "copy")

    copied = sorted(str(p.relative_to(copy)) for p in copy.rglob("*") if p.is_file())
    assert copied == [".gitignore", "pyproject.toml", "src/pkg/mod.py"]
    # A tracked file's working-tree content is what an installer test must see.
    assert (copy / "src" / "pkg" / "mod.py").read_text() == "edited\n"


def test_the_shared_installable_source_is_a_subset_of_the_tracked_files() -> None:
    tracked = {rel for rel in tracked_paths(CHECKOUT) if rel.split("/", 1)[0] not in ("tests", "docs")}
    copy = installable_source()

    copied = {str(p.relative_to(copy)) for p in copy.rglob("*") if p.is_file() or p.is_symlink()}

    assert copied and copied <= tracked
    assert not any(part in ("build", "dist") or part.endswith(".egg-info") for rel in copied for part in rel.split("/"))


def test_no_test_installs_from_the_live_checkout() -> None:
    """Two shapes would build in place in the live checkout, and this guard checks
    both: a `--source` naming the checkout, in any test file; and a `_run(...)` call
    in test_install_script.py that names no `--source` and no `script=` copy, since
    `_run` then runs the checkout's own install.sh with its own directory as source.
    A call whose argument list is built elsewhere (a starred argument) is not read.
    Direct subprocess calls of INSTALL_SH are not covered here."""
    live_source = re.compile(r"""["']--source["']\s*,\s*str\(\s*(CHECKOUT|INSTALL_SH\.parent\.parent)\s*\)""")
    offenders = [
        path.name
        for path in sorted(_TESTS.glob("test_*.py"))
        if path.name != Path(__file__).name and live_source.search(path.read_text())
    ]
    assert offenders == []

    assert _sourceless_run_lines(_TESTS / "test_install_script.py") == []


# Flags after which install.sh stops before it builds anything.
_NO_BUILD_FLAGS = ("--help", "--version", "--print-plan", "--not-a-real-flag")


def _sourceless_run_lines(path: Path) -> list[int]:
    """Line numbers of `_run(...)` calls in *path* that would build from the checkout."""
    lines = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_run"):
            continue
        if any(keyword.arg == "script" for keyword in node.keywords):
            continue
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            continue
        constants = {arg.value for arg in node.args if isinstance(arg, ast.Constant)}
        if "--source" in constants or constants & set(_NO_BUILD_FLAGS):
            continue
        lines.append(node.lineno)
    return lines


def test_the_live_checkout_guard_sees_a_run_with_no_source(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "_run('--installer', 'venv', tmp_path=t)\n"
        "_run('--installer', 'venv', '--source', s, tmp_path=t)\n"
        "_run('--installer', 'venv', script=copy, tmp_path=t)\n"
        "_run('--help', tmp_path=t)\n"
    )
    assert _sourceless_run_lines(sample) == [1]
