"""Select the tests a change touches, and run them.

    python3 scripts/impacted_tests.py --base REV [--root DIR] [-- COMMAND...]

The change is everything between the merge base of REV and the work tree,
uncommitted and untracked files included. With COMMAND, the selected test files
are appended to it and it replaces this process, so its exit code is the result;
when everything is taken nothing is appended. Without COMMAND the selected files
are printed.

The rules, all read from the files and none from a list of test names:

- a changed module is covered by the test files that import it or name its dotted
  path; a test helper counts through the tests that import it; with no
  test that near, importers are followed step by step;
- a changed file that is neither Python nor documentation is imported by the files
  that name it;
- the checks that read the tree always run: test files that list or walk paths
  anchored at this repository;
- documentation takes the test files that name its file, and those checks;
- test files that install or copy a release run only when the installer changes;
- a file under .github/ that no Python file names takes those checks only, since no
  test can say anything about it;
- anything these rules cannot answer takes every test.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

# The selector reads the tree with the import graph of its own checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

CONFTEST = "tests/conftest.py"
INSTALLER = "scripts/install.sh"
# A change to one of these can change the meaning of any test, or of this selection.
EVERYTHING_PATHS = (
    CONFTEST,
    "pyproject.toml",
    ".clagentic/loadout/profile.yaml",
    "scripts/impacted_tests.py",
    # The selection is built on it.
    "src/clagentic_loadout/spec/import_graph.py",
)
# What the tests that install a release are about; their helpers are found by code.
INSTALLER_PATHS = (
    INSTALLER,
    "src/clagentic_loadout/_install_check.py",
    "src/clagentic_loadout/_source_commit.py",
)
INSTALLER_DIRS = ("src/clagentic_loadout/update/",)

# The checks that read the tree are found by text, a line at a time: a listing and
# a name for a path of this repository on one line. A listing split over two lines
# is missed; the whole run before the merge holds it.
_LISTING = re.compile(
    r"\.(?:glob|rglob|iterdir)\(|os\.(?:walk|listdir|scandir)\("
    r"|ls-files|ls-tree|iter_modules|walk_packages"
)
# A path built to the installer, as a test does to run or read it; the name alone,
# as in a configured command, is not one.
_INSTALLER_BUILT = re.compile(rf"""/\s*["']{re.escape(posixpath.basename(INSTALLER))}["']""")
_ANCHORS = ("__file__", "__path__", "CHECKOUT")
_ASSIGNMENT = re.compile(r"\s*(\w+)\s*(?::[^=]*)?=(?!=)")
_FUNCTION = re.compile(r"^def (\w+)\(([^)]*)\)[^\n]*:\n((?:(?:[ \t].*)?\n)*)", re.MULTILINE)


@dataclass(frozen=True)
class Selection:
    """``files`` are the test files taken, every one of them when ``everything``
    says why."""

    files: tuple[str, ...]
    total: int
    everything: str | None = None
    tree_checks: int = 0
    reached: int = 0
    installer_left_out: int = 0


def _is_test_file(path: str) -> bool:
    name = posixpath.basename(path)
    return path.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


def _is_helper(path: str) -> bool:
    if path == CONFTEST or _is_test_file(path):
        return False
    return path.startswith("tests/") and path.endswith(".py")


def _is_documentation(path: str) -> bool:
    if path.startswith(("src/", "tests/")):
        return False
    return path.endswith(".md") or path.startswith(("docs/", "media/")) or path == "LICENSE"


def _words(words) -> re.Pattern[str]:
    """A pattern matching any of *words* as a whole word."""
    either = "|".join(map(re.escape, sorted(words)))
    return re.compile(rf"(?<![\w-])(?:{either})(?![\w-])")


def _anchored_lines(text: str) -> list[str]:
    """The lines of *text* that name a path of this repository: an anchor, or a
    name assigned from one, directly or in up to three steps."""
    lines = text.splitlines()
    names = set(_ANCHORS)
    for _ in range(3):
        known = _words(names)
        names |= {m[1] for line in lines if known.search(line) and (m := _ASSIGNMENT.match(line))}
    known = _words(names)
    return [line for line in lines if known.search(line)]


def tree_checks(texts: dict[str, str]) -> set[str]:
    """The test files that list or walk this repository."""
    return {
        path
        for path, text in texts.items()
        if _is_test_file(path)
        and _LISTING.search(text)  # the quick look that spares most files the slow one
        and any(map(_LISTING.search, _anchored_lines(text)))
    }


def _read_tree(paths: list[str], read):
    """``(texts, importers, unparsed)`` of the Python files under src/ and tests/."""
    from clagentic_loadout.spec.import_graph import build_import_graph

    python = [p for p in paths if p.endswith(".py") and p.startswith(("src/", "tests/"))]
    texts = {p: read(p) for p in python}
    graph = build_import_graph(texts, frozenset(paths))
    importers: dict[str, set[str]] = defaultdict(set)
    for target, found in graph.importers.items():
        importers[target] |= found
    _add_string_imports(texts, importers)
    return texts, importers, graph.unparsed


def _add_string_imports(texts: dict[str, str], importers: dict[str, set[str]]) -> None:
    """An edge for each module of src/ that a file names by its dotted path in its
    text: a ``-m`` start, a patch target, a lazy import table or source text."""
    modules = {
        p[len("src/") : -len(".py")].replace("/", ".").removesuffix(".__init__"): p
        for p in texts
        if p.startswith("src/")
    }
    if not modules:
        return
    top = "|".join(map(re.escape, sorted({name.split(".")[0] for name in modules})))
    dotted = re.compile(rf"(?<![\w.])(?:{top})(?:\.\w+)+")
    from_import = re.compile(rf"from ((?:{top})(?:\.\w+)*) import \(?([\w, ]+)")
    started = re.compile(rf"""["']-m["'],\s*["']({top})["']""")
    for path, text in texts.items():
        names = set(dotted.findall(text))
        names |= {f"{package}.__main__" for package in started.findall(text)}
        for base, imported in from_import.findall(text):
            firsts = [part.split()[0] for part in imported.split(",") if part.split()]
            names |= {base} | {f"{base}.{first}" for first in firsts}
        for name in names:
            parts = name.split(".")
            for end in range(1, len(parts) + 1):
                target = modules.get(".".join(parts[:end]))
                if target is not None and target != path:
                    importers[target].add(path)


def _imported_helpers(importers, start: set[str]) -> set[str]:
    """*start* and the test helpers it imports, directly or not."""
    found = set(start)
    while True:
        more = {t for t, by in importers.items() if _is_helper(t) and by & found} - found
        if not more:
            return found
        found |= more


def _fixtures_using(conftest: str, helpers: set[str]) -> set[str]:
    """The conftest functions that import one of *helpers*, and those that take
    one of them as a parameter."""
    if not helpers:
        return set()
    stems = "|".join(re.escape(posixpath.basename(p)[: -len(".py")]) for p in helpers)
    imports = re.compile(rf"(?:from|import) +(?:tests\.)?(?:{stems})(?!\w)")
    functions = _FUNCTION.findall(conftest)
    found = {name for name, _, body in functions if imports.search(body)}
    while found:
        more = {name for name, params, _ in functions if _words(found).search(params)} - found
        if not more:
            break
        found |= more
    return found


def _installer_tests(texts, importers) -> tuple[set[str], set[str]]:
    """``(test files, helpers)`` that install or copy a release: they build the
    installer's path, import a helper that does, or use a fixture that conftest
    defines with one."""
    naming = {p for p, t in texts.items() if p.startswith("tests/") and _INSTALLER_BUILT.search(t)}
    helpers = _imported_helpers(importers, {p for p in naming if _is_helper(p)})
    users, pending = set(helpers), list(helpers)
    while pending:
        for importer in importers.get(pending.pop(), ()):
            if importer not in users and importer != CONFTEST:
                users.add(importer)
                pending.append(importer)
    fixtures = _fixtures_using(texts.get(CONFTEST, ""), helpers)
    if fixtures:
        users |= {p for p, text in texts.items() if _words(fixtures).search(text)}
    tests = {p for p in users | naming if _is_test_file(p)}
    return tests, {p for p in users if _is_helper(p)}


def _walk(importers, start: set[str], left_out: set[str]) -> tuple[set[str], bool]:
    """The nearest tests over *start*, and whether conftest is on the way. A
    helper is passed through within a step; steps go on until a test that is not
    in *left_out* appears."""
    seen, level = set(start), set(start)
    through_conftest = False
    while level:
        near: set[str] = set()
        pending = list(level)
        while pending:
            for importer in importers.get(pending.pop(), ()):
                if importer in seen:
                    continue
                seen.add(importer)
                if importer == CONFTEST:
                    through_conftest = True
                elif _is_helper(importer):
                    pending.append(importer)
                else:
                    near.add(importer)
        found = {p for p in near if _is_test_file(p)} - left_out
        if found:
            return found, through_conftest
        level = near
    return set(), through_conftest


def select(paths: list[str], read, changes: dict[str, str]) -> Selection:
    """The tests for *changes* (path to git status letter) in the tree that has
    *paths*; *read* gives the text of a path."""
    tests = sorted(p for p in paths if _is_test_file(p))

    def everything(reason: str) -> Selection:
        return Selection(tuple(tests), len(tests), everything=reason)

    for path, status in sorted(changes.items()):
        if path in EVERYTHING_PATHS:
            return everything(f"{path}: changes what any test or this selection means")
        if status == "D" and path.startswith(("src/", "tests/")):
            return everything(f"{path}: deleted or renamed")
    texts, importers, unparsed = _read_tree(paths, read)
    if unparsed:
        return everything(f"{unparsed[0]}: not valid Python")

    checks = tree_checks(texts)
    installers, install_helpers = _installer_tests(texts, importers)

    def of_the_installer(path: str) -> bool:
        return path in INSTALLER_PATHS or path.startswith(INSTALLER_DIRS) or path in install_helpers

    installer_changed = any(map(of_the_installer, changes))
    left_out = set() if installer_changed else installers
    used_by_conftest = {p for p in texts if _is_helper(p) and CONFTEST in importers.get(p, ())}
    conftest_helpers = _imported_helpers(importers, used_by_conftest)
    taken: set[str] = set()

    for path in sorted(changes):
        named = _words([posixpath.basename(path)])
        if _is_documentation(path):
            # Only a test reads documentation to test it.
            taken |= {p for p in tests if named.search(texts[p])}
            continue
        if path.endswith(".py"):
            if not path.startswith(("src/", "tests/")) or path not in texts:
                return everything(f"{path}: Python that no rule covers")
            if _is_test_file(path):
                taken.add(path)
                taken |= _walk(importers, {path}, left_out)[0]
                continue
            if path in conftest_helpers and path not in install_helpers:
                return everything(f"{path}: a helper that conftest.py uses")
            found, through_conftest = _walk(importers, {path}, left_out)
        else:
            naming = {p for p, text in texts.items() if named.search(text)}
            if CONFTEST in naming:
                return everything(f"{path}: named by conftest.py")
            if not naming and path.startswith(".github/"):
                continue  # only the host of the repository reads it
            direct = {p for p in naming if _is_test_file(p)}
            found, through_conftest = _walk(importers, naming - direct, left_out)
            found |= direct - left_out
        # The installer's own files are covered by the installer tests, added below.
        if not found and not (installers and of_the_installer(path)):
            where = " but through conftest.py" if through_conftest else ""
            return everything(f"{path}: no test reaches it{where}")
        taken |= found

    if installer_changed:
        taken |= installers
    taken -= left_out - set(changes) - checks
    files = taken | checks
    if not files:
        return everything("nothing was selected")
    return Selection(
        tuple(sorted(files)),
        len(tests),
        tree_checks=len(checks),
        reached=len(taken - checks),
        installer_left_out=len(left_out - files),
    )


def _git(root: Path, *args: str) -> str:
    argv = ["git", "-C", str(root), *args]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"impacted: git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def _changes(root: Path, base: str) -> dict[str, str]:
    merge_base = _git(root, "merge-base", base, "HEAD").strip()
    fields = _git(root, "diff", "--name-status", "--no-renames", "-z", merge_base).split("\0")
    changes = {path: status[0] for status, path in zip(fields[::2], fields[1::2])}
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    for path in filter(None, untracked.split("\0")):
        changes[path] = "A"
    return changes


def _report(selection: Selection, changed: int) -> list[str]:
    if selection.everything is not None:
        return [f"impacted: all {selection.total} test files, {selection.everything}"]
    lines = [
        f"impacted: {len(selection.files)} of {selection.total} test files "
        f"for {changed} changed files",
        f"  {selection.tree_checks} check the tree, {selection.reached} reach the change",
    ]
    if selection.installer_left_out:
        lines.append(
            f"  {selection.installer_left_out} installer test files left out: "
            "they run in the whole run before the merge"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(description="Select the tests a change touches, and run them.")
    parser.add_argument("--base", required=True, help="revision the change is compared with")
    parser.add_argument("--root", default=".", help="repository root (default: here)")
    args = parser.parse_args(argv[:split])
    command = argv[split + 1 :]

    root = Path(args.root).resolve()
    listed = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0")
    paths = [p for p in listed if p and (root / p).is_file()]
    changes = _changes(root, args.base)
    def read(path: str) -> str:
        return (root / path).read_text(encoding="utf-8", errors="replace")

    try:
        selection = select(paths, read, changes)
    except SyntaxError as exc:
        # The import graph comes from the code under change; it may not load.
        tests = tuple(sorted(p for p in paths if _is_test_file(p)))
        selection = Selection(tests, len(tests), everything=f"{exc.filename}: not valid Python")
    print("\n".join(_report(selection, len(changes))), flush=True)
    if not command:
        print("\n".join(selection.files))
        return 0
    if selection.everything is None:
        command = [*command, *selection.files]
    os.chdir(root)
    os.execvp(command[0], command)


if __name__ == "__main__":
    raise SystemExit(main())
