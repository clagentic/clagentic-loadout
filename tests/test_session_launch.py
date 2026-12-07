"""`loadout-session launch`: the runtime argv, through the real console entry point
(`python -m clagentic_loadout session ...`) with a stub runtime on PATH and a
temporary HOME, so the config root and runtime dir resolve exactly as installed."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.session.verb import EXIT_RUNTIME_NOT_FOUND, main

SRC = str(Path(__file__).resolve().parent.parent / "src")

SECTION = {
    "scratch_root": "/srv/scratch/{role}",
    "pin_same_host": False,
    "hosts": ["api.example.test:443"],
    "credential_paths": ["/etc/example/shared.env"],
    "mcp_servers": ["notes"],
}


def _home(tmp_path: Path, section: dict) -> Path:
    home = tmp_path / "home"
    cfg = home / ".config" / "clagentic" / "loadout"
    cfg.mkdir(parents=True)
    (cfg / "config.yaml").write_text(yaml.safe_dump({"session_profile": section}), encoding="utf-8")
    return home


def _stub(tmp_path: Path, name: str = "stub-runtime") -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / name
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$STUB_OUT"\n', encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bindir


def _run(tmp_path: Path, home: Path, bindir: Path | None, *argv: str):
    path = os.pathsep.join([str(bindir)] if bindir else [str(tmp_path / "empty")])
    env = {
        "HOME": str(home),
        "PATH": path,
        "PYTHONPATH": SRC,
        "STUB_OUT": str(tmp_path / "argv.txt"),
    }
    return subprocess.run(
        [sys.executable, "-m", "clagentic_loadout", "session", *argv],
        capture_output=True,
        text=True,
        env=env,
    )


def test_launch_execs_runtime_with_the_path_layer_write_prints(tmp_path):
    home = _home(tmp_path, {**SECTION, "runtime_command": "stub-runtime"})
    bindir = _stub(tmp_path)

    written = _run(tmp_path, home, bindir, "layer", "--role", "role-a", "--write")
    assert written.returncode == 0, written.stderr
    settings_path = written.stdout.strip()
    assert settings_path == str(home / ".clagentic" / "loadout" / "session" / "role-a.json")
    first = Path(settings_path).read_text(encoding="utf-8")

    launched = _run(tmp_path, home, bindir, "launch", "--role", "role-a", "--", "--resume", "x y")
    assert launched.returncode == 0, launched.stderr
    argv = (tmp_path / "argv.txt").read_text(encoding="utf-8").splitlines()
    assert argv == ["--settings", settings_path, "--resume", "x y"]
    assert Path(settings_path).read_text(encoding="utf-8") == first
    layer = json.loads(first)
    assert layer["permissions"]["additionalDirectories"] == ["/srv/scratch/role-a"]


def test_runtime_flag_overrides_config(tmp_path):
    home = _home(tmp_path, {**SECTION, "runtime_command": "not-installed"})
    bindir = _stub(tmp_path, "flag-runtime")
    result = _run(tmp_path, home, bindir, "launch", "--role", "role-a", "--runtime", "flag-runtime")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "argv.txt").read_text(encoding="utf-8").splitlines()[0] == "--settings"


@pytest.mark.parametrize(
    "section_extra,flag,command,source",
    [
        ({}, [], "claude", "the default"),
        ({"runtime_command": "cfg-runtime"}, [], "cfg-runtime", "session_profile.runtime_command"),
        ({"runtime_command": "cfg-runtime"}, ["--runtime", "flag-runtime"], "flag-runtime", "--runtime"),
    ],
    ids=["default", "config", "flag"],
)
def test_runtime_not_on_path_exits_in_range_naming_command_and_source(
    tmp_path, section_extra, flag, command, source
):
    home = _home(tmp_path, {**SECTION, **section_extra})
    result = _run(tmp_path, home, None, "launch", "--role", "role-a", *flag)
    assert result.returncode == EXIT_RUNTIME_NOT_FOUND
    assert repr(command) in result.stderr
    assert source in result.stderr
    assert not (home / ".clagentic").exists()


def test_launch_without_config_reports_and_starts_nothing(tmp_path, capsys):
    started = []
    rc = main(
        ["launch", "--role", "role-a"],
        config_root=tmp_path / "absent",
        runtime_base=tmp_path / "rt",
        exec_fn=lambda path, argv, env: started.append(argv),
    )
    assert rc == 0
    assert started == []
    assert "config.yaml" in capsys.readouterr().err
    assert not (tmp_path / "rt").exists()


def _channel_run(
    tmp_path,
    monkeypatch,
    args,
    *,
    bins=("cand",),
    env=None,
    update_channel=None,
    data_dir=None,
    bin_mode=0o755,
):
    """Drive main() with a recording exec_fn; returns (rc, calls, home, data dir,
    runtime bin dir). The environment is exactly PATH, HOME, KEEP plus *env*."""
    home = _home(
        tmp_path,
        {**SECTION, "runtime_command": "stub-runtime"},
    )
    if update_channel:
        cfg = home / ".config" / "clagentic" / "loadout" / "config.yaml"
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        data["update"] = {"channel": update_channel}
        cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    runtime_bin = _stub(tmp_path)
    data_dir = data_dir or tmp_path / "data"
    for name in bins:
        bin_dir = data_dir / "channels" / name / "bin"
        bin_dir.mkdir(parents=True)
        binary = bin_dir / "clagentic-loadout"
        binary.write_text("", encoding="utf-8")
        binary.chmod(bin_mode)
    base_env = {"PATH": f"{runtime_bin}{os.pathsep}/usr/bin", "HOME": str(home), "KEEP": "1"}
    base_env.update(env or {})
    monkeypatch.delenv("CLAGENTIC_LOADOUT_HOME", raising=False)
    for key, value in base_env.items():
        monkeypatch.setenv(key, value)
    calls = []
    rc = main(
        ["launch", "--role", "role-a", *[a.replace("DATA", str(data_dir)) for a in args]],
        config_root=home / ".config" / "clagentic" / "loadout",
        runtime_base=home / ".clagentic" / "loadout",
        exec_fn=lambda path, argv, run_env: calls.append((path, argv, run_env)),
    )
    return rc, calls, home, data_dir, runtime_bin


def test_launch_without_channel_passes_environment_unchanged(tmp_path, monkeypatch):
    rc, calls, home, _, runtime_bin = _channel_run(
        tmp_path, monkeypatch, [], update_channel="cand"
    )
    assert rc == 0
    ((path, argv, env),) = calls
    assert path == str(runtime_bin / "stub-runtime")
    assert env == dict(os.environ)
    assert env["PATH"] == f"{runtime_bin}{os.pathsep}/usr/bin"


def test_launch_channel_prepends_bin_dir_to_path_only(tmp_path, monkeypatch):
    rc, calls, home, data_dir, runtime_bin = _channel_run(
        tmp_path, monkeypatch, ["--channel", "cand", "--data-dir", "DATA", "--", "-p", "x"]
    )
    assert rc == 0
    ((path, argv, env),) = calls
    assert path == str(runtime_bin / "stub-runtime")
    assert argv[0] == "stub-runtime" and argv[1] == "--settings" and argv[3:] == ["-p", "x"]
    bin_dir = data_dir / "channels" / "cand" / "bin"
    expected = dict(os.environ)
    expected["PATH"] = f"{bin_dir}{os.pathsep}{runtime_bin}{os.pathsep}/usr/bin"
    assert env == expected


@pytest.mark.parametrize("use_home_env", [True, False], ids=["CLAGENTIC_LOADOUT_HOME", "HOME-default"])
def test_launch_channel_data_dir_resolution(tmp_path, monkeypatch, use_home_env):
    # HOME is tmp_path/home (see _home), so the default data dir is under it.
    default = tmp_path / "home" / ".local" / "share" / "clagentic" / "loadout"
    data_dir = tmp_path / "data" if use_home_env else default
    rc, calls, *_ = _channel_run(
        tmp_path,
        monkeypatch,
        ["--channel", "cand"],
        env={"CLAGENTIC_LOADOUT_HOME": str(data_dir)} if use_home_env else {},
        data_dir=data_dir,
    )
    assert rc == 0
    assert calls[0][2]["PATH"].split(os.pathsep)[0] == str(data_dir / "channels" / "cand" / "bin")


def test_launch_channel_relative_data_dir_puts_an_absolute_bin_dir_on_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc, calls, *_ = _channel_run(
        tmp_path, monkeypatch, ["--channel", "cand", "--data-dir", "data"]
    )
    assert rc == 0
    first = calls[0][2]["PATH"].split(os.pathsep)[0]
    assert os.path.isabs(first)
    assert first == str(tmp_path / "data" / "channels" / "cand" / "bin")


def test_launch_channel_live_changes_nothing(tmp_path, monkeypatch):
    rc, calls, home, _, runtime_bin = _channel_run(tmp_path, monkeypatch, ["--channel", "live"])
    assert rc == 0
    assert calls[0][2]["PATH"] == f"{runtime_bin}{os.pathsep}/usr/bin"


@pytest.mark.parametrize(
    "args,bins,rc_expected,stderr_has,bin_mode",
    [
        (["--channel", "ghost", "--data-dir", "DATA"], ("cand",), 115, "channels/ghost/bin", 0o755),
        (["--channel", "cand", "--data-dir", "DATA"], (), 115, "channels/cand/bin", 0o755),
        (["--channel", "bad/name", "--data-dir", "DATA"], ("cand",), 1, "'bad/name'", 0o755),
        (["--channel", "", "--data-dir", "DATA"], ("cand",), 1, "empty value", 0o755),
        (["--channel", "cand", "--data-dir", "DATA"], ("cand",), 115, "not an executable", 0o644),
    ],
    ids=["missing-dir", "missing-binary", "invalid-name", "empty", "not-executable"],
)
def test_launch_channel_failures_exec_nothing_and_write_nothing(
    tmp_path, monkeypatch, capsys, args, bins, rc_expected, stderr_has, bin_mode
):
    if not bins:
        (tmp_path / "data" / "channels" / "cand" / "bin").mkdir(parents=True)
    rc, calls, home, _, _ = _channel_run(
        tmp_path, monkeypatch, args, bins=bins, bin_mode=bin_mode
    )
    assert rc == rc_expected
    assert calls == []
    assert stderr_has in capsys.readouterr().err
    assert not (home / ".clagentic").exists()


def test_runtime_args_after_separator_are_refused_for_layer(tmp_path, capsys):
    rc = main(["layer", "--role", "role-a", "--", "x"], config_root=tmp_path)
    assert rc == 1
    assert "launch" in capsys.readouterr().err
