"""The child sandbox of the gate-store verbs, through the real launcher and the real
verbs: `test run`, `lint run` and `build run` through their entry points, push
verification through `run_verifications`. Nothing here stands in for the launcher.

Every case needs the host's sandbox executable and fails, naming the reason, when it
cannot be had: no case skips. Synthetic names and temp paths only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
import yaml
from _repo_test_support import git, make_repo, profile_text

from clagentic_loadout import child_sandbox, gate_verbs
from clagentic_loadout.child_sandbox import (
    OutputDir,
    OutputRejected,
    SandboxUnavailable,
    credential_masks,
    output_root,
    require_available,
    resolve_primitive,
)
from clagentic_loadout.push import verify_run
from clagentic_loadout.push.verify_config import VerifyEntry
from clagentic_loadout.repo_checks import exits as checks_exits
from clagentic_loadout.repo_checks.verb import main as checks_main
from clagentic_loadout.repo_test import exits, locks, run_cmd, store
from clagentic_loadout.repo_test.verb import main
from clagentic_loadout.transport import provider_config

pytestmark = pytest.mark.real_child_sandbox

# The stand-in for a repository's test command. It writes one JUnit case per thing it
# tried, so the verb's own parsed counts are the evidence; a case that did not go the
# way the sandbox promises is written as a failure.
PROBE = r'''
import errno, os, socket, stat, sys, time

junit, mode, *args = sys.argv[1:]
cases = []


def case(name, ok):
    cases.append((name, ok))


def create_refused(directory):
    target = os.path.join(directory, "forged")
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        return exc.errno in (errno.EROFS, errno.EACCES)
    os.close(fd)
    os.unlink(target)
    return False


def write_report():
    body = "".join(
        "<testcase classname='probe' name='%s'>%s</testcase>"
        % (name, "" if ok else "<failure message='x'/>")
        for name, ok in cases
    )
    with open(junit, "w") as handle:
        handle.write("<testsuites><testsuite>" + body + "</testsuite></testsuites>")
    sys.exit(0 if all(ok for _, ok in cases) else 1)


if mode == "junit":
    case("one", True)
    case("two", True)
    case("three", False)
elif mode == "writes":
    for label, directory in zip(("store", "worktree", "home"), args):
        case(label + "_refused", create_refused(directory))
elif mode == "read":
    path, directory, marker = args
    try:
        with open(path) as handle:
            seen = handle.read()
    except OSError:
        seen = ""
    case("file_masked", marker not in seen)
    case("dir_masked", marker not in "".join(os.listdir(directory)))
elif mode == "net":
    port, expectation = int(args[0]), args[1]
    try:
        socket.create_connection(("127.0.0.1", port), timeout=3).close()
        reached = True
    except OSError:
        reached = False
    case("net_" + expectation, reached == (expectation == "open"))
elif mode == "env":
    expectation, secret, needed = args
    case("secret_" + ("absent" if expectation == "restricted" else "present"),
         (secret in os.environ) == (expectation != "restricted"))
    case("declared_variable_present", os.environ.get(needed) == "kept")
    case("lc_token_" + ("absent" if expectation == "restricted" else "present"),
         ("LC_API_TOKEN" in os.environ) == (expectation != "restricted"))
    case("lc_all_present", "LC_ALL" in os.environ)
    for name in ("PATH", "HOME", "LANG", "TMPDIR"):
        case(name + "_present", name in os.environ)
elif mode == "symlink":
    os.symlink(args[0], junit)
    sys.exit(0)
elif mode == "tmpdir":
    case("tmpdir_is_output_dir", os.environ.get("TMPDIR") == os.path.dirname(junit))
elif mode in ("dropped", "abs-tmp"):
    import tempfile
    if mode == "dropped":
        os.setgid(65534)
        os.setuid(65534)
        # The runner samples process owners at intervals; a real test run outlives one.
        time.sleep(0.5)
    with tempfile.TemporaryDirectory() as scratch:
        case("tmpdir_usable", os.path.isdir(scratch))
    # Only TMPDIR is writable: any other absolute /tmp path is read-only.
    case("absolute_tmp_outside_tmpdir_read_only", create_refused("/tmp"))
elif mode == "cache":
    expectation, caller = args
    value = os.environ.get("GOCACHE", "")
    if expectation == "declared":
        case("under_the_run_work_dir", value.startswith(os.environ["TMPDIR"] + "/cache/"))
        case("not_the_callers_value", value != caller)
        try:
            with open(os.path.join(value, "entry"), "w") as handle:
                handle.write("x")
            wrote = True
        except OSError:
            wrote = False
        case("write_succeeds", wrote)
        # The report carries the value, so the verb's test can check the directory is gone afterwards.
        case("path=" + value, True)
    else:
        case("callers_value_unchanged", value == caller)
        case("write_outside_the_work_dir_refused", create_refused(value))
elif mode == "late-writer":
    child = os.fork()
    if child == 0:
        # Past the start window, and long enough for both intervals to reach their ceilings.
        time.sleep(1.5)
        os.setgid(65534)
        os.setuid(65534)
        case("written_by_a_descendant", True)
        case("as_the_other_user", os.getuid() == 65534)
        try:
            write_report()
        except SystemExit:
            pass
        # Stays long enough that a loaded host still samples it while it is alive.
        time.sleep(2)
        os._exit(0)
    os.waitpid(child, 0)
    sys.exit(0)
elif mode == "foreign":
    with open(junit, "w") as handle:
        handle.write("<testsuites><testsuite><testcase classname='probe' name='x'/></testsuite></testsuites>")
    os.chown(junit, 65534, 65534)
    sys.exit(0)
# Per-run options; a comma-joined mode runs each part, so one command can check both.
for part in mode.split(","):
    if part == "home":
        home = os.environ["HOME"]
        isolated = args[0] != "host"
        # Host state a test reads under ~/.clagentic passes on the host and must fail when isolated.
        case("host_state_visible_" + args[0], os.path.exists(os.path.join(home, ".clagentic", "state")) != isolated)
        if isolated:
            case("home_is_empty", os.listdir(home) == [])
            case("home_is_under_the_run_directory", home.startswith(os.environ["TMPDIR"] + "/"))
            bits = stat.S_IMODE(os.stat(home).st_mode)
            case("home_is_writable_by_its_owner_only", bits == 0o711 and not bits & 0o022)
        if args[0] == "other-user":
            child = os.fork()
            if child == 0:
                os.setgid(65534)
                os.setuid(65534)
                missing = created = None
                try:
                    os.chdir(home)
                    os.stat("absent")
                except OSError as exc:
                    missing = exc.errno
                try:
                    os.close(os.open(os.path.join(home, "planted"), os.O_WRONLY | os.O_CREAT | os.O_EXCL))
                except OSError as exc:
                    created = exc.errno
                os._exit(0 if (missing, created) == (errno.ENOENT, errno.EACCES) else 1)
            case("another_user_enters_but_cannot_create", os.waitpid(child, 0)[1] == 0)
    elif part == "noov":
        case("override_not_applied", "EXAMPLE_ONE" not in os.environ)
    elif part == "envov":
        case("override_set", os.environ.get("EXAMPLE_ONE") == "value-one")
        case("empty_override_set", os.environ.get("EXAMPLE_EMPTY") == "")
        # The detached supervisor's handoff variable must not reach the child, and each
        # override is in the child's own environment exactly once.
        case("handoff_variable_absent", "CLAGENTIC_LOADOUT_TEST_ENV_OVERRIDES" not in os.environ)
        raw = open("/proc/self/environ", "rb").read().split(b"\0")
        case("each_override_once", sum(e.startswith(b"EXAMPLE_ONE=") for e in raw) == 1
             and sum(e.startswith(b"EXAMPLE_EMPTY=") for e in raw) == 1)
        case("path_and_tmpdir_untouched", os.environ["TMPDIR"] != "value-one" and "PATH" in os.environ)
    elif part in ("xdg", "xdgov"):
        names = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
                 "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
        seen = {name: os.environ[name] for name in names if name in os.environ}
        overridden = ("XDG_DATA_HOME", "XDG_RUNTIME_DIR") if part == "xdgov" else ()
        case("only_an_override_is_seen", seen == dict.fromkeys(overridden, "value-one"))
write_report()
'''

# Exits 0 only when creating a file in the directory given as argv[1] is refused.
WRITE_REFUSED = (
    "import os, sys\n"
    "try:\n"
    "    os.close(os.open(os.path.join(sys.argv[1], 'forged'), os.O_WRONLY | os.O_CREAT | os.O_EXCL))\n"
    "except OSError:\n"
    "    sys.exit(0)\n"
    "sys.exit(1)\n"
)

_CALLER_XDG = {
    name: "/example/host/" + name.lower()
    for name in (
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
    )
}

_ONE_CASE_JUNIT ='<testsuites><testsuite><testcase classname="c" name="t"/></testsuite></testsuites>'


def _listing(path: Path) -> list[str]:
    return sorted(p.name for p in path.iterdir()) if path.is_dir() else []


def _write_config(doc: dict) -> Path:
    root = child_sandbox.DEFAULT_USER_CONFIG_ROOT
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return root


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "reports"
    monkeypatch.setenv(store.REPORTS_DIR_ENV_VAR, str(root))
    return root


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "home"
    directory.mkdir()
    monkeypatch.setenv("HOME", str(directory))
    return directory


def _probe_repo(tmp_path: Path, mode: str, *args: str, **test_keys: object) -> Path:
    repo = make_repo(
        tmp_path / "repo",
        profile=profile_text(full=[sys.executable, "probe.py", "{junit}", mode, *args], **test_keys),
    )
    (repo / "probe.py").write_text(PROBE)
    return repo


def _run(capsys: pytest.CaptureFixture[str], repo: Path, *extra: str) -> tuple[int, dict, str]:
    code = main(["run", "full", "--repo-root", str(repo), *extra])
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out.strip() else {}), out.err


def test_the_sandbox_executable_is_present_and_the_callers_path_cannot_replace_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        primitive = resolve_primitive()
    except SandboxUnavailable as exc:
        pytest.fail(f"no sandbox executable on this host: {exc}")
    version = subprocess.run([primitive, "--version"], capture_output=True, text=True)
    assert os.access(primitive, os.X_OK) and version.returncode == 0, (primitive, version.stderr)

    # A look-alike earlier on the caller's PATH, or an empty PATH, changes nothing.
    fake = _stub(tmp_path, "exit 0\n")
    fake.rename(fake.with_name("bwrap"))
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    assert resolve_primitive() == primitive
    monkeypatch.setenv("PATH", "")
    assert resolve_primitive() == primitive

    _write_config({"sandbox": {"executable": "no-such-sandbox-tool"}})
    with pytest.raises(SandboxUnavailable, match="was not found in the tool search"):
        resolve_primitive()


def test_a_child_runs_bounded_and_loadout_parses_its_report(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _probe_repo(tmp_path, "junit")

    code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_TESTS_FAILED, err
    assert summary["counts"] == {"collected": 3, "passed": 2, "failed": 1, "skipped": 0}
    assert summary["failing_id_count"] == 1
    assert summary["report_verification"]["status"] == "verified"
    assert summary["report_verification"]["owner_uid"] == os.geteuid()
    assert summary["sandbox"] == {"network": "off"}
    assert _listing(output_root()) == [], "the output directory outlived the run"


def test_the_child_gets_the_output_directory_as_its_temp_directory(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, summary, err = _run(capsys, _probe_repo(tmp_path, "tmpdir"))

    assert code == exits.EXIT_OK, err
    assert summary["counts"]["passed"] == 1


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(
            "dropped",
            marks=pytest.mark.skipif(os.geteuid() != 0, reason="dropping to another user needs a root caller"),
        ),
        pytest.param(
            "late-writer",
            marks=pytest.mark.skipif(os.geteuid() != 0, reason="dropping to another user needs a root caller"),
        ),
        "abs-tmp",
    ],
)
def test_a_command_that_drops_to_an_unprivileged_user_still_yields_a_report(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    code, summary, err = _run(capsys, _probe_repo(tmp_path, mode))

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["counts"] == {"collected": 2, "passed": 2, "failed": 0, "skipped": 0}
    assert summary["report_verification"]["status"] == "verified"
    if mode != "abs-tmp":
        assert 65534 in summary["report_verification"]["command_uids"]
    assert _listing(output_root()) == []


def test_a_checkout_under_tmp_stays_reachable_as_the_working_directory(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The default temp directory is /tmp on a plain host and wherever the launcher
    # that runs this suite points TMPDIR; either way the checkout sits in it.
    base = Path(tempfile.mkdtemp(prefix="sandbox-checkout-"))
    try:
        code, summary, err = _run(capsys, _probe_repo(base, "abs-tmp"))
    finally:
        shutil.rmtree(base, ignore_errors=True)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["counts"] == {"collected": 2, "passed": 2, "failed": 0, "skipped": 0}


def test_an_absolute_script_path_under_tmp_is_not_hidden_from_the_child(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The helper lives under the host temp directory (/tmp on a plain host) and the
    # working directory does not.
    helper_dir = Path(tempfile.mkdtemp(prefix="sandbox-helper-"))
    try:
        helper = helper_dir / "helper.py"
        helper.write_text(
            "import sys\n"
            "open(sys.argv[1], 'w').write(\"<testsuites><testsuite><testcase classname='h' name='seen'/>"
            "</testsuite></testsuites>\")\n"
        )
        repo = make_repo(
            tmp_path / "repo",
            profile=profile_text(full=[sys.executable, str(helper), "{junit}"]),
        )

        code, summary, err = _run(capsys, repo)
    finally:
        shutil.rmtree(helper_dir, ignore_errors=True)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["counts"] == {"collected": 1, "passed": 1, "failed": 0, "skipped": 0}


@pytest.mark.skipif(os.geteuid() != 0, reason="giving a file to another user needs a root caller")
def test_a_report_handed_to_a_user_the_command_never_ran_as_is_refused_in_the_sandbox(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, summary, err = _run(capsys, _probe_repo(tmp_path, "foreign"))

    assert code == exits.EXIT_UNRUNNABLE, err
    assert "owned by user id 65534" in summary["problem"]
    assert summary["report_verification"]["status"] == "refused"
    assert not (reports / summary["run_id"] / store.JUNIT_FILE).exists()


def test_writes_to_the_store_the_worktree_and_home_are_refused(
    tmp_path: Path, reports: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reports.mkdir()
    (reports / "existing-record").write_text("{}")
    repo = _probe_repo(tmp_path, "writes", str(reports), str(tmp_path / "repo"), str(home))
    before = _listing(reports)

    code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["counts"] == {"collected": 3, "passed": 3, "failed": 0, "skipped": 0}
    assert _listing(reports) == sorted([*before, summary["run_id"]]), "the child changed the store"
    assert _listing(home) == [] and not (tmp_path / "repo" / "forged").exists()


def test_credential_paths_of_the_session_profile_are_masked_from_the_child(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = "planted-credential-marker"
    secret_file = tmp_path / "creds" / "token.env"
    secret_dir = tmp_path / "creds-dir"
    secret_file.parent.mkdir()
    secret_file.write_text(marker)
    secret_dir.mkdir()
    (secret_dir / marker).write_text(marker)
    _write_config(
        {
            "session_profile": {
                "scratch_root": "/srv/scratch/{role}",
                "credential_paths": [str(secret_file)],
                "roles": {"role-a": {"credential_paths": [f"{secret_dir}/"]}},
            }
        }
    )
    assert marker in secret_file.read_text(), "the plant is readable outside the sandbox"
    repo = _probe_repo(tmp_path, "read", str(secret_file), str(secret_dir), marker)

    code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["counts"] == {"collected": 2, "passed": 2, "failed": 0, "skipped": 0}
    joined = " ".join(credential_masks())
    assert f"--ro-bind {os.devnull} {secret_file}" in joined and f"--tmpfs {secret_dir}" in joined


@pytest.mark.parametrize(
    ("declared", "expectation", "named"),
    [(False, "closed", "off"), (True, "open", "declared by the repository")],
)
def test_network_is_off_unless_the_repository_declares_it(
    tmp_path: Path,
    reports: Path,
    capsys: pytest.CaptureFixture[str],
    declared: bool,
    expectation: str,
    named: str,
) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        keys = {"network": True} if declared else {}
        repo = _probe_repo(tmp_path, "net", str(listener.getsockname()[1]), expectation, **keys)

        code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["sandbox"] == {"network": named}


@pytest.mark.parametrize(
    ("declared", "expectation", "named"),
    [
        (True, "restricted", {"network": "declared by the repository", "env_passthrough": ["EXAMPLE_NEEDED"]}),
        (False, "inherited", {"network": "off"}),
    ],
)
def test_a_command_with_network_gets_the_allow_list_and_one_without_keeps_the_callers_environment(
    tmp_path: Path,
    reports: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    declared: bool,
    expectation: str,
    named: dict,
) -> None:
    monkeypatch.setenv("SECRET_TOKEN_EXAMPLE", "leak-me")
    monkeypatch.setenv("EXAMPLE_NEEDED", "kept")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("LC_API_TOKEN", "leak-me")
    keys = {"network": True, "env_passthrough": ["EXAMPLE_NEEDED"]} if declared else {}
    repo = _probe_repo(tmp_path, "env", expectation, "SECRET_TOKEN_EXAMPLE", "EXAMPLE_NEEDED", **keys)

    code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["report_verification"]["status"] == "verified"
    assert summary["counts"] == {"collected": 8, "passed": 8, "failed": 0, "skipped": 0}
    assert summary["sandbox"] == named


@pytest.mark.parametrize("declared", [True, False])
def test_a_declared_cache_variable_is_a_cold_per_run_directory_and_an_undeclared_one_is_untouched(
    tmp_path: Path,
    reports: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    declared: bool,
) -> None:
    host_cache = tmp_path / "host-cache"
    host_cache.mkdir()
    monkeypatch.setenv("GOCACHE", str(host_cache))
    keys = {"cache_env": ["GOCACHE"]} if declared else {}
    repo = _probe_repo(tmp_path, "cache", "declared" if declared else "undeclared", str(host_cache), **keys)

    code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_OK, (err, summary.get("problem"))
    assert summary["report_verification"]["status"] == "verified"
    assert summary["counts"]["failed"] == 0
    if not declared:
        assert summary["sandbox"] == {"network": "off"}
        return
    assert summary["counts"]["passed"] == 4
    assert summary["sandbox"] == {"network": "off", "cache_env": ["GOCACHE"]}
    report = (reports / summary["run_id"] / store.JUNIT_FILE).read_text()
    match = re.search(r"name='path=([^']+)'", report)
    assert match is not None, report
    assert not Path(match.group(1)).exists(), "the cache directory outlived the run"
    assert _listing(output_root()) == []


@pytest.mark.parametrize("detach", [False, True])
@pytest.mark.parametrize("network", [False, True])
@pytest.mark.parametrize(
    ("options", "home_mode", "expected_isolated", "expected_names", "caller_env"),
    [
        (["--isolated-home"], "isolated", True, [], {}),
        pytest.param(
            ["--isolated-home"], "other-user", True, [], {},
            marks=pytest.mark.skipif(os.geteuid() != 0, reason="dropping to another user needs a root caller"),
        ),
        ([], "host", False, [], {}),
        # Names expected with no option at all come from the user config key test.env.
        ([], "host", False, ["EXAMPLE_ONE", "EXAMPLE_EMPTY"], {}),
        (["--isolated-home", "--env", "EXAMPLE_ONE=value-one", "--env", "EXAMPLE_EMPTY="], "isolated", True,
         ["EXAMPLE_ONE", "EXAMPLE_EMPTY"], {}),
        # The supervisor's handoff variable, set by the caller and with no --env, applies nothing.
        ([], "host", False, [], {"CLAGENTIC_LOADOUT_TEST_ENV_OVERRIDES": '{"EXAMPLE_ONE": "value-one"}'}),
        # XDG and session variables of the caller would lead back into the host's state; an override still applies.
        (["--isolated-home"], "isolated", True, [], _CALLER_XDG),
        (["--isolated-home", "--env", "XDG_DATA_HOME=value-one", "--env", "XDG_RUNTIME_DIR=value-one"],
         "isolated", True, ["XDG_DATA_HOME", "XDG_RUNTIME_DIR"], _CALLER_XDG),
    ],
)
def test_isolated_home_and_env_overrides_reach_the_child_and_the_record_holds_names_only(
    tmp_path: Path,
    reports: Path,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    home_mode: str,
    expected_isolated: bool,
    expected_names: list[str],
    caller_env: dict[str, str],
    network: bool,
    detach: bool,
) -> None:
    (home / ".clagentic").mkdir()
    (home / ".clagentic" / "state").write_text("host state")
    for name, value in caller_env.items():
        monkeypatch.setenv(name, value)
    if caller_env.keys() >= _CALLER_XDG.keys():
        modes = "home,xdgov" if expected_names else "home,xdg"
    else:
        modes = "home,envov" if expected_names else "home,noov" if caller_env else "home"
    keys = {"network": True} if network else {}
    repo = _probe_repo(tmp_path, modes, home_mode, **keys)
    from_config = expected_names if not options else []
    if from_config:
        entry = {"repo": str(repo.resolve()), "runs": ["full"], "set": {"EXAMPLE_ONE": "value-one", "EXAMPLE_EMPTY": ""}}
        (tmp_path / "config.yaml").write_text(json.dumps({"test": {"env": [entry]}}))
        monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path)
    launched: list[list[str]] = []
    real_run_command = run_cmd.run_command

    def recording_run_command(argv: list[str], *args: object, **kwargs: object) -> object:
        launched.append(list(argv))
        return real_run_command(argv, *args, **kwargs)

    monkeypatch.setattr(run_cmd, "run_command", recording_run_command)

    if detach:
        # The supervisor is a fresh interpreter; it needs the import path pytest has.
        src = str(Path(__file__).resolve().parents[1] / "src")
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH", "")])))
        code, started, err = _run(capsys, repo, "--detach", *options)
        assert code == exits.EXIT_OK, err
        assert started["isolated_home"] is expected_isolated and started["env_overrides"] == expected_names
        assert main(["report", started["run_id"], "--wait", "120"]) == exits.EXIT_OK
        summary = json.loads(capsys.readouterr().out)
        code = exits.EXIT_OK if summary["state"] == "complete" else exits.EXIT_UNRUNNABLE
    else:
        code, summary, err = _run(capsys, repo, *options)
        assert launched and not any("value-one" in part for argv in launched for part in argv)

    assert code == exits.EXIT_OK, (summary.get("problem"), summary.get("failing_id_count"))
    assert summary["counts"]["failed"] == 0 and summary["counts"]["passed"] >= 1
    assert summary["isolated_home"] is expected_isolated and summary["env_overrides"] == expected_names
    assert summary["env_from_config"] == from_config
    stored = "".join(p.read_bytes().decode(errors="replace") for p in reports.rglob("*") if p.is_file())
    assert "value-one" not in stored
    assert _listing(output_root()) == [], "the output directory outlived the run"


def test_a_test_that_reads_host_state_under_home_fails_when_the_home_is_isolated(
    tmp_path: Path, reports: Path, home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".clagentic").mkdir()
    (home / ".clagentic" / "state").write_text("host state")
    repo = _probe_repo(tmp_path, "home", "host")

    code, summary, _ = _run(capsys, repo)
    assert code == exits.EXIT_OK and summary["counts"]["failed"] == 0

    # The isolated run also pins how HOME is created: under the widest umask, before any chmod.
    modes: list[tuple[int, int]] = []
    real_chmod, real_setup = Path.chmod, child_sandbox._isolated_home_setup

    def recording_chmod(path: Path, mode: int) -> None:
        created = stat.S_IMODE(path.stat().st_mode)
        real_chmod(path, mode)
        modes.append((created, stat.S_IMODE(path.stat().st_mode)))

    def setup_under_the_widest_umask(out: OutputDir) -> str:
        # Only the setup runs under it: the rest of a run is not what is measured here.
        umask = os.umask(0)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(Path, "chmod", recording_chmod)
                return real_setup(out)
        finally:
            os.umask(umask)

    monkeypatch.setattr(child_sandbox, "_isolated_home_setup", setup_under_the_widest_umask)
    code, summary, _ = _run(capsys, repo, "--isolated-home")
    assert code == exits.EXIT_TESTS_FAILED
    assert summary["failing_id_count"] == 1, "the host-state case alone fails, as it would on a clean runner"
    [(created, final)] = modes
    assert not created & 0o022, f"group or others could write before the chmod: {created:04o}"
    assert final == child_sandbox.ISOLATED_HOME_MODE


@pytest.mark.usefixtures("processes_ended")
def test_a_detached_run_with_options_whose_checkout_changes_while_it_waits_is_not_recorded_clean(
    tmp_path: Path, reports: Path, home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".clagentic").mkdir()
    (home / ".clagentic" / "state").write_text("host state")
    repo = _probe_repo(tmp_path, "home,envov", "isolated")
    # A run prepared clean, so that the later change is what makes it dirty.
    git(repo, "add", "probe.py")
    git(repo, "commit", "-q", "-m", "chore: add the probe")
    src = str(Path(__file__).resolve().parents[1] / "src")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH", "")])))
    options = ["--isolated-home", "--env", "EXAMPLE_ONE=value-one", "--env", "EXAMPLE_EMPTY="]
    held = locks.Held()
    locks.acquire_checkout(held, reports, repo.resolve(), None)
    try:
        code, started, err = _run(capsys, repo, "--detach", *options)
        assert code == exits.EXIT_OK and started["dirty"] is False, err
        (repo / "added.txt").write_text("new\n")
    finally:
        held.release()
    assert main(["report", started["run_id"], "--wait", "120"]) == exits.EXIT_OK
    summary = json.loads(capsys.readouterr().out)

    # The probe ran with the options, and the run still says its tree was not the prepared one.
    assert (summary["state"], summary["counts"]["failed"]) == ("complete", 0), summary.get("problem")
    assert summary["isolated_home"] is True and summary["env_overrides"] == ["EXAMPLE_ONE", "EXAMPLE_EMPTY"]
    assert summary["dirty"] is True
    assert "uncommitted changes, seen after the locks were taken" in summary["problem"]


def test_a_declared_cache_variable_overrides_a_passed_through_value_in_push_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOCACHE", str(tmp_path))
    code = (
        "import os\n"
        "value = os.environ['GOCACHE']\n"
        "open(os.path.join(value, 'entry'), 'w').write('x')\n"
        "print(value.startswith(os.environ['TMPDIR'] + '/cache/'))\n"
    )
    entry = VerifyEntry(
        name="cached",
        argv=(sys.executable, "-c", code),
        timeout_seconds=60,
        env_passthrough=("GOCACHE",),
        cache_env=("GOCACHE",),
    )

    result = verify_run.run_verify_entry(entry, tmp_path)

    assert result.passed, (result.exit_code, result.start_error, result.stderr_tail)
    assert result.stdout_tail.strip() == "True"
    assert _listing(output_root()) == []


def test_a_report_symlinked_by_the_child_is_refused_and_nothing_is_recorded(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    planted = tmp_path / "planted.xml"
    planted.write_text(_ONE_CASE_JUNIT)
    repo = _probe_repo(tmp_path, "symlink", str(planted))

    code, summary, err = _run(capsys, repo)

    assert code == exits.EXIT_UNRUNNABLE, err
    assert summary["state"] == store.STATE_UNRUNNABLE
    assert summary["counts"]["collected"] == 0
    assert not (reports / summary["run_id"] / store.JUNIT_FILE).exists()


@pytest.mark.parametrize("replacement", ["empty-dir", "symlink"])
def test_an_output_dir_that_is_not_the_one_this_run_created_is_rejected(
    tmp_path: Path, replacement: str
) -> None:
    out = OutputDir.create()
    out.verify()
    planted_target = tmp_path / "planted"
    planted_target.mkdir(mode=0o700)
    (planted_target / "junit.xml").write_text(_ONE_CASE_JUNIT)
    shutil.rmtree(out.path)
    if replacement == "symlink":
        os.symlink(planted_target, out.path)
    else:
        out.path.mkdir(mode=0o700)
        (out.path / "junit.xml").write_text(_ONE_CASE_JUNIT)

    with pytest.raises(OutputRejected):
        out.verify()
    out.remove()


@pytest.mark.parametrize("change", ["mode", "replaced"])
def test_a_shared_directory_that_is_not_the_one_this_run_created_is_rejected(change: str) -> None:
    out = OutputDir.create()
    try:
        out.verify()
        if change == "mode":
            out.work.chmod(0o755)
        else:
            out.work.rmdir()
            out.work.mkdir(mode=0o700)
            out.work.chmod(child_sandbox.WORK_DIR_MODE)
        with pytest.raises(OutputRejected):
            out.verify()
    finally:
        out.remove()


def test_each_run_gets_a_fresh_private_directory_under_a_root_no_role_layer_grants() -> None:
    first, second = OutputDir.create(), OutputDir.create()
    try:
        assert first.path != second.path and first.path.parent == output_root()
        assert stat.S_IMODE(first.path.stat().st_mode) == 0o700
        assert _listing(first.path) == []
        assert first.work.parent == child_sandbox.scratch_base()
        assert first.work.name.startswith(child_sandbox.WORK_DIR_PREFIX) and first.work != second.work
        assert stat.S_IMODE(first.work.stat().st_mode) == child_sandbox.WORK_DIR_MODE == 0o1733
    finally:
        first.remove()
        second.remove()
    from clagentic_loadout.session.state_roots import ROLE_STORE_KINDS, state_roots_for

    for role in ROLE_STORE_KINDS:
        granted = state_roots_for(role)
        assert not any(
            str(output_root()) == root or str(output_root()).startswith(root.rstrip("/") + "/") for root in granted
        ), f"role {role} is granted the sandbox output root"


def _stub(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "bin" / "stub-sandbox"
    script.parent.mkdir(exist_ok=True)
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return script


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("absent", "was not found in the tool search"),
        ("cannot-start", "check start probe failed"),
        ("does-not-bound", "check read-only probe failed"),
        ("no-args-option", "does not support --args FD"),
    ],
)
def test_without_a_working_sandbox_the_verb_records_nothing_runs_nothing_and_says_why(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str], kind: str, reason: str
) -> None:
    ran = tmp_path / "child-ran"
    if kind == "absent":
        executable = str(tmp_path / "no-such-sandbox-tool")
    elif kind == "cannot-start":
        executable = str(_stub(tmp_path, "echo 'no permission to create a user namespace' >&2\nexit 1\n"))
    elif kind == "no-args-option":
        executable = str(_stub(tmp_path, "echo 'bwrap: Unknown option --args' >&2\nexit 1\n"))
    else:
        # Runs the command with no sandbox at all, which the read-only probe must catch.
        executable = str(_stub(tmp_path, 'while [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n'))
    _write_config({"sandbox": {"executable": executable}})
    repo = make_repo(
        tmp_path / "repo",
        profile=profile_text(full=[sys.executable, "-c", f"open({str(ran)!r}, 'w')", "{junit}"]),
    )

    code, _, err = _run(capsys, repo)

    assert code == exits.EXIT_UNRUNNABLE
    assert reason in err and Path(executable).name in err, err
    assert not ran.exists(), "the child ran without a sandbox"
    assert _listing(reports) == [], "a record was written"
    assert _listing(output_root()) == [], "an output directory was left behind"
    with pytest.raises(SandboxUnavailable, match=reason):
        require_available()


def test_a_lint_run_is_bounded_and_records_only_when_the_sandbox_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checks_reports = tmp_path / "check-reports"
    monkeypatch.setenv("CLAGENTIC_LOADOUT_CHECK_REPORTS_DIR", str(checks_reports))
    repo = make_repo(
        tmp_path / "repo",
        profile="class: internal\nlint:\n  bounded:\n    argv: "
        + json.dumps([sys.executable, "-c", WRITE_REFUSED, str(tmp_path / "repo")])
        + "\n",
    )

    code = checks_main(["run", "--repo-root", str(repo)], block="lint")
    capsys.readouterr()

    assert code == checks_exits.EXIT_OK
    assert len(_listing(checks_reports)) == 1

    _write_config({"sandbox": {"executable": str(tmp_path / "no-such-sandbox-tool")}})
    code = checks_main(["run", "--repo-root", str(repo)], block="lint")
    err = capsys.readouterr().err

    assert code == checks_exits.EXIT_CHECK_FAILED and "was not found in the tool search" in err
    assert len(_listing(checks_reports)) == 1, "a second record was written"


def test_push_verification_runs_the_entry_bounded_and_refuses_without_the_sandbox(
    tmp_path: Path,
) -> None:
    entry = VerifyEntry(
        name="bounded",
        argv=(sys.executable, "-c", WRITE_REFUSED, str(tmp_path)),
        timeout_seconds=60,
    )

    passed = verify_run.run_verify_entry(entry, tmp_path)

    assert passed.passed, (passed.exit_code, passed.start_error, passed.stderr_tail)

    _write_config({"sandbox": {"executable": str(tmp_path / "no-such-sandbox-tool")}})
    refused = verify_run.run_verify_entry(entry, tmp_path)

    assert not refused.passed and refused.exit_code is None
    assert "sandbox unavailable" in (refused.start_error or "")
    assert "was not found in the tool search" in (refused.start_error or "")
    assert _listing(output_root()) == []


def test_a_gate_verb_entry_is_not_sandboxed_a_second_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin" / "clagentic-loadout"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    def never(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("a gate verb entry was wrapped in a second sandbox")

    monkeypatch.setattr(verify_run, "sandboxed_argv", never)
    entry = VerifyEntry(name="verb", argv=("clagentic-loadout", "test", "run", "full"), timeout_seconds=60)

    assert verify_run.run_verify_entry(entry, tmp_path).passed


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (("clagentic-loadout", "test", "run", "full"), True),
        (("clagentic-loadout", "lint", "run"), True),
        (("clagentic-loadout", "build", "run", "--only", "x"), True),
        (("clagentic-loadout", "push", "--title", "t"), True),
        (("loadout-push", "--caller", "builder"), True),
        (("loadout-review", "post", "--caller", "reviewer"), True),
        (("loadout-review", "keep-evidence", "--caller", "reviewer"), False),
        (("loadout-review", "stage-evidence", "--caller", "reviewer"), False),
        (("loadout-review-post", "--caller", "reviewer"), True),
        (("loadout-review",), False),
        (("loadout-review", "run", "--caller", "reviewer"), False),
        (("loadout-review", "open"), False),
        (("loadout-review", "evaluate"), False),
        (("clagentic-loadout", "test", "report", "latest"), False),
        (("/tmp/elsewhere/clagentic-loadout", "test", "run"), False),
        (("python3", "-m", "pytest"), False),
        ((), False),
    ],
)
def test_only_the_declared_gate_store_verbs_are_recognised(argv: tuple[str, ...], expected: bool) -> None:
    assert gate_verbs.is_gate_verb(argv) is expected


def test_the_gate_store_verbs_are_exactly_the_declared_ones_and_no_evidence_verb_is_among_them() -> None:
    assert gate_verbs.GATE_STORE_VERBS == (
        ("clagentic-loadout", "test", "run"),
        ("clagentic-loadout", "lint", "run"),
        ("clagentic-loadout", "build", "run"),
        ("clagentic-loadout", "push"),
        ("loadout-push",),
        ("loadout-review", "post"),
        ("loadout-review-post",),
    )
    assert not any("evidence" in entry for entry in gate_verbs.excluded_commands())


def test_the_declared_verbs_are_real_entry_points() -> None:
    from clagentic_loadout import cli

    scripts = {"loadout-push", "loadout-review", "loadout-review-post"}
    for prefix in gate_verbs.GATE_STORE_VERBS:
        if prefix[0] == "clagentic-loadout":
            assert prefix[1] in cli._SIMPLE_VERBS, prefix
        else:
            assert prefix[0] in scripts, prefix


def test_the_sandbox_adds_no_privilege_to_the_child() -> None:
    out = OutputDir.create()
    try:
        argv = child_sandbox.sandboxed_argv(["true"], cwd=out.path, out=out, network=False)
    finally:
        out.remove()
    flags = {part for part in argv if part.startswith("--")}
    assert flags >= {"--die-with-parent", "--unshare-pid", "--unshare-net", "--ro-bind", "--bind"}
    assert not {"--cap-add", "--unshare-user-try", "--share-net"} & flags, flags


_CANARY_CHILD = (
    "import json, os, sys\n"
    "work = os.environ['TMPDIR']\n"
    "open(os.path.join(work, 'env.json'), 'w').write(json.dumps({"
    "'env': dict(os.environ), "
    "'fds': [os.readlink('/proc/self/fd/' + n) for n in sorted(os.listdir('/proc/self/fd')) "
    "if n.isdigit() and os.path.lexists('/proc/self/fd/' + n)]}))\n"
    "open(os.path.join(work, 'ready'), 'w').close()\n"
    "while not os.path.exists(os.path.join(work, 'go')):\n"
    "    import time; time.sleep(0.05)\n"
)


@pytest.mark.parametrize("source", ["caller-environment", "explicit-child-env", "per-run-override"])
def test_environment_values_reach_the_child_and_never_the_launchers_arguments(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    canary_key, canary_value = "LOADOUT_CANARY_KEY", "canary-value-7f3a"
    child_env = {"PATH": os.environ["PATH"], canary_key: canary_value, "EMPTY_ONE": "", "SPACED": "a b\nc=d"}
    explicit_env = source != "caller-environment"
    overrides = {canary_key: child_env.pop(canary_key)} if source == "per-run-override" else {}
    if not explicit_env:
        for key, value in child_env.items():
            monkeypatch.setenv(key, value)
    out = OutputDir.create()
    argv = child_sandbox.sandboxed_argv(
        [sys.executable, "-I", "-c", _CANARY_CHILD],
        cwd=out.path,
        out=out,
        network=False,
        child_env=child_env if explicit_env else None,
        env_overrides=overrides,
    )
    proc = None
    try:
        # The argv as it is spawned: no element carries the value or its key.
        assert not any(canary_value in part or canary_key in part for part in argv), argv
        proc = subprocess.Popen(
            list(argv),
            env=child_sandbox.launcher_env(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=child_sandbox.spawn_fds(argv),
        )
        child_sandbox.close_args(argv)
        deadline = time.monotonic() + 30
        while not (out.work / "ready").exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (out.work / "ready").exists(), proc.stderr.read().decode() if proc.poll() is not None else "timed out"
        # Live: the launcher is still running while its command line is read.
        assert proc.poll() is None
        cmdline = Path(f"/proc/{proc.pid}/cmdline").read_bytes().decode(errors="replace")
        assert canary_value not in cmdline and canary_key not in cmdline
        seen = json.loads((out.work / "env.json").read_text())
        (out.work / "go").write_text("")
        assert proc.wait(timeout=30) == 0
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        child_sandbox.close_args(argv)
        out.remove()

    expected = {**(os.environ if not explicit_env else child_env), **overrides, "TMPDIR": str(out.work)}
    # PWD comes from the primitive's --chdir and LC_CTYPE from the interpreter's locale coercion.
    runtime_set = {"PWD", "LC_CTYPE"}
    expected = {k: v for k, v in expected.items() if k not in runtime_set}
    seen_env = {k: v for k, v in seen["env"].items() if k not in runtime_set}
    assert seen_env == expected, "the child's environment differs from the one handed over"
    assert not any("(deleted)" in link for link in seen["fds"]), seen["fds"]

