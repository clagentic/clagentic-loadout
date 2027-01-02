"""scripts/impacted_tests.py: which tests a change takes.

One small made-up tree, built once. Each row is a change to it and the test files
the selector's entry point then lists.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "impacted_tests.py"
sys.path.insert(0, str(_SCRIPT.parent))

import impacted_tests  # noqa: E402

_ANCHOR = "from pathlib import Path\nROOT = Path(__file__).resolve().parent.parent\n"

_HELPER = _ANCHOR + "def build():\n    return ROOT / 'scripts' / 'install.sh'\n"

_TREE = {
    "pyproject.toml": "",
    ".clagentic/loadout/profile.yaml": "",
    "scripts/install.sh": "",
    "docs/guide.md": "",
    "docs/read.md": "",
    "src/pkg/__init__.py": "",
    "src/pkg/alpha.py": "SCHEMA = 'shape.schema.json'\n",
    "src/pkg/beta.py": "",
    "src/pkg/gamma.py": "from pkg import beta\n",
    "src/pkg/named.py": "",
    "src/pkg/helped.py": "",
    "src/pkg/lonely.py": "",
    "src/pkg/shape.schema.json": "{}",
    "src/pkg/orphan.json": "{}",
    "tests/conftest.py": (
        "import pytest\n@pytest.fixture\ndef built_release():\n"
        "    from _install_support import build\n    return build\n"
    ),
    "tests/_install_support.py": _HELPER,
    "tests/_helper.py": "from pkg import helped\n",
    "tests/test_alpha.py": "from pkg import alpha\n",
    # Names the installer without building its path: no installer test.
    "tests/test_gamma.py": _ANCHOR + "import pkg.gamma\nassert 'install.sh' not in str(ROOT)\n",
    "tests/test_named.py": "TARGET = 'pkg.named.run'\n",
    "tests/test_helped.py": "import _helper\n",
    "tests/test_release.py": "from pkg import alpha\ndef test_release(built_release):\n    pass\n",
    # Three ways to check the tree, and no name the selector could know them by.
    "tests/test_walks.py": _ANCHOR + "SOURCES = list((ROOT / 'src').rglob('*.py'))\n",
    "tests/test_lists_a_module.py": (
        "import os\nfrom pkg import named\nos.listdir(os.path.dirname(named.__file__))\n"
    ),
    "tests/test_lists_tracked.py": (
        _ANCHOR + "import subprocess\nsubprocess.run(['git', 'ls-files'], cwd=str(ROOT))\n"
    ),
    # Names the repository folder, lists only its own directory: no check of the tree.
    "tests/test_folder.py": (
        _ANCHOR + "SRC = str(ROOT / 'src')\ndef test_it(tmp_path):\n    list(tmp_path.rglob('*'))\n"
    ),
    "tests/test_docs.py": _ANCHOR + "DOC = ROOT / 'docs' / 'read.md'\n",
}

_CHECKS = {"walks", "lists_a_module", "lists_tracked"}

# (changes, the test files besides the checks of the tree, or the reason everything is taken)
_ROWS = {
    "imported": ({"src/pkg/alpha.py": "SCHEMA = 'shape.schema.json'\nX = 1\n"}, {"alpha"}),
    "a step further": ({"src/pkg/beta.py": "X = 1\n"}, {"gamma"}),
    "named in a string": ({"src/pkg/named.py": "X = 1\n"}, {"named"}),
    "through a helper": ({"src/pkg/helped.py": "X = 1\n"}, {"helped"}),
    "a helper": ({"tests/_helper.py": "from pkg import helped\nX = 1\n"}, {"helped"}),
    "a schema": ({"src/pkg/shape.schema.json": "[]"}, {"alpha"}),
    "a test file": ({"tests/test_folder.py": "X = 1\n"}, {"folder"}),
    "documentation": ({"docs/guide.md": "x"}, set()),
    "documentation a test reads": ({"docs/read.md": "x"}, {"docs"}),
    # The installer tests, and whatever else names the script.
    "the installer": ({"scripts/install.sh": "x"}, {"release", "gamma"}),
    "an installer helper": ({"tests/_install_support.py": _HELPER + "X = 1\n"}, {"release"}),
    "an installer test": (
        {"tests/test_release.py": "def test_release(built_release):\n    pass\n"},
        {"release"},
    ),
    "a workflow nothing names": ({".github/workflows/made-up.yml": "x"}, set()),
    "a file nothing names": (
        {"src/pkg/orphan.json": "[]"},
        "src/pkg/orphan.json: no test reaches it",
    ),
    "a module nothing imports": (
        {"src/pkg/lonely.py": "X = 1\n"},
        "src/pkg/lonely.py: no test reaches it",
    ),
    "with the installer, the same": (
        {"src/pkg/lonely.py": "X = 1\n", "scripts/install.sh": "x"},
        "src/pkg/lonely.py: no test reaches it",
    ),
    "conftest": ({"tests/conftest.py": ""}, "tests/conftest.py: changes"),
    "what the selection is built on": (
        {"src/clagentic_loadout/spec/import_graph.py": "X = 1\n"},
        "src/clagentic_loadout/spec/import_graph.py: changes",
    ),
    "the package list": ({"pyproject.toml": "x"}, "pyproject.toml: changes"),
    "deleted": ({"src/pkg/lonely.py": None}, "src/pkg/lonely.py: deleted or renamed"),
    "not python": ({"src/pkg/alpha.py": "def (\n"}, "src/pkg/alpha.py: not valid Python"),
    "python nothing covers": (
        {"scripts/other.py": ""},
        "scripts/other.py: Python that no rule covers",
    ),
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


def _write(root: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def _committed_tree(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("impacted-tree")
    _write(root, _TREE)
    _git(root, "init", "-q")
    _git(root, "add", "--all")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def tree(_committed_tree: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(_committed_tree, tmp_path / "tree"))


def _git_out(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    )
    return done.stdout


@pytest.mark.parametrize("changes, expected", _ROWS.values(), ids=_ROWS.keys())
def test_what_a_change_takes(tree: Path, capsys, changes, expected) -> None:
    _write(tree, changes)
    assert impacted_tests.main(["--root", str(tree), "--base", "HEAD"]) == 0
    out = capsys.readouterr().out.splitlines()
    files = {line[len("tests/test_") : -len(".py")] for line in out if line.startswith("tests/")}
    if isinstance(expected, str):
        assert expected in out[0]
        assert len(files) == len(list(tree.glob("tests/test_*.py")))
    else:
        assert files == expected | _CHECKS


def test_the_command_gets_the_files_and_its_exit_code_is_the_result(tree: Path) -> None:
    base = _git_out(tree, "rev-parse", "HEAD").strip()
    _write(tree, {"src/pkg/beta.py": "X = 1\n"})
    _git(tree, "commit", "-q", "-a", "-m", "committed")
    _write(tree, {"src/pkg/named.py": "X = 1\n", "tests/test_untracked.py": ""})
    echo = "import sys; print(' '.join(sys.argv[1:])); sys.exit(5)"
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "--base", base, "--", sys.executable, "-c", echo, "-x"],
        cwd=tree,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 5, done.stderr
    assert "impacted: 6 of" in done.stdout
    names = sorted(_CHECKS | {"gamma", "named", "untracked"})
    passed = ["-x", *(f"tests/test_{name}.py" for name in names)]
    assert done.stdout.splitlines()[-1] == " ".join(passed)


def test_this_repository_has_its_checks_of_the_tree_found() -> None:
    listed = _git_out(_REPO, "ls-files", "-z").split("\0")
    paths = [p for p in listed if p and (_REPO / p).is_file()]
    texts = {p: (_REPO / p).read_text(encoding="utf-8") for p in paths if p.startswith("tests/test_")}
    found = impacted_tests.tree_checks(texts)
    expected = {
        f"tests/test_{name}.py"
        for name in (
            "anonymization_guard",
            "interface_self",
            "review_atomic_io",
            "remote_value_never_interpolated",
            "regex_end_anchor",
        )
    }
    assert expected <= found
    assert not found & {"tests/test_gate_verb_isolation.py", "tests/test_review_queue.py"}
