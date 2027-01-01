"""The install-completeness check (clagentic_loadout._install_check).

Unit rows run the check against a synthetic installed distribution built under
tmp_path, so the declared-dependency list is read from real distribution
metadata. The entry point rows go through the umbrella main(); the rows that run
the installed binary against a real release are in test_install_atomic_venv.py.

The last table is the installer's ``--help`` check of the console scripts,
driven through the shell function of scripts/install.sh that calls it.
"""

from __future__ import annotations

import importlib.metadata as metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _install_support import CHECKOUT, installer_functions

from clagentic_loadout import _install_check
from clagentic_loadout.cli import EXIT_UMBRELLA_USAGE, main as umbrella_main

#: id, Requires-Dist lines, dependency module source (None: dist not installed),
#: own-module source, expected ok, fragments the failures must contain.
_ROWS = [
    ("complete", ["synthdep>=1"], "VALUE = 1\n", "VALUE = 1\n", True, []),
    ("dist-missing", ["synthdep>=1"], None, "VALUE = 1\n", False, ["synthdep", "not installed"]),
    (
        "dependency-import-error",
        ["synthdep>=1"],
        "raise ImportError('boom from synthdep')\n",
        "VALUE = 1\n",
        False,
        ["synthdep", "boom from synthdep"],
    ),
    (
        "marker-does-not-apply",
        ['synthdep>=1; python_version < "3.0"'],
        None,
        "VALUE = 1\n",
        True,
        [],
    ),
    ("extra-is-not-required", ['synthdep>=1; extra == "dev"'], None, "VALUE = 1\n", True, []),
    (
        "own-module-import-error",
        ["synthdep>=1"],
        "VALUE = 1\n",
        "import not_a_real_module_xyz\n",
        False,
        ["synthpkg.broken", "not_a_real_module_xyz"],
    ),
    (
        "subpackage-import-raises-non-import-error",
        ["synthdep>=1"],
        "VALUE = 1\n",
        "raise ValueError('bad subpackage value')\n",
        False,
        ["synthpkg.broken", "ValueError", "bad subpackage value"],
    ),
]


def _dist_info(root: Path, name: str, version: str, requires: list[str], top: str) -> None:
    info = root / f"{name}-{version}.dist-info"
    info.mkdir()
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines += [f"Requires-Dist: {req}" for req in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n")
    (info / "top_level.txt").write_text(top + "\n")


def _build(root: Path, requires: list[str], dep_source: str | None, own_source: str) -> None:
    pkg = root / "synthpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "broken").mkdir()
    (pkg / "broken" / "__init__.py").write_text(own_source)
    _dist_info(root, "synthpkg", "1.0", requires, "synthpkg")
    if dep_source is not None:
        (root / "synthdep.py").write_text(dep_source)
        _dist_info(root, "synthdep", "2.0", [], "synthdep")


@pytest.fixture
def synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def build(requires, dep_source, own_source) -> None:
        _build(tmp_path, requires, dep_source, own_source)
        monkeypatch.syspath_prepend(str(tmp_path))
        sys.modules.pop("synthpkg", None)

    yield build
    for name in [n for n in sys.modules if n.startswith(("synthpkg", "synthdep"))]:
        del sys.modules[name]


@pytest.mark.parametrize(
    "requires,dep_source,own_source,expect_ok,fragments",
    [row[1:] for row in _ROWS],
    ids=[row[0] for row in _ROWS],
)
def test_check_install_reports_each_failure_by_name(
    synthetic, requires, dep_source, own_source, expect_ok, fragments
) -> None:
    synthetic(requires, dep_source, own_source)

    result = _install_check.check_install("synthpkg", validator_probe=False)

    assert result.ok is expect_ok, result.failures
    joined = "\n".join(result.failures)
    for fragment in fragments:
        assert fragment in joined


def test_declared_dependencies_come_from_distribution_metadata(synthetic) -> None:
    synthetic(["synthdep>=1", "synthother>=3"], "VALUE = 1\n", "VALUE = 1\n")

    result = _install_check.check_install("synthpkg", validator_probe=False)

    assert [dep.distribution for dep in result.dependencies] == ["synthdep", "synthother"]
    assert [dep.ok for dep in result.dependencies] == [True, False]
    assert result.dependencies[0].installed_version == "2.0"
    assert result.dependencies[0].modules == ["synthdep"]


def test_validator_probe_names_a_missing_validator_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "jsonschema", None)

    result = _install_check.check_install("clagentic_loadout")

    assert any("_get_validator_classes" in f and "jsonschema" in f for f in result.failures)


def test_entry_point_incomplete_install_exits_with_its_own_code_and_names_cause(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def no_metadata(_name: str):
        raise metadata.PackageNotFoundError("clagentic_loadout")

    monkeypatch.setattr(_install_check.metadata, "requires", no_metadata)

    rc = umbrella_main(["--check-install"])

    assert rc == _install_check.EXIT_INSTALL_INCOMPLETE
    assert rc not in (0, EXIT_UMBRELLA_USAGE)
    assert "no installed distribution metadata for clagentic_loadout" in capsys.readouterr().out


def test_entry_point_json_is_one_object(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(_install_check.metadata, "requires", lambda _name: [])

    rc = umbrella_main(["--check-install", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["package"] == "clagentic_loadout"
    assert payload["ok"] is (rc == 0)
    assert set(payload) == {"ok", "package", "dependencies", "modules_checked", "failures"}


def test_entry_point_rejects_unknown_option(capsys) -> None:
    rc = umbrella_main(["--check-install", "--bogus"])

    assert rc == EXIT_UMBRELLA_USAGE
    assert "--bogus" in capsys.readouterr().err


_PY = f"#!{sys.executable}\n"
_MARK = "import json, sys\n"

#: id, script bodies in the order they are checked (each with its first line),
#: whether every one of them answered.
_HELP_ROWS = [
    ("all-answer", [
        _PY + "import sys\nif __name__ == '__main__':\n    sys.exit(sys.argv[1:] != ['--help'])\n",
        _PY + "print('usage')\n",
        "#!/bin/sh\nexit 0\n",
    ], True),
    ("exit-code", [_PY + "raise SystemExit(3)\n"], False),
    ("raises", [_PY + "raise ValueError('boom')\n"], False),
    ("import-fails", [_PY + "import not_a_real_module_xyz\n"], False),
    ("prints-then-fails-late", [_PY + "import time\nprint('usage', flush=True)\ntime.sleep(1)\nraise SystemExit(1)\n"], False),
    ("another-interpreter-fails", ["#!/bin/sh\nexit 1\n"], False),
    ("a-script-cannot-change-the-next", [
        _PY + _MARK + "json.left_behind = 1\n",
        _PY + _MARK + "sys.exit(hasattr(json, 'left_behind'))\n",
    ], True),
]


@pytest.mark.parametrize(
    "bodies,answered", [row[1:] for row in _HELP_ROWS], ids=[row[0] for row in _HELP_ROWS]
)
def test_help_of_every_script_with_one_load(tmp_path: Path, bodies: list[str], answered: bool) -> None:
    scripts = []
    for number, body in enumerate(bodies):
        script = tmp_path / f"script-{number}"
        script.write_text(body)
        script.chmod(0o755)
        scripts.append(str(script))

    done = subprocess.run(
        ["/bin/sh", "-c", installer_functions("_scripts_answer_help") + '\n_scripts_answer_help "$@"',
         "sh", sys.executable, *scripts],
        env={**os.environ, "PYTHONPATH": str(CHECKOUT / "src")},
    )

    assert done.returncode == (0 if answered else 1)
