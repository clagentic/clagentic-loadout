"""The unsandboxed part of a gate-store verb starts from a cleaned environment:
the restart under isolated Python, the allow-listed environment and fixed search of
its own tools, and git run without the repository's own fsmonitor command.

What this cannot show, and the docs state: a variable that acts before any loadout
code runs (a sitecustomize on PYTHONPATH, LD_PRELOAD) is held back by the runtime's
command matching, measured separately on a real session.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _repo_test_support import git, make_repo

from clagentic_loadout import child_sandbox, isolate
from clagentic_loadout.repo_test import provenance

SRC = str(Path(__file__).resolve().parents[1] / "src")

DROPPED = {
    "LD_PRELOAD": "/x.so",
    "LD_LIBRARY_PATH": "/lib-x",
    "LD_AUDIT": "/a.so",
    "PYTHONPATH": "/p",
    "PYTHONSTARTUP": "/s.py",
    "PYTHONHOME": "/h",
    "BASH_ENV": "/b",
    "ENV": "/e",
    "GIT_DIR": "/g",
    "GIT_SSH_COMMAND": "evil",
}
KEPT = {"HOME": "user-home", "PATH": "/usr/bin", "LANG": "C", "CLAGENTIC_LOADOUT_SPECS_DIR": "/specs"}


def test_clean_environ_drops_the_loader_python_git_and_shell_startup_classes() -> None:
    cleaned = isolate.clean_environ({**DROPPED, **KEPT})
    assert cleaned == KEPT


@pytest.mark.parametrize("poison", sorted(DROPPED))
def test_the_tool_environment_is_an_allow_list_with_a_fixed_path(
    monkeypatch: pytest.MonkeyPatch, poison: str
) -> None:
    monkeypatch.setenv(poison, DROPPED[poison])
    monkeypatch.setenv("PATH", "/caller/evil")
    env = child_sandbox.tool_env()
    assert poison not in env
    assert env["PATH"] == os.pathsep.join(child_sandbox.TOOL_SEARCH_DIRS)
    assert set(env) <= {"HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "TMPDIR", "USER", "PATH"}


def test_tools_are_resolved_from_the_fixed_search_never_the_callers_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent))
    assert child_sandbox.resolve_tool("git") != str(fake)
    assert child_sandbox.resolve_tool("no-such-tool-anywhere") is None


def test_the_sandbox_launcher_gets_the_tool_environment_and_the_child_gets_the_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LD_PRELOAD", "/x.so")
    monkeypatch.setenv("PYTHONPATH", "/p")
    out = child_sandbox.OutputDir.create()
    try:
        argv = child_sandbox.sandboxed_argv(["true"], cwd=out.path, out=out, network=False)
    finally:
        out.remove()
    launcher = child_sandbox.launcher_env(argv)
    assert launcher is not None and "LD_PRELOAD" not in launcher and "PYTHONPATH" not in launcher
    assert child_sandbox.launcher_env(["true"]) is None
    assert argv[argv.index("--clearenv") + 1 :].count("--setenv") >= 1
    assert ["--setenv", "PYTHONPATH", "/p"] == argv[argv.index("PYTHONPATH") - 1 : argv.index("PYTHONPATH") + 2]


def test_git_for_provenance_does_not_run_the_repositorys_fsmonitor_command(tmp_path: Path) -> None:
    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\necho ran > {marker}\nprintf '\\0'\n")
    hook.chmod(0o755)
    repo = make_repo(tmp_path / "repo")
    git(repo, "config", "core.fsmonitor", str(hook))
    git(repo, "status", "--porcelain")
    assert marker.exists(), "the control did not show the vector: plain git status ran no fsmonitor"
    marker.unlink()

    recorded = provenance.collect(repo)

    assert recorded["dirty"] is False and not marker.exists()


def test_a_console_entry_restarts_as_isolated_python_from_a_cleaned_environment(tmp_path: Path) -> None:
    entry = tmp_path / "clagentic-loadout"
    entry.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"sys.path.insert(0, {SRC!r})\n"
        "from clagentic_loadout.isolate import reexec_isolated\n"
        "reexec_isolated()\n"
        "print(json.dumps({'isolated': sys.flags.isolated, 'home': os.environ.get('HOME'),"
        " 'left': sorted(k for k in os.environ if k.startswith(('LD_', 'PYTHON', 'GIT_')) or k in ('BASH_ENV', 'ENV'))}))\n"
    )
    entry.chmod(0o755)
    poisoned = {**DROPPED, "PYTHONPATH": str(tmp_path), "HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    # Not set here: LD_PRELOAD (a real library is measured on a real session) and
    # PYTHONHOME (a wrong value stops the first interpreter before any code runs).
    poisoned.pop("LD_PRELOAD")
    poisoned.pop("PYTHONHOME")

    done = subprocess.run([str(entry)], env=poisoned, capture_output=True, text=True, check=True)

    assert json.loads(done.stdout) == {"isolated": 1, "home": str(tmp_path), "left": []}


def test_a_process_not_started_as_a_gate_verb_entry_is_not_restarted() -> None:
    assert isolate.reexec_isolated(["python3", "-m", "pytest"]) is None
