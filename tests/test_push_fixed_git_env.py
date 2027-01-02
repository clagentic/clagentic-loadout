# ruff: noqa: F811
# (the shared fixtures are imported into this namespace for pytest to register)
"""With the fixed git environment on, a push's git runs use a fixed hook and
config environment. The cases run against a local HTTP git server."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.push import git_push, private_repo, verb
from clagentic_loadout.push.git_hermeticity import check_git_version
from clagentic_loadout.push.remote_readback import RemoteReadbackError, read_remote_head
from clagentic_loadout.transport import provider_config
from tests._support.front_server import FrontServer, basic_password
from tests._support.push_verb import (  # noqa: F401  (isolate_user_config_root is an autouse fixture)
    RecordingTokenProvider,
    git,
    isolate_user_config_root,
    json_resp,
    repo_with_remote,
    run_main,
)
from tests.test_push_guard_fetch_hermetic import (
    _AuthenticatedGitServer,
    _http_backend_available,
    _Listener,
)

TOKEN = "FAKETOKEN-fixed-env"
_REPO = "some-owner/some-repo"
_PROXY_ENV = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")

#: The GIT_ variables a step of a push may get: what git itself sets for a
#: program it starts, the fixed config selection, and the transports a step on
#: the checkout may use.
STEP_VARIABLES = frozenset({
    "GIT_ALLOW_PROTOCOL",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_SYSTEM",
    "GIT_DIR",
    "GIT_EXEC_PATH",
    "GIT_PREFIX",
    "GIT_TERMINAL_PROMPT",
})

_GIT = check_git_version()[:2]
#: Set where git must be new enough: a row that needs it then fails, not skips.
_REQUIRE_NEW_GIT = "CLAGENTIC_LOADOUT_TEST_REQUIRE_NEW_GIT"

pytestmark = pytest.mark.skipif(
    not _http_backend_available() and not os.environ.get(_REQUIRE_NEW_GIT),
    reason="git http-backend is not installed on this host",
)


def _needs_git(*version: int) -> None:
    """For a row about hooks a git config defines."""
    if _GIT >= version:
        return
    said = f"needs git {'.'.join(map(str, version))}, this is {'.'.join(map(str, _GIT))}"
    if os.environ.get(_REQUIRE_NEW_GIT):
        pytest.fail(said)
    pytest.skip(said)


@dataclass
class Host:
    repo: Path
    bare: Path
    server: _AuthenticatedGitServer
    url: str

    def server_ref(self, ref: str) -> str | None:
        found = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=self.bare, capture_output=True, text=True,
        )
        return found.stdout.strip() if found.returncode == 0 else None


@pytest.fixture
def host(repo_with_remote, tmp_path, monkeypatch):
    repo, remote = repo_with_remote
    # No ambient git or proxy variable, so a step's variables are the ones it was given.
    for name in (*_PROXY_ENV, *(n for n in os.environ if n.startswith("GIT_"))):
        monkeypatch.delenv(name, raising=False)
    bare = tmp_path / "served" / "some-owner" / "some-repo.git"
    shutil.copytree(remote, bare)
    git(["config", "uploadpack.allowFilter", "true"], bare)
    with _AuthenticatedGitServer(tmp_path / "served", TOKEN) as server:
        url = f"http://{server.authority}/{_REPO}.git"
        git(["remote", "set-url", "origin", url], repo)
        git(["config", "--unset", "remote.origin.pushurl"], repo)
        yield Host(repo, bare, server, url)


@pytest.fixture
def other_server():
    with _Listener() as server:
        yield server


@pytest.fixture
def setting_on(monkeypatch):
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, "1")


def _user_config(server: _AuthenticatedGitServer, extra: str = "") -> None:
    root = provider_config.DEFAULT_USER_CONFIG_ROOT
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(
        f"forgejo:\n  base_url: http://{server.authority}\n{extra}", encoding="utf-8"
    )


def _push(host: Host, monkeypatch, *extra, repo: Path | None = None, config: str = ""):
    _user_config(host.server, config)
    return run_main(
        [
            "--repo-path", str(repo or host.repo), "--platform", "forgejo", "--repo", _REPO,
            "--allowed-host", host.server.authority, "--title", "feat: t", "--body-stdin", *extra,
        ],
        token_provider=RecordingTokenProvider(token=TOKEN),
        opener=lambda req, timeout=30: json_resp(201, {"number": 7}),
        stdin_text=json.dumps({"body": "some body"}),
        monkeypatch=monkeypatch,
    )


#: With a bot identity the verb also fetches before it re-authors.
_BOT = ("--bot-name", "Builder Bot", "--bot-email", "bot@example.com")


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def _probe(tmp_path: Path) -> tuple[Path, Path]:
    """A program that records, per run, the names of the GIT_ variables it sees."""
    log = tmp_path / "probe.log"
    names = "env | sed -n 's/^\\(GIT_[A-Za-z0-9_]*\\)=.*/\\1/p' | sort | tr '\\n' ' '"
    script = _script(
        tmp_path / "probe",
        f'{{ {names}; echo; }} >> "{log}"\ncat >/dev/null 2>&1 || true\nexit 0',
    )
    return script, log


def _runs(log: Path) -> list[set[str]]:
    return [set(line.split()) for line in log.read_text().splitlines()] if log.exists() else []


def _hook(repo: Path, probe: Path, name: str = "pre-push", directory: str = ".git/hooks") -> None:
    _script(repo / directory / name, f'exec "{probe}" "$@"')


_AUTHOR = ("-c", "user.email=a@example.com", "-c", "user.name=A")


def _submodule(host: Host, tmp_path: Path, other_url: str) -> None:
    source = tmp_path / "sub-source"
    git(["init", "-q", "-b", "main", str(source)], tmp_path)
    git(["-c", "user.email=a@example.com", "-c", "user.name=A", "commit", "-q", "--allow-empty",
         "-m", "feat: sub"], source)
    git(["-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub"], host.repo)
    git(["commit", "-q", "-m", "feat: add a submodule"], host.repo)
    # A commit the submodule's own remote does not have yet, on the branch being pushed.
    git(["checkout", "-q", "-b", "feature"], host.repo / "sub")
    git([*_AUTHOR, "commit", "-q", "--allow-empty", "-m", "feat: more"], host.repo / "sub")
    git(["add", "sub"], host.repo)
    git(["commit", "-q", "-m", "feat: move the submodule"], host.repo)
    git(["config", "submodule.sub.url", other_url], host.repo)
    git(["remote", "set-url", "origin", other_url], host.repo / "sub")


def _row_hook(host, probe, other_server, tmp_path):
    _hook(host.repo, probe)


def _row_hookspath_absolute(host, probe, other_server, tmp_path):
    _hook(tmp_path, probe, directory="hooks-elsewhere")
    git(["config", "core.hooksPath", str(tmp_path / "hooks-elsewhere")], host.repo)


def _row_hookspath_relative(host, probe, other_server, tmp_path):
    _hook(host.repo, probe, directory=".githooks")
    (host.repo / ".git" / "info" / "exclude").write_text(".githooks/\n")
    git(["config", "core.hooksPath", ".githooks"], host.repo)


def _row_include(host, probe, other_server, tmp_path):
    _hook(tmp_path, probe, directory="included-hooks")
    included = tmp_path / "included.config"
    included.write_text(f"[core]\n\thooksPath = {tmp_path / 'included-hooks'}\n")
    git(["config", "include.path", str(included)], host.repo)


def _row_worktree_config(host, probe, other_server, tmp_path):
    _hook(tmp_path, probe, directory="worktree-hooks")
    git(["config", "extensions.worktreeConfig", "true"], host.repo)
    git(["config", "--worktree", "core.hooksPath", str(tmp_path / "worktree-hooks")], host.repo)


def _row_reference_transaction(host, probe, other_server, tmp_path):
    _hook(host.repo, probe, "reference-transaction")


def _row_fsmonitor(host, probe, other_server, tmp_path):
    git(["config", "core.fsmonitor", str(probe)], host.repo)


def _row_auto_gc(host, probe, other_server, tmp_path):
    # Two packs are over a limit of one.
    git(["repack", "-q"], host.repo)
    (host.repo / "packed.txt").write_text("packed\n")
    git(["add", "packed.txt"], host.repo)
    git(["commit", "-q", "-m", "feat: packed"], host.repo)
    git(["repack", "-q"], host.repo)
    git(["config", "gc.autoPackLimit", "1"], host.repo)
    _hook(host.repo, probe, "pre-auto-gc")


def _row_alternate_refs(host, probe, other_server, tmp_path):
    other = tmp_path / "alternate.git"
    git(["clone", "-q", "--bare", str(host.bare), str(other)], tmp_path)
    (host.repo / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (host.repo / ".git" / "objects" / "info" / "alternates").write_text(f"{other / 'objects'}\n")
    git(["config", "core.alternateRefsCommand", str(probe)], host.repo)


def _row_signed_push(host, probe, other_server, tmp_path):
    git(["config", "receive.certNonceSeed", "seed"], host.bare)
    git(["config", "push.gpgSign", "if-asked"], host.repo)
    git(["config", "gpg.program", str(probe)], host.repo)


def _row_proxy(host, probe, other_server, tmp_path):
    git(["config", "http.proxy", other_server.base], host.repo)


def _row_remote_proxy(host, probe, other_server, tmp_path):
    git(["config", "remote.origin.proxy", other_server.base], host.repo)


def _row_submodule_push(host, probe, other_server, tmp_path):
    _submodule(host, tmp_path, other_server.url)
    git(["config", "push.recurseSubmodules", "on-demand"], host.repo)


def _row_submodule_recurse(host, probe, other_server, tmp_path):
    _submodule(host, tmp_path, other_server.url)
    git(["config", "submodule.recurse", "true"], host.repo)


#: Each row configures the checkout; True marks a repository pre-push hook,
#: which is expected to run, as its own step.
_CHECKOUT_ROWS = [
    ("pre-push-hook", _row_hook, True),
    ("hookspath-absolute", _row_hookspath_absolute, True),
    ("hookspath-relative", _row_hookspath_relative, True),
    ("included-config", _row_include, True),
    ("worktree-config", _row_worktree_config, True),
    ("reference-transaction", _row_reference_transaction, False),
    ("fsmonitor", _row_fsmonitor, False),
    ("auto-gc", _row_auto_gc, False),
    ("alternate-refs", _row_alternate_refs, False),
    ("signed-push", _row_signed_push, False),
    ("proxy", _row_proxy, False),
    ("remote-proxy", _row_remote_proxy, False),
    ("submodule-push", _row_submodule_push, False),
    ("submodule-recurse", _row_submodule_recurse, False),
]


@pytest.mark.parametrize(
    ("setup", "runs_a_hook"), [row[1:] for row in _CHECKOUT_ROWS], ids=[row[0] for row in _CHECKOUT_ROWS]
)
def test_a_push_uses_only_the_private_repositorys_configuration(
    setup, runs_a_hook, host, setting_on, other_server, tmp_path, monkeypatch, capsys
):
    probe, log = _probe(tmp_path)
    setup(host, probe, other_server, tmp_path)

    code = _push(host, monkeypatch, *_BOT)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_OK, err
    runs = _runs(log)
    assert [names - STEP_VARIABLES for names in runs] == [set()] * len(runs)
    assert bool(runs) or not runs_a_hook
    assert other_server.requests == []
    assert host.server_ref("refs/heads/feature") == git(["rev-parse", "HEAD"], host.repo).stdout.strip()
    assert "from a private repository with a fixed hook and config environment" in err


def test_later_calls_use_the_address_that_was_checked(
    host, setting_on, other_server, monkeypatch, capsys
):
    _script(host.repo / ".git/hooks/pre-push", f'git remote set-url origin "{other_server.url}"')

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_OK, err
    assert other_server.requests == []
    assert host.server_ref("refs/heads/feature")


@pytest.fixture
def temporary_directory(tmp_path, monkeypatch) -> Path:
    """A temporary directory of this test's own."""
    directory = tmp_path / "temporary"
    directory.mkdir()
    monkeypatch.setenv("TMPDIR", str(directory))
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def test_the_hook_step_finds_only_its_own_temporary_files(
    host, setting_on, temporary_directory, tmp_path, monkeypatch, capsys
):
    record = tmp_path / "listing"
    _script(host.repo / ".git/hooks/pre-push", f'cd "{temporary_directory}" && find . -mindepth 1 > "{record}"')

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_OK, err
    listing = sorted(
        re.sub(r"(loadout_(?:env|hook|push)_)[a-z0-9_]{8}", r"\1*", line)
        for line in record.read_text().splitlines()
    )
    # The hook's own environment and the file its runner reads: the ref lines
    # where git runs the hooks, else the alias's config.
    runner_file = "stdin" if _GIT >= (2, 54) else "config"
    assert listing == [
        "./loadout_env_*",
        "./loadout_env_*/home",
        "./loadout_hook_*",
        f"./loadout_hook_*/{runner_file}",
        "./loadout_push_*",
    ]
    assert host.server_ref("refs/heads/feature")


#: (what the hook does, a piece of each line of it that is shown)
_REFUSING_HOOKS = {
    "hook-stdout": ('echo "blocked for $2"', ["blocked for http://{at}/[REDACTED]"]),
    "hook-stderr": ('echo "blocked for $2" 1>&2', ["blocked for http://{at}/[REDACTED]"]),
    "silent-hook": ("true", []),
    "a-line-like-one-of-git": ('echo "Pushing to there is closed" 1>&2', ["Pushing to there is closed"]),
    "hook-cannot-sign-in": ('git ls-remote "$2"', ["terminal prompts disabled"]),
}


@pytest.mark.parametrize(("says", "shown"), _REFUSING_HOOKS.values(), ids=_REFUSING_HOOKS.keys())
def test_a_refusing_hook_stops_the_push_and_reports_its_masked_output(
    says, shown, host, setting_on, monkeypatch, capsys
):
    _script(host.repo / ".git/hooks/pre-push", f"{says}\nexit 1")

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_PUSH_FAILED, err
    envelope = json.loads(next(line for line in err.splitlines() if line.startswith("{")))
    assert envelope["sub_cause"] == "local-hook-rejected"
    lines = envelope["local_hook_lines"]
    assert len(lines) == len(shown), lines
    for piece, line in zip(shown, lines):
        assert piece.format(at=host.server.authority) in line
    assert f"{private_repo.ENABLE_ENV_VAR}=0" in err
    assert host.url not in err and TOKEN not in err
    assert host.server_ref("refs/heads/feature") is None
    assert not any("receive-pack" in path and "service=" not in path for path in host.server.requests)


def test_the_hook_runs_under_dry_run_and_nothing_is_sent(host, setting_on, tmp_path, monkeypatch, capsys):
    probe, log = _probe(tmp_path)
    _hook(host.repo, probe)

    code = _push(host, monkeypatch, "--dry-run")

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_OK, err
    runs = _runs(log)
    assert len(runs) == 1 and runs[0] <= STEP_VARIABLES
    assert "--dry-run transcript" in err and "feature -> feature" in err
    assert host.server_ref("refs/heads/feature") is None


# -- the hook sees what it sees under `git push` ------------------------------


def _recording_hook(path: Path, out: Path) -> None:
    _script(path, f'{{ printf "args=%s\\n" "$*"; pwd; env | sort; echo stdin; cat; }} > "{out}"\nexit 1')


def _comparable(record: str) -> list[str]:
    lines = []
    for line in record.splitlines():
        if line.startswith("HOME="):
            line = "HOME=<temporary>"
        lines.append(line)
    return lines


def _of_a_step(line: str) -> bool:
    return not line.startswith("GIT_") or line.partition("=")[0] in STEP_VARIABLES


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(f"{name}\n")
    git(["add", name], repo)
    git(["commit", "-q", "-m", f"feat: {name}"], repo)


def _diverge(host: Host, tmp_path: Path) -> None:
    """Give the server's branch a commit the checkout's branch does not hold."""
    other = tmp_path / "divergent"
    git(["clone", "-q", str(host.bare), str(other)], tmp_path)
    git(["checkout", "-q", "-b", "feature"], other)
    git([*_AUTHOR, "commit", "-q", "--allow-empty", "-m", "feat: elsewhere"], other)
    git(["push", "-q", "origin", "feature"], other)


@pytest.mark.parametrize(
    "case",
    ["new-branch", "update", "linked-worktree", "hookspath", "up-to-date",
     "not-fast-forward", "not-fast-forward-commit-present", "subdirectory",
     "config-hook", "config-hook-linked-worktree", "config-hook-subdirectory"],
)
def test_the_hook_gets_what_git_itself_would_give_it(
    case, host, setting_on, tmp_path, monkeypatch, capsys
):
    repo = host.repo
    in_config = case.startswith("config-hook")
    if in_config:
        _needs_git(2, 54)
        case = case.removeprefix("config-hook").removeprefix("-")
    if case == "update":
        git(["push", "-q", str(host.bare), "feature"], repo)
        _commit(repo, "more.txt")
    elif case == "up-to-date":
        git(["push", "-q", str(host.bare), "feature"], repo)
    elif case.startswith("not-fast-forward"):
        _diverge(host, tmp_path)
        if case.endswith("present"):
            git(["fetch", "-q", str(host.bare), "feature"], repo)
    elif case == "linked-worktree":
        git(["checkout", "-q", "main"], repo)
        repo = tmp_path / "linked"
        git(["worktree", "add", "-q", str(repo), "feature"], host.repo)
    elif case == "subdirectory":
        repo = host.repo / "sub"
        repo.mkdir()
    record = tmp_path / "record"
    if case == "hookspath":
        _recording_hook(repo / ".githooks" / "pre-push", record)
        (host.repo / ".git" / "info" / "exclude").write_text(".githooks/\n")
        git(["config", "core.hooksPath", ".githooks"], host.repo)
    elif in_config:
        _recording_hook(tmp_path / "recording", record)
        git(["config", "hook.recording.command", str(tmp_path / "recording")], host.repo)
        git(["config", "hook.recording.event", "pre-push"], host.repo)
    else:
        _recording_hook(host.repo / ".git" / "hooks" / "pre-push", record)

    with git_push._credentialed_git_env(TOKEN, addresses=[host.url]) as env:
        direct = subprocess.run(
            ["git", "-c", "credential.helper=", "push", "origin", "feature:feature"],
            cwd=repo, env=env, capture_output=True, text=True,
        )
    assert direct.returncode == 1, direct.stderr
    expected = record.read_text()
    record.unlink()

    code = _push(host, monkeypatch, repo=repo)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_PUSH_FAILED, err
    actual = record.read_text()
    assert _comparable(actual) == [line for line in _comparable(expected) if _of_a_step(line)]


# -- same result as without the setting ---------------------------------------


def _outcome(host: Host, repo: Path, code: int, stdout: str) -> dict:
    def read(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True).stdout

    def config(key: str) -> str:
        return read("config", key)

    return {
        "code": code,
        "remote": host.server_ref("refs/heads/feature"),
        # A single-branch (shallow) clone maps no tracking ref for the branch.
        "tracking": read("rev-parse", "--verify", "--quiet", "refs/remotes/origin/feature"),
        "upstream": (config("branch.feature.remote"), config("branch.feature.merge")),
        "json": [json.loads(line) for line in stdout.splitlines() if line.startswith("{")],
    }


def _snapshot(directories: list[Path], saved: Path):
    """A function that puts *directories* back as they are now."""
    for index, directory in enumerate(directories):
        shutil.copytree(directory, saved / str(index), symlinks=True)

    def restore() -> None:
        for index, directory in enumerate(directories):
            shutil.rmtree(directory)
            shutil.copytree(saved / str(index), directory, symlinks=True)

    return restore


def _shape_full(host, tmp_path):
    return host.repo


def _shape_linked_worktree(host, tmp_path):
    git(["checkout", "-q", "main"], host.repo)
    linked = tmp_path / "linked"
    git(["worktree", "add", "-q", str(linked), "feature"], host.repo)
    return linked


def _shape_shallow(host, tmp_path):
    seed = tmp_path / "seed"
    (seed / "second.txt").write_text("second\n")
    git(["add", "second.txt"], seed)
    git(["commit", "-q", "-m", "feat: second"], seed)
    git(["push", "-q", str(host.bare), "main"], seed)
    clone = tmp_path / "shallow"
    git(["clone", "-q", "--depth", "1", f"file://{host.bare}", str(clone)], tmp_path)
    git(["remote", "set-url", "origin", host.url], clone)
    git(["config", "user.email", "author@example.com"], clone)
    git(["config", "user.name", "Author"], clone)
    git(["checkout", "-q", "-b", "feature"], clone)
    (clone / "feature.txt").write_text("work\n")
    git(["add", "feature.txt"], clone)
    git(["commit", "-q", "-m", "feat: add feature work"], clone)
    assert (clone / ".git" / "shallow").is_file()
    return clone


@pytest.mark.parametrize(
    "shape", [_shape_full, _shape_linked_worktree, _shape_shallow],
    ids=["full", "linked-worktree", "shallow"],
)
def test_the_result_equals_the_one_without_the_setting(shape, host, tmp_path, monkeypatch, capsys):
    repo = shape(host, tmp_path)
    changed = [host.repo, host.bare] + ([repo] if repo != host.repo else [])
    restore = _snapshot(changed, tmp_path / "saved")
    outcomes = []
    for setting in ("0", "1"):
        restore()
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
        code = _push(host, monkeypatch, repo=repo)
        out, err = capsys.readouterr()
        assert code == verb.EXIT_OK, err
        outcomes.append(_outcome(host, repo, code, out))
        # A later fetch brings in what someone else pushed, as before.
        later = tmp_path / f"other-{setting}"
        git(["clone", "-q", str(host.bare), str(later)], tmp_path)
        git(["-c", "user.email=a@example.com", "-c", "user.name=A", "commit", "-q",
             "--allow-empty", "-m", "feat: elsewhere"], later)
        git(["push", "-q", "origin", "main"], later)
        git_push.git_fetch_with_token("origin", "main", TOKEN, repo)
        tip = host.server_ref("refs/heads/main")
        assert git(["rev-parse", "FETCH_HEAD"], repo).stdout.strip() == tip
        assert git(["rev-parse", "refs/remotes/origin/main"], repo).stdout.strip() == tip

    assert outcomes[0] == outcomes[1]


# -- hooks the checkout's config defines --------------------------------------


def _config_hook(host: Host, tmp_path: Path, name: str, event: str = "pre-push", code: int = 0):
    """A hook of the config that logs its name, says it and ends with *code*."""
    script = _script(
        tmp_path / f"hook-{name}",
        f'echo {name} >> "{tmp_path / "ran"}"\necho "said by {name}"\ncat >/dev/null 2>&1\nexit {code}',
    )
    git(["config", f"hook.{name}.command", str(script)], host.repo)
    git(["config", "--add", f"hook.{name}.event", event], host.repo)


def _file_hook(host: Host, tmp_path: Path, code: int = 0):
    _script(
        host.repo / ".git" / "hooks" / "pre-push",
        f'echo file >> "{tmp_path / "ran"}"\necho "said by file"\nexit {code}',
    )


def _one_config_hook(host, tmp_path):
    _config_hook(host, tmp_path, "one")


def _config_order_then_the_file(host, tmp_path):
    _file_hook(host, tmp_path)
    _config_hook(host, tmp_path, "second")
    _config_hook(host, tmp_path, "first")


def _a_config_hook_fails(host, tmp_path):
    _config_hook(host, tmp_path, "failing", code=3)
    _config_hook(host, tmp_path, "later")
    _file_hook(host, tmp_path)


def _the_file_fails_beside_the_config(host, tmp_path):
    _config_hook(host, tmp_path, "passing")
    _file_hook(host, tmp_path, code=1)


def _switched_off_by_name(host, tmp_path):
    _config_hook(host, tmp_path, "off", code=1)
    git(["config", "hook.off.enabled", "false"], host.repo)


def _switched_off_for_the_event(host, tmp_path):
    _config_hook(host, tmp_path, "off", code=1)
    git(["config", "hook.pre-push.enabled", "false"], host.repo)


def _hook_of_another_event(host, tmp_path):
    _config_hook(host, tmp_path, "other", event="pre-commit", code=1)


def _a_hook_adds_a_hook(host, tmp_path):
    """The added one is for an event of the steps after the pre-push hooks."""
    script = _script(
        tmp_path / "hook-adder",
        f'echo adder >> "{tmp_path / "ran"}"\ncat >/dev/null\n'
        f'git config hook.late.command \'echo late >> "{tmp_path / "ran"}"; cat >/dev/null\'\n'
        "git config hook.late.event reference-transaction",
    )
    git(["config", "hook.adder.command", str(script)], host.repo)
    git(["config", "hook.adder.event", "pre-push"], host.repo)


#: (arrangement, the git it needs, the hooks that ran, whether the push is refused)
_CONFIG_HOOK_ROWS = {
    "one-hook": (_one_config_hook, (2, 54), ["one"], False),
    "config-order-then-the-file": (
        _config_order_then_the_file, (2, 54), ["second", "first", "file"], False,
    ),
    "a-config-hook-fails": (_a_config_hook_fails, (2, 54), ["failing", "later", "file"], True),
    "the-file-fails": (_the_file_fails_beside_the_config, (2, 54), ["passing", "file"], True),
    "switched-off-by-name": (_switched_off_by_name, (2, 54), [], False),
    "switched-off-for-the-event": (_switched_off_for_the_event, (2, 55), [], False),
    "another-event": (_hook_of_another_event, (2, 54), [], False),
    "added-by-a-hook": (_a_hook_adds_a_hook, (2, 54), ["adder"], False),
}


@pytest.mark.parametrize(
    ("arrange", "needs", "ran", "refused"),
    _CONFIG_HOOK_ROWS.values(), ids=_CONFIG_HOOK_ROWS.keys(),
)
def test_the_pre_push_hooks_of_the_config_run_as_in_a_push(
    arrange, needs, ran, refused, host, setting_on, tmp_path, monkeypatch, capsys
):
    _needs_git(*needs)
    arrange(host, tmp_path)

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    log = tmp_path / "ran"
    assert (log.read_text().split() if log.exists() else []) == ran
    assert code == (verb.EXIT_PUSH_FAILED if refused else verb.EXIT_OK), err
    assert (host.server_ref("refs/heads/feature") is None) is refused
    if refused:
        envelope = json.loads(next(line for line in err.splitlines() if line.startswith("{")))
        assert envelope["sub_cause"] == "local-hook-rejected"
        assert envelope["local_hook_lines"] == [f"said by {name}" for name in ran]
        assert f"{private_repo.ENABLE_ENV_VAR}=0" in err
    # A fetch and a read-back run no pre-push hook.
    log.unlink(missing_ok=True)
    git_push.git_fetch_with_token("origin", "main", TOKEN, host.repo)
    assert git_push.git_ls_remote_with_token("origin", "main", TOKEN, host.repo).returncode == 0
    assert not log.exists()


def test_no_hook_of_the_config_runs_in_a_step_on_the_checkout(host, setting_on, tmp_path):
    _needs_git(2, 54)
    for event in ("reference-transaction", "pre-auto-gc", "post-index-change"):
        _config_hook(host, tmp_path, f"on-{event}", event=event, code=1)
    (tmp_path / "ran").unlink(missing_ok=True)

    git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)
    git_push.git_fetch_with_token("origin", "main", TOKEN, host.repo)

    assert not (tmp_path / "ran").exists()
    assert host.server_ref("refs/heads/feature")


@pytest.mark.parametrize("operation", ["push", "fetch"])
def test_a_hook_name_that_cannot_be_switched_off_is_refused(operation, host, setting_on, tmp_path):
    _needs_git(2, 54)
    _config_hook(host, tmp_path, "a=b", event="pre-commit")

    with pytest.raises(private_repo.FixedGitEnvRefusedError, match="equals sign") as refused:
        if operation == "push":
            git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)
        else:
            git_push.git_fetch_with_token("origin", "main", TOKEN, host.repo)

    assert "a=b" not in str(refused.value)
    assert host.server.requests == []


def test_a_git_without_config_hooks_neither_runs_nor_refuses_one(
    host, setting_on, tmp_path, monkeypatch, capsys
):
    if _GIT >= (2, 54):
        pytest.skip("this git runs the hooks of the config")
    _config_hook(host, tmp_path, "unknown-to-git", code=1)
    _file_hook(host, tmp_path)

    code = _push(host, monkeypatch)

    assert code == verb.EXIT_OK, capsys.readouterr().err
    assert (tmp_path / "ran").read_text().split() == ["file"]
    assert host.server_ref("refs/heads/feature")


# -- partial clones -----------------------------------------------------------


def _partial_clone(host: Host, tmp_path: Path, *options: str) -> Path:
    """A partial clone of the served repository with three commits on main, each
    with another version of a large and a small file."""
    seed = tmp_path / "seed"
    for number in (1, 2):
        (seed / "large.txt").write_text(f"{number}\n" * 2000)
        (seed / "small.txt").write_text(f"{number}\n")
        git(["add", "large.txt", "small.txt"], seed)
        git(["commit", "-q", "-m", f"feat: version {number}"], seed)
    git(["push", "-q", str(host.bare), "main"], seed)
    clone = tmp_path / "partial"
    git(["clone", "-q", "-b", "main", *options, f"file://{host.bare}", str(clone)], tmp_path)
    git(["config", "user.email", "author@example.com"], clone)
    git(["config", "user.name", "Author"], clone)
    return clone


def _commit_tree(repo: Path, tree: str, *parents: str) -> str:
    args = [part for parent in parents for part in ("-p", parent)]
    return git([*_AUTHOR, "commit-tree", tree, *args, "-m", "feat: made"], repo).stdout.strip()


#: Each makes the commit to push without reading a file, so what the clone lacks
#: it still lacks.
_PUSH_SHAPES = {
    "old-base": lambda repo: _commit_tree(repo, "HEAD~1^{tree}", "HEAD~1"),
    "merge-commit": lambda repo: _commit_tree(
        repo, "HEAD^{tree}", "HEAD", _commit_tree(repo, "HEAD~1^{tree}", "HEAD~1")
    ),
    "restored-missing-blob": lambda repo: _commit_tree(repo, "HEAD~1^{tree}", "HEAD"),
}

_CLONES = {
    "blob-none": ("--filter=blob:none",),
    "tree-zero": ("--filter=tree:0",),
    "blob-limit": ("--filter=blob:limit=1k",),
    "shallow-blob-none": ("--filter=blob:none", "--depth=2"),
}


@pytest.mark.parametrize("shape", _PUSH_SHAPES.values(), ids=_PUSH_SHAPES.keys())
@pytest.mark.parametrize("options", _CLONES.values(), ids=_CLONES.keys())
def test_a_partial_clone_gives_the_result_of_the_setting_off(
    options, shape, host, tmp_path, monkeypatch, capsys
):
    clone = _partial_clone(host, tmp_path, *options)
    git(["update-ref", "refs/heads/feature", shape(clone)], clone)
    git(["remote", "set-url", "origin", host.url], clone)
    # What a later fetch brings, on the server only: main by name, a commit by id.
    other = tmp_path / "other"
    git(["clone", "-q", "-b", "main", str(host.bare), str(other)], tmp_path)
    (other / "large.txt").write_text("later\n" * 2000)
    git([*_AUTHOR, "commit", "-q", "-a", "-m", "feat: later"], other)
    by_id = git(["rev-parse", "HEAD"], other).stdout.strip()
    (other / "large.txt").write_text("latest\n" * 2000)
    git([*_AUTHOR, "commit", "-q", "-a", "-m", "feat: latest"], other)
    latest = git(["rev-parse", "HEAD"], other).stdout.strip()
    restore = _snapshot([clone, host.bare], tmp_path / "saved")

    outcomes = []
    for setting in ("0", "1"):
        restore()
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
        git_push.git_push_with_token("origin", "feature", TOKEN, clone)
        pushed = _outcome(host, clone, 0, "")
        git(["push", "-q", str(host.bare), "main"], other)
        fetched = []
        for source, expected in ((by_id, by_id), ("main", latest)):
            git_push.git_fetch_with_token("origin", source, TOKEN, clone)
            fetched.append(git(["rev-parse", "FETCH_HEAD"], clone).stdout.strip())
            assert fetched[-1] == expected
        git(["fsck"], clone)
        git(["fsck"], host.bare)
        outcomes.append((pushed, fetched))

    assert outcomes[0] == outcomes[1]
    assert outcomes[1][0]["remote"] is not None


def _other_host_promisor(clone: Path) -> None:
    git(["remote", "add", "further", "http://other.invalid/some-owner/some-repo.git"], clone)
    git(["config", "remote.further.promisor", "true"], clone)


def _helper_promisor(clone: Path) -> None:
    git(["remote", "add", "further", "helper::other.invalid"], clone)
    git(["config", "remote.further.partialclonefilter", "blob:none"], clone)


def _unconfigured_promisor(clone: Path) -> None:
    git(["config", "core.repositoryformatversion", "1"], clone)
    git(["config", "extensions.partialclone", "other.invalid"], clone)


def _unknown_filter(clone: Path) -> None:
    git(["config", "remote.origin.partialclonefilter", "other.invalid"], clone)


def _no_filter(clone: Path) -> None:
    git(["config", "--unset", "remote.origin.partialclonefilter"], clone)


def _local_fetch_address(clone: Path) -> None:
    url = git(["remote", "get-url", "origin"], clone).stdout.strip()
    git(["config", "remote.origin.pushurl", url], clone)
    git(["remote", "set-url", "origin", "/other.invalid"], clone)


#: (arrangement, the cause the refusal names)
_UNUSABLE_PARTIAL_ROWS = {
    "other-host": (_other_host_promisor, "on another host"),
    "helper-address": (_helper_promisor, "a helper or a transport"),
    "not-a-remote": (_unconfigured_promisor, "not a configured remote"),
    "unknown-filter": (_unknown_filter, "a filter that is not served"),
    "packs-without-a-filter": (_no_filter, "no filter in its config"),
    "local-fetch-address": (_local_fetch_address, "not an http(s) address"),
}


@pytest.mark.parametrize(
    ("arrange", "cause"), _UNUSABLE_PARTIAL_ROWS.values(), ids=_UNUSABLE_PARTIAL_ROWS.keys()
)
def test_a_partial_clone_that_cannot_be_served_is_refused(arrange, cause, host, setting_on, tmp_path):
    clone = _partial_clone(host, tmp_path, "--filter=blob:none")
    git(["remote", "set-url", "origin", host.url], clone)
    git(["update-ref", "refs/heads/feature", "HEAD"], clone)
    arrange(clone)
    calls = [lambda: git_push.git_push_with_token("origin", "feature", TOKEN, clone)]
    # A fetch from a local address takes the path without the setting.
    if arrange is not _local_fetch_address:
        calls.append(lambda: git_push.git_fetch_with_token("origin", "main", TOKEN, clone))

    for call in calls:
        with pytest.raises(private_repo.FixedGitEnvRefusedError) as refused:
            call()
        said = str(refused.value)
        assert "partial clone" in said and cause in said
        assert f"{private_repo.ENABLE_ENV_VAR}=0" in said
        assert "other.invalid" not in said
    assert host.server.requests == []


def test_a_full_clone_marked_as_partial_stays_on_the_private_path(
    host, setting_on, monkeypatch, capsys
):
    git(["config", "remote.origin.promisor", "true"], host.repo)
    git(["config", "remote.origin.partialclonefilter", "blob:none"], host.repo)

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_OK, err
    assert "from a private repository with a fixed hook and config environment" in err
    assert host.server_ref("refs/heads/feature")


def _fail_non_fast_forward(host, tmp_path):
    _diverge(host, tmp_path)
    return TOKEN


def _fail_server_hook(host, tmp_path):
    _script(host.bare / "hooks" / "pre-receive", "echo refused by policy\nexit 1")
    return TOKEN


def _fail_wrong_credential(host, tmp_path):
    return "FAKETOKEN-rejected"


@pytest.mark.parametrize(
    ("arrange", "verbose"),
    [(_fail_non_fast_forward, False), (_fail_server_hook, False), (_fail_wrong_credential, False),
     (_fail_non_fast_forward, True)],
    ids=["non-fast-forward", "server-hook", "wrong-credential", "verbose-with-the-setting-on"],
)
def test_a_failed_push_is_reported_the_same_way(
    arrange, verbose, host, tmp_path, monkeypatch, capsys
):
    token = arrange(host, tmp_path)
    reported = []
    for setting in ("0", "1"):
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
        with pytest.raises(git_push.GitPushError) as excinfo:
            git_push.git_push_with_token(
                "origin", "feature", token, host.repo, verbose=verbose and setting == "1"
            )
        error = excinfo.value
        reported.append(
            (error.sub_cause, error.exit_code, error.reached_transport, error.reject_reason,
             error.remote_lines)
        )

    assert reported[0] == reported[1]


def test_trace_lines_are_told_from_what_a_hook_prints():
    trace = "10:21:02.786402 git.c:463               trace: built-in: git hook run pre-push\n"

    assert private_repo.split_trace(f"said\n{trace}by the hook\n") == (trace, "said\nby the hook\n")


def _second_hook_refuses(host, second, tmp_path):
    _script(
        host.repo / ".git/hooks/pre-push",
        'case "$2" in *second.git) echo "refused for the second"; exit 1;; esac',
    )


def _second_server_hook_refuses(host, second, tmp_path):
    _script(second / "hooks" / "pre-receive", "echo refused by policy\nexit 1")


def _second_is_not_fast_forward(host, second, tmp_path):
    other = tmp_path / "divergent-second"
    git(["clone", "-q", str(second), str(other)], tmp_path)
    git(["checkout", "-q", "-b", "feature"], other)
    git([*_AUTHOR, "commit", "-q", "--allow-empty", "-m", "feat: elsewhere"], other)
    git(["push", "-q", "origin", "feature"], other)


def _talking_hook_then_not_fast_forward(host, second, tmp_path):
    _script(host.repo / ".git/hooks/pre-push", 'echo "checked $2"')
    _second_is_not_fast_forward(host, second, tmp_path)


def _second_hook_refuses_then_the_first_is_not_fast_forward(host, second, tmp_path):
    _second_hook_refuses(host, second, tmp_path)
    _diverge(host, tmp_path)


def _second_is_missing(host, second, tmp_path):
    shutil.rmtree(second)


#: Each row arranges for one of two push addresses to fail; *order* names the
#: repositories behind the addresses, the last column what is reported otherwise
#: with the setting on.
_HOOK_SAID = {"hook_remedy": True}
_TWO_ADDRESS_ROWS = [
    ("pre-push-hook", _second_hook_refuses, ("some-repo", "second"), _HOOK_SAID),
    ("server-hook", _second_server_hook_refuses, ("some-repo", "second"), {}),
    ("non-fast-forward", _second_is_not_fast_forward, ("some-repo", "second"), {}),
    ("talking-hook", _talking_hook_then_not_fast_forward, ("some-repo", "second"), {}),
    ("no-such-repository", _second_is_missing, ("some-repo", "second"), {}),
    ("first-address-fails", _second_is_missing, ("second", "some-repo"), {}),
    ("first-hook-refuses", _second_hook_refuses, ("second", "some-repo"), _HOOK_SAID),
    ("first-not-fast-forward", _second_is_not_fast_forward, ("second", "some-repo"), {}),
    (
        "hook-refuses-then-another-failure",
        _second_hook_refuses_then_the_first_is_not_fast_forward,
        ("second", "some-repo"),
        # Without the setting git's joined output gives the hook's label.
        {"sub_cause": "non-fast-forward"},
    ),
]


@pytest.mark.parametrize(
    ("arrange", "order", "differs"), [row[1:] for row in _TWO_ADDRESS_ROWS],
    ids=[row[0] for row in _TWO_ADDRESS_ROWS],
)
def test_a_failure_among_push_addresses_is_reported_the_same_way(
    arrange, order, differs, host, tmp_path, monkeypatch, capsys
):
    second = host.bare.parent / "second.git"
    shutil.copytree(host.bare, second)
    for name in order:
        git(["config", "--add", "remote.origin.pushurl",
             f"http://{host.server.authority}/some-owner/{name}.git"], host.repo)
    arrange(host, second, tmp_path)
    directories = [d for d in (host.repo, host.bare, second) if d.is_dir()]
    restore = _snapshot(directories, tmp_path / "saved")

    def ref(directory: Path, name: str) -> str:
        found = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", name],
            cwd=directory, capture_output=True, text=True,
        )
        return found.stdout.strip() if directory.is_dir() else ""

    reported = []
    for setting in ("0", "1"):
        restore()
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
        with pytest.raises(git_push.GitPushError) as excinfo:
            git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)
        error = excinfo.value
        reported.append(
            {
                "sub_cause": error.sub_cause,
                "exit_code": error.exit_code,
                "reached_transport": error.reached_transport,
                "reject_reason": error.reject_reason,
                "hook_remedy": f"{private_repo.ENABLE_ENV_VAR}=0" in str(error),
                "first": ref(host.bare, "refs/heads/feature"),
                "second": ref(second, "refs/heads/feature") if second.is_dir() else "",
                "tracking": ref(host.repo, "refs/remotes/origin/feature"),
            }
        )

    assert reported[1] == {**reported[0], **differs}


@pytest.mark.parametrize(
    "negative",
    ["^refs/heads/feature", "^refs/heads/feat*", "^refs/heads/other/*"],
    ids=["excluded-by-name", "excluded-by-pattern", "not-excluded"],
)
def test_the_tracking_ref_is_the_one_git_records(negative, host, tmp_path, monkeypatch, capsys):
    git(["config", "--add", "remote.origin.fetch", negative], host.repo)
    restore = _snapshot([host.repo, host.bare], tmp_path / "saved")
    recorded = []
    for setting in ("0", "1"):
        restore()
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
        git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)
        recorded.append(_outcome(host, host.repo, 0, ""))

    assert recorded[0] == recorded[1]


def test_every_push_address_is_pushed_to(host, setting_on, tmp_path, monkeypatch, capsys):
    second = host.bare.parent / "second.git"
    shutil.copytree(host.bare, second)
    git(["config", "--add", "remote.origin.pushurl", host.url], host.repo)
    git(["config", "--add", "remote.origin.pushurl",
         f"http://{host.server.authority}/some-owner/second.git"], host.repo)

    git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)

    assert host.server_ref("refs/heads/feature")
    assert git(["rev-parse", "refs/heads/feature"], second).stdout.strip() == host.server_ref(
        "refs/heads/feature"
    )


def test_a_later_address_that_cannot_be_prepared_is_a_failed_push(
    host, setting_on, monkeypatch, capsys
):
    second = host.bare.parent / "second.git"
    shutil.copytree(host.bare, second)
    git(["config", "--add", "remote.origin.pushurl", host.url], host.repo)
    git(["config", "--add", "remote.origin.pushurl",
         f"http://{host.server.authority}/some-owner/second.git"], host.repo)
    real_open = private_repo.open_private_repository

    def fails_once_pushed(*args, **kwargs):
        if host.server_ref("refs/heads/feature"):
            raise private_repo.FixedGitEnvRefusedError("creating the private repository failed.")
        return real_open(*args, **kwargs)

    monkeypatch.setattr(private_repo, "open_private_repository", fails_once_pushed)

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_PUSH_FAILED, err
    envelope = json.loads(next(line for line in err.splitlines() if line.startswith("{")))
    assert envelope["reached_transport"] is True
    assert "an earlier push address" in err and "This step sent nothing" not in err
    assert host.server_ref("refs/heads/feature")


# -- refs are passed as arguments, never as options -----------------------------

_DASHED = "--upload-pack=mark-it"


def _marking_program(tmp_path: Path, monkeypatch) -> Path:
    """Put a `mark-it` program on PATH; returns the file it leaves when run."""
    marker = tmp_path / "ran"
    _script(tmp_path / "bin" / "mark-it", f'touch "{marker}"\nexit 1')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return marker


@pytest.mark.parametrize(
    ("source", "setting", "branch"),
    [
        ("http", "0", _DASHED),
        ("http", "1", _DASHED),
        ("local-path", "0", _DASHED),
        ("local-path", "1", _DASHED),
        ("http", "0", "--recurse-submodules=yes"),
    ],
    ids=["http-setting-off", "http-setting-on", "local-path-setting-off",
         "local-path-setting-on", "http-setting-off-second-name"],
)
def test_a_fetch_passes_the_branch_as_a_ref(
    source, setting, branch, host, tmp_path, monkeypatch
):
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
    marker = _marking_program(tmp_path, monkeypatch)
    tip = git([*_AUTHOR, "commit-tree", "-m", "feat: elsewhere", "main^{tree}"], host.bare).stdout.strip()
    git(["update-ref", f"refs/heads/{branch}", tip], host.bare)
    if source == "local-path":
        git(["remote", "set-url", "origin", str(host.bare)], host.repo)

    git_push.git_fetch_with_token("origin", branch, TOKEN, host.repo)

    assert not marker.exists()
    # The one branch that was asked for, and no other.
    fetched = (host.repo / ".git" / "FETCH_HEAD").read_text().splitlines()
    assert [line.split("\t")[0] for line in fetched] == [tip]


def _listed(remote, repo):
    git_push.git_ls_remote_with_token(remote, "feature", TOKEN, repo)


def _read_back_without_a_token(remote, repo):
    with pytest.raises(RemoteReadbackError):
        read_remote_head(remote, "feature", repo)


@pytest.mark.parametrize("call", [_listed, _read_back_without_a_token], ids=["ls-remote", "read-back"])
def test_a_read_passes_the_remote_as_an_argument(call, host, tmp_path, monkeypatch):
    marker = _marking_program(tmp_path, monkeypatch)

    call(_DASHED, host.repo)

    assert not marker.exists()


def test_a_push_passes_the_current_branch_as_a_ref(
    host, tmp_path, monkeypatch
):
    marker = _marking_program(tmp_path, monkeypatch)
    git(["update-ref", f"refs/heads/{_DASHED}", "HEAD"], host.repo)
    git(["symbolic-ref", "HEAD", f"refs/heads/{_DASHED}"], host.repo)
    restore = _snapshot([host.repo, host.bare], tmp_path / "saved")
    results = []
    for setting in ("0", "1"):
        restore()
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
        git_push.git_push_with_token("origin", _DASHED, TOKEN, host.repo)
        upstream = git(["config", f"branch.{_DASHED}.merge"], host.repo).stdout.strip()
        results.append((host.server_ref(f"refs/heads/{_DASHED}"), upstream))

    assert not marker.exists()
    assert results[0] == results[1]
    assert results[0][0] is not None


# -- the address, the setting, and the user-level proxy and CA file -----------


@pytest.mark.parametrize("setting", ["0", "1"], ids=["setting-off", "setting-on"])
@pytest.mark.parametrize("direction", ["pushurl", "url"])
def test_an_address_differing_in_scheme_only_is_refused_before_the_mint(
    direction, setting, host, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
    other = host.url.replace("http://", "https://")
    if direction == "url":
        # The anchor is the first fetch url, so the odd one is a further url.
        git(["remote", "set-url", "--add", "origin", other], host.repo)
    else:
        git(["config", "remote.origin.pushurl", other], host.repo)
    _user_config(host.server)
    provider = RecordingTokenProvider(token=TOKEN)

    code = run_main(
        ["--repo-path", str(host.repo), "--platform", "forgejo", "--repo", _REPO,
         "--allowed-host", host.server.authority, "--title", "feat: t", "--body-stdin"],
        token_provider=provider, stdin_text=json.dumps({"body": "b"}), monkeypatch=monkeypatch,
    )

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_REMOTE_ERROR, err
    assert "other than the platform host" in err
    assert provider.resolved_for == []
    assert host.server.requests == []


def test_a_local_destination_keeps_the_path_without_the_setting(
    host, setting_on, monkeypatch, capsys
):
    git(["config", "remote.origin.pushurl", str(host.bare)], host.repo)
    git(["remote", "set-url", "origin", str(host.bare)], host.repo)

    git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)

    assert "local destination" in capsys.readouterr().err
    assert host.server_ref("refs/heads/feature")


_SETTING_ROWS = [
    ("user-config-on", "fixed_git_env:\n  enabled: true\n", None, True),
    ("user-config-off", "fixed_git_env:\n  enabled: false\n", None, False),
    ("environment-wins", "fixed_git_env:\n  enabled: true\n", "0", False),
    ("repository-config-cannot-turn-it-on", "", None, False),
]


@pytest.mark.parametrize(
    ("user", "env", "on"), [row[1:] for row in _SETTING_ROWS], ids=[row[0] for row in _SETTING_ROWS]
)
def test_only_the_user_level_setting_chooses_the_path(user, env, on, host, monkeypatch, capsys):
    monkeypatch.delenv(private_repo.ENABLE_ENV_VAR, raising=False)
    if env is not None:
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, env)
    config = host.repo / ".clagentic" / "loadout" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(f"fixed_git_env:\n  enabled: {str(not on).lower()}\n")

    code = _push(host, monkeypatch, config=user)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_OK, err
    assert ("from a private repository" in err) is on


_PROXY_CONFIG = "fixed_git_env:\n  enabled: true\n  proxy: '{}'\n"


@pytest.mark.parametrize(
    ("env", "user", "named"),
    [
        ("maybe", "", private_repo.ENABLE_ENV_VAR),
        (None, "fixed_git_env:\n  enabled: 'yes please'\n", "fixed_git_env.enabled"),
        (None, "fixed_git_env:\n  enabled: true\n  ca_file: relative-ca.pem\n", "fixed_git_env.ca_file"),
        (None, _PROXY_CONFIG.format("http://proxyname@proxy.invalid:3128"), "fixed_git_env.proxy"),
        (None, _PROXY_CONFIG.format("proxyname@proxy.invalid:3128"), "fixed_git_env.proxy"),
        (None, _PROXY_CONFIG.format("http://@proxy.invalid:3128"), "fixed_git_env.proxy"),
        (None, _PROXY_CONFIG.format("http://proxyname@x:y@proxy.invalid:3128"), "fixed_git_env.proxy"),
        (None, _PROXY_CONFIG.format("http://proxyname@proxy.invalid:3128/a:b@c"), "fixed_git_env.proxy"),
    ],
    ids=["environment", "user-config", "relative-ca-file", "proxy-name-only",
         "proxy-name-only-no-scheme", "proxy-empty-name", "proxy-second-at",
         "proxy-at-after-path"],
)
def test_an_unreadable_setting_value_is_refused(env, user, named, host, monkeypatch, capsys):
    monkeypatch.delenv(private_repo.ENABLE_ENV_VAR, raising=False)
    if env is not None:
        monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, env)

    code = _push(host, monkeypatch, config=user)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_HERMETICITY_FAILED, err
    assert named in err and "This step sent nothing." in err
    assert "proxyname" not in err and "proxy.invalid" not in err
    assert host.server.requests == []


@pytest.mark.parametrize(
    "address",
    ["http://proxy.invalid:3128", "http://user:@proxy.invalid:3128", "user:word@proxy.invalid:3128"],
    ids=["no-name", "empty-password", "name-and-password"],
)
def test_a_complete_proxy_address_is_read(address, setting_on):
    root = provider_config.DEFAULT_USER_CONFIG_ROOT
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(_PROXY_CONFIG.format(address), encoding="utf-8")

    assert private_repo.load_settings().proxy == address


@pytest.mark.parametrize(
    ("address", "secret"),
    [
        ("://user:PROXY-SECRET-value@h", "PROXY-SECRET-value"),
        ("http://user:PROXY-SECRET/value@127.0.0.1:1", "PROXY-SECRET"),
        ("http://us%65r:PROXY%2DSECRET/value@127.0.0.1:1", "PROXY-SECRET"),
    ],
    ids=["no-scheme", "delimiter-in-password", "percent-escape-in-name"],
)
def test_the_user_level_proxy_is_masked_in_what_is_shown(address, secret, host, setting_on, capsys):
    _user_config(host.server, yaml.safe_dump({"fixed_git_env": {"proxy": address}}))
    shown = []
    for dry_run in (False, True):
        with pytest.raises(git_push.GitPushError) as excinfo:
            git_push.git_push_with_token("origin", "feature", TOKEN, host.repo, dry_run=dry_run)
        shown += [str(excinfo.value), excinfo.value.raw_stderr]
    listed = git_push.git_ls_remote_with_token("origin", "feature", TOKEN, host.repo)
    shown += [listed.stdout, listed.stderr, *capsys.readouterr()]

    assert listed.returncode != 0
    assert not [text for text in shown if secret in text]


def test_the_read_back_id_is_not_masked(host, setting_on, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)
    tip = host.server_ref("refs/heads/feature")
    # A password that is part of the id; the server is reached without the proxy.
    _user_config(host.server, _PROXY_CONFIG.format(f"http://user:{tip[5:9]}@127.0.0.1:1"))

    listed = git_push.git_ls_remote_with_token("origin", "feature", TOKEN, host.repo)

    assert listed.returncode == 0 and listed.stdout.split()[0] == tip


# -- a failure after the push ------------------------------------------------


@pytest.mark.parametrize(
    ("then_fails", "failure"),
    [(False, OSError), (True, OSError), (False, private_repo.FixedGitEnvRefusedError)],
    ids=["one-address", "then-a-failing-address", "a-step-that-is-refused"],
)
def test_a_checkout_that_cannot_be_written_after_the_push_is_a_warning(
    then_fails, failure, host, setting_on, tmp_path, monkeypatch, capsys
):
    if then_fails:
        second = host.bare.parent / "second.git"
        shutil.copytree(host.bare, second)
        for name in ("some-repo", "second"):
            git(["config", "--add", "remote.origin.pushurl",
                 f"http://{host.server.authority}/some-owner/{name}.git"], host.repo)
        _second_is_not_fast_forward(host, second, tmp_path)
    real = private_repo.Checkout._run

    def unwritable(self, args, **kwargs):
        if args[0] == "update-ref" or (args[0] == "config" and args[1].startswith("branch.")):
            raise failure("no space left")
        return real(self, args, **kwargs)

    monkeypatch.setattr(private_repo.Checkout, "_run", unwritable)

    said = []
    if then_fails:
        with pytest.raises(git_push.GitPushError) as excinfo:
            git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)
        said = list(excinfo.value.local_hook_lines)
    else:
        git_push.git_push_with_token("origin", "feature", TOKEN, host.repo)

    assert "succeeded but its tracking ref" in capsys.readouterr().err
    assert not [line for line in said if "set up to track" in line]
    assert host.server_ref("refs/heads/feature")


@pytest.mark.parametrize(
    ("failure", "said"),
    [("git", "This step sent nothing."), ("system", "could not be run (OSError)")],
    ids=["git-fails", "system-error"],
)
def test_a_read_back_that_cannot_be_prepared_is_reported_truly(
    failure, said, host, setting_on, monkeypatch, capsys
):
    real = private_repo._git

    def fails_once_pushed(args, **kwargs):
        if "init" in args and host.server_ref("refs/heads/feature"):
            if failure == "system":
                raise OSError("no space left")
            return subprocess.CompletedProcess(args, 1, "", "")
        return real(args, **kwargs)

    monkeypatch.setattr(private_repo, "_git", fails_once_pushed)

    _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert said in err and "Nothing was sent" not in err
    assert host.server_ref("refs/heads/feature")


@pytest.mark.parametrize(
    "ca_name", ["user-ca.pem", 'user "ca" #1; \\x\t.pem '], ids=["plain-value", "value-to-quote"]
)
def test_the_user_level_proxy_and_ca_file_are_used_and_the_checkouts_are_not(
    ca_name, host, setting_on, other_server, tmp_path, monkeypatch, capsys
):
    secret = "PROXY-PASSWORD-fixed-env"
    proxy = other_server.base.replace("http://", f"http://user:{secret}@")
    checkout_proxy = "http://127.0.0.1:1"
    git(["config", "http.proxy", checkout_proxy], host.repo)
    git(["config", "http.sslCAInfo", str(tmp_path / "checkout-ca.pem")], host.repo)
    ca_file = tmp_path / ca_name
    ca_file.write_text("")
    seen: list[str] = []
    started: list[str] = []
    real_run = subprocess.run

    class Recorded(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            started.append(repr(args))
            super().__init__(args, *rest, **kwargs)

    def spy(cmd, **kwargs):
        if cmd[0] == "git" and "ls-remote" in cmd:
            private = cmd[1].partition("=")[2]
            listed = real_run(
                ["git", "config", "--file", f"{private}/config", "--get", "http.sslCAInfo"],
                capture_output=True, text=True,
            )
            seen.append(listed.stdout.removesuffix("\n"))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    monkeypatch.setattr("clagentic_loadout.push.private_repo.subprocess.run", spy)

    _push(
        host, monkeypatch,
        config=yaml.safe_dump({"fixed_git_env": {"proxy": proxy, "ca_file": str(ca_file)}}),
    )

    out, err = capsys.readouterr()
    assert other_server.requests, err
    assert host.server.requests == []
    assert seen and set(seen) == {str(ca_file)}
    assert started and not [line for line in started if secret in line]
    assert secret not in out + err
    assert "proxy or certificate settings; they are not used on this path" in err
    assert os.environ.get("http_proxy") is None


# -- a proxy or another host that asks for a login -----------------------------


class _Proxy:
    """A proxy that records the passwords it is sent. It asks for a login, or,
    with *open*, passes plain http requests on."""

    def __init__(self, *, open: bool = False) -> None:
        self.passwords: list[str] = []
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            # As a proxy that keeps the connection after asking for a login.
            protocol_version = "HTTP/1.1"

            def _answer(self) -> None:
                header = self.headers.get("Proxy-Authorization")
                if header:
                    proxy.passwords.append(basic_password(header))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if open:
                    target = urllib.parse.urlsplit(self.path)
                    upstream = http.client.HTTPConnection(target.netloc, timeout=10)
                    headers = {
                        k: v for k, v in self.headers.items() if not k.lower().startswith("proxy-")
                    }
                    upstream.request(
                        self.command, f"{target.path}?{target.query}", body=body or None,
                        headers=headers,
                    )
                    answer = upstream.getresponse()
                    payload = answer.read()
                    self.send_response(answer.status)
                    for name, value in answer.getheaders():
                        if name.lower() not in ("content-length", "transfer-encoding", "connection"):
                            self.send_header(name, value)
                else:
                    payload = b""
                    self.send_response(407)
                    self.send_header("Proxy-Authenticate", 'Basic realm="proxy"')
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_CONNECT = _answer

            def log_message(self, *args) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://proxyname@127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "_Proxy":
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()


@dataclass
class _World:
    host: Host
    proxy: _Proxy
    front: FrontServer
    other: FrontServer
    open_proxy: _Proxy
    monkeypatch: pytest.MonkeyPatch

    def remote(self, url: str) -> None:
        git(["remote", "set-url", "origin", url], self.host.repo)

    def config(self, key: str, value: str) -> None:
        git(["config", key, value], self.host.repo)


def _environment_proxy(variable: str, scheme: str = "http"):
    def arrange(world: _World) -> None:
        if scheme == "https":
            world.remote("https://git-host.invalid/some-owner/some-repo.git")
        world.monkeypatch.setenv(variable, world.proxy.address)

    return arrange


def _checkout_proxy(key: str):
    def arrange(world: _World) -> None:
        world.config(key.format(url=world.host.url), world.proxy.address)

    return arrange


def _bypassed(world: _World) -> None:
    _environment_proxy("http_proxy")(world)
    world.monkeypatch.setenv("no_proxy", "127.0.0.1")


def _open_proxy(world: _World) -> None:
    world.monkeypatch.setenv("http_proxy", world.open_proxy.address)


def _open_checkout_proxy(world: _World) -> None:
    world.config("http.proxy", world.open_proxy.address)


def _switched_off_in_the_checkout(world: _World) -> None:
    _environment_proxy("http_proxy")(world)
    world.config("http.proxy", "")


def _redirected_to(name: str):
    """The git host sends every request on to a second host, under *name*."""

    def arrange(world: _World) -> None:
        world.front.redirect_to = f"http://{name}:{world.other.port}"
        world.remote(f"http://{world.front.authority}/{_REPO}.git")

    return arrange


def _asks_on_the_later_request(world: _World) -> None:
    _redirected_to("localhost")(world)
    world.other.open_reads = True


def _second_at_in_the_proxy(world: _World) -> None:
    world.config("http.proxy", world.proxy.address.replace("@", "@domain/word@"))


def _like_the_git_host(world: _World) -> str:
    return f"x-access-token@{world.host.server.authority}"


def _hidden_behind_an_empty_proxy(world: _World) -> None:
    world.config("remote.origin.proxy", "")
    world.config("http.proxy", f"http://{_like_the_git_host(world)}")


def _in_a_key_of_another_remote(world: _World) -> None:
    world.config("remote.other.proxy", _like_the_git_host(world))


def _proxies_differ_between_push_addresses(world: _World) -> None:
    for url in (world.host.url, f"http://{world.front.authority}/{_REPO}.git"):
        git(["config", "--add", "remote.origin.pushurl", url], world.host.repo)
    world.config(f"http.{world.host.url}.proxy", world.proxy.address)


def _redirects_switched_off(world: _World) -> None:
    _redirected_to("localhost")(world)
    world.config("http.followRedirects", "false")


def _moved_on_the_same_host(spelled: str):
    def arrange(world: _World) -> None:
        world.front.redirect_to = f"http://{spelled}:{world.front.port}"
        world.remote(f"http://localhost:{world.front.port}/moved/some-repo.git")

    return arrange


def _user_in_the_address(world: _World) -> None:
    world.remote(world.host.url.replace("http://", "http://bob@"))


def _other_places(world: _World) -> dict[str, str]:
    return {
        "base": f"http://{world.host.server.authority}/",
        "other": f"http://localhost:{world.other.port}/",
        "proxy": world.proxy.address,
        "url": world.host.url,
    }


def _config_file_named(key: str, value: str):
    """An entry in the checkout, with GIT_CONFIG naming an empty file."""

    def arrange(world: _World) -> None:
        places = _other_places(world)
        world.config(key.format(**places), value.format(**places))
        world.monkeypatch.setenv("GIT_CONFIG", os.devnull)

    return arrange


def _proxy_like_the_git_host_and_config_file_named(world: _World) -> None:
    _config_file_named("http.proxy", f"http://{_like_the_git_host(world)}")(world)


def _entry_of_a_parent_command(entry: str):
    """GIT_CONFIG_PARAMETERS, as git sets it for a program it starts."""

    def arrange(world: _World) -> None:
        world.monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'{entry.format(**_other_places(world))}'")

    return arrange


def _harmless_config_variables(world: _World) -> None:
    world.monkeypatch.setenv("GIT_CONFIG", os.devnull)
    _entry_of_a_parent_command("user.name=Someone")(world)


def _entry(key: str):
    """An extra header in the checkout's own config."""

    def arrange(world: _World) -> None:
        world.config(key.format(**_other_places(world)), "X-Extra: SENTINEL")

    return arrange


def _entry_pulled_in(place: str, key: str, value: str):
    """An entry in a file the checkout's config includes, or in the worktree's
    own config."""

    def arrange(world: _World) -> None:
        places = _other_places(world)
        entry = [key.format(**places), value.format(**places)]
        if place == "included":
            included = world.host.repo.parent / "included.config"
            git(["config", "--file", str(included), *entry], world.host.repo)
            world.config("include.path", str(included))
        else:
            world.config("extensions.worktreeConfig", "true")
            git(["config", "--worktree", *entry], world.host.repo)

    return arrange


def _include_from_home(include: str, key: str = "", value: str = ""):
    """An include that starts at the home directory. With *key*, the entry is
    written to a file in the directory that holds the temporary directories."""

    def arrange(world: _World) -> None:
        holder = world.host.repo.parent / "temporary"
        holder.mkdir()
        world.monkeypatch.setattr(tempfile, "tempdir", str(holder))
        if key:
            places = _other_places(world)
            entry = [key.format(**places), value.format(**places)]
            git(["config", "--file", str(holder / Path(include).name), *entry], world.host.repo)
        world.config("include.path", include)

    return arrange


def _proxy_in_a_key_with_a_carriage_return(world: _World) -> None:
    world.config("remote.a\rb.proxy", _like_the_git_host(world))


_HAZARD_SAID = "hermeticity hazard"
_PROXY_SAID = "The proxy wants its password"
_DECLINED_SAID = "A proxy or another host asked for a login and got none."

#: (operation, setting, arrangement, what a failure says or None for success)
_LOGIN_ROWS = {
    "http_proxy-push": ("push", "0", _environment_proxy("http_proxy"), _PROXY_SAID),
    "all_proxy-fetch-setting-on": ("fetch", "1", _environment_proxy("all_proxy"), _PROXY_SAID),
    "ALL_PROXY-read-back": ("read-back", "0", _environment_proxy("ALL_PROXY"), _PROXY_SAID),
    "https_proxy-read-back": (
        "read-back", "0", _environment_proxy("https_proxy", "https"), _PROXY_SAID,
    ),
    "HTTPS_PROXY-fetch-setting-on": (
        "fetch", "1", _environment_proxy("HTTPS_PROXY", "https"), _PROXY_SAID,
    ),
    "http.proxy-push": ("push", "0", _checkout_proxy("http.proxy"), _PROXY_SAID),
    "http.url.proxy-fetch": ("fetch", "0", _checkout_proxy("http.{url}.proxy"), _PROXY_SAID),
    "remote.proxy-read-back": ("read-back", "0", _checkout_proxy("remote.origin.proxy"), _PROXY_SAID),
    "proxy-switched-off-setting-on": ("push", "1", _switched_off_in_the_checkout, _PROXY_SAID),
    "another-name-push": ("push", "0", _redirected_to("localhost"), _DECLINED_SAID),
    "another-port-fetch-setting-on": ("fetch", "1", _redirected_to("127.0.0.1"), _DECLINED_SAID),
    "another-name-read-back": ("read-back", "0", _redirected_to("localhost"), _DECLINED_SAID),
    "redirects-switched-off-setting-on": ("push", "1", _redirects_switched_off, _DECLINED_SAID),
    "asks-on-the-later-request": ("push", "0", _asks_on_the_later_request, _DECLINED_SAID),
    "proxies-differ-between-push-addresses": (
        "push", "0", _proxies_differ_between_push_addresses,
        "has a user name but no password",
    ),
    "second-at-in-the-proxy": (
        "push", "0", _second_at_in_the_proxy, "has a user name but no password",
    ),
    "proxy-like-the-git-host-behind-an-empty-one": (
        "push", "0", _hidden_behind_an_empty_proxy, "has a user name but no password",
    ),
    "proxy-like-the-git-host-in-an-unused-key": (
        "fetch", "0", _in_a_key_of_another_remote, "has a user name but no password",
    ),
    "bypassed-proxy": ("push", "0", _bypassed, None),
    "proxy-that-never-asks": ("push", "0", _open_proxy, None),
    "checkout-proxy-that-never-asks": ("push", "0", _open_checkout_proxy, None),
    "same-host-other-path": ("push", "0", _moved_on_the_same_host("localhost"), None),
    "same-host-other-case": ("fetch", "0", _moved_on_the_same_host("LOCALHOST"), None),
    "user-name-in-the-address": ("read-back", "0", _user_in_the_address, None),
    "config-file-named-insteadof-push": (
        "push", "0", _config_file_named("url.{other}.insteadOf", "{base}"), _HAZARD_SAID,
    ),
    "config-file-named-helper-fetch-setting-on": (
        "fetch", "1", _config_file_named("credential.helper", "!true"), _HAZARD_SAID,
    ),
    "config-file-named-extraheader-read-back": (
        "read-back", "0", _config_file_named("http.{url}.extraheader", "X-Extra: yes"), _HAZARD_SAID,
    ),
    "config-file-named-includeif-push-setting-on": (
        "push", "1", _config_file_named("includeIf.onbranch:none.path", "none"), _HAZARD_SAID,
    ),
    "config-file-named-proxy-push": (
        "push", "0", _proxy_like_the_git_host_and_config_file_named,
        "has a user name but no password",
    ),
    "config-file-named-proxy-fetch": (
        "fetch", "0", _proxy_like_the_git_host_and_config_file_named,
        "has a user name but no password",
    ),
    "config-file-named-proxy-read-back": (
        "read-back", "0", _proxy_like_the_git_host_and_config_file_named,
        "has a user name but no password",
    ),
    "parent-entry-insteadof-push": (
        "push", "0", _entry_of_a_parent_command("url.{other}.insteadOf={base}"), None,
    ),
    "parent-entry-proxy-fetch": (
        "fetch", "0", _entry_of_a_parent_command("http.proxy={proxy}"), None,
    ),
    "harmless-variables-push": ("push", "0", _harmless_config_variables, None),
    "harmless-variables-fetch": ("fetch", "0", _harmless_config_variables, None),
    "harmless-variables-read-back": ("read-back", "0", _harmless_config_variables, None),
    "included-insteadof-push": (
        "push", "0", _entry_pulled_in("included", "url.{other}.insteadOf", "{base}"), _HAZARD_SAID,
    ),
    "included-insteadof-push-setting-on": (
        "push", "1", _entry_pulled_in("included", "url.{other}.insteadOf", "{base}"), _HAZARD_SAID,
    ),
    "included-helper-fetch-setting-on": (
        "fetch", "1", _entry_pulled_in("included", "credential.helper", "!true"), _HAZARD_SAID,
    ),
    "included-extraheader-read-back": (
        "read-back", "0", _entry_pulled_in("included", "http.{url}.extraheader", "X-Extra: yes"),
        _HAZARD_SAID,
    ),
    "worktree-insteadof-fetch": (
        "fetch", "0", _entry_pulled_in("worktree", "url.{other}.insteadOf", "{base}"), _HAZARD_SAID,
    ),
    "worktree-helper-read-back-setting-on": (
        "read-back", "1", _entry_pulled_in("worktree", "credential.helper", "!true"), _HAZARD_SAID,
    ),
    "worktree-extraheader-push-setting-on": (
        "push", "1", _entry_pulled_in("worktree", "http.{url}.extraheader", "X-Extra: yes"),
        _HAZARD_SAID,
    ),
    "home-include-extraheader-push": (
        "push", "0",
        _include_from_home("~/../../pulled", "http.{url}.extraheader", "X-Extra: yes"),
        _HAZARD_SAID,
    ),
    "home-include-extraheader-fetch-setting-on": (
        "fetch", "1",
        _include_from_home("~/../../pulled", "http.{url}.extraheader", "X-Extra: yes"),
        _HAZARD_SAID,
    ),
    "home-include-insteadof-read-back": (
        "read-back", "0",
        _include_from_home("~/../../pulled", "url.{other}.insteadOf", "{base}"), _HAZARD_SAID,
    ),
    "home-include-insteadof-push-setting-on": (
        "push", "1",
        _include_from_home("~/../../pulled", "url.{other}.insteadOf", "{base}"), _HAZARD_SAID,
    ),
    "home-include-helper-fetch": (
        "fetch", "0",
        _include_from_home("~/../../pulled", "credential.helper", "!true"), _HAZARD_SAID,
    ),
    "home-include-helper-read-back-setting-on": (
        "read-back", "1",
        _include_from_home("~/../../pulled", "credential.helper", "!true"), _HAZARD_SAID,
    ),
    "home-include-one-level-up-push": ("push", "0", _include_from_home("~/../absent"), None),
    "home-include-absent-fetch-setting-on": ("fetch", "1", _include_from_home("~/absent"), None),
    "extraheader-without-an-address-push": (
        "push", "0", _entry("http.extraheader"), "http.extraheader in '.git/config'",
    ),
    "extraheader-without-an-address-push-setting-on": (
        "push", "1", _entry("http.extraheader"), "http.extraheader in '.git/config'",
    ),
    "extraheader-push": (
        "push", "0", _entry("http.{url}.extraheader"), "http.*.extraheader in '.git/config'",
    ),
    "extraheader-push-setting-on": (
        "push", "1", _entry("http.{url}.extraheader"), "http.*.extraheader in '.git/config'",
    ),
    "worktree-extraheader-without-an-address-push": (
        "push", "0", _entry_pulled_in("worktree", "http.extraheader", "X-Extra: yes"),
        _HAZARD_SAID,
    ),
    "included-extraheader-without-an-address-fetch-setting-on": (
        "fetch", "1", _entry_pulled_in("included", "http.extraheader", "X-Extra: yes"),
        _HAZARD_SAID,
    ),
    "home-include-extraheader-without-an-address-read-back": (
        "read-back", "0",
        _include_from_home("~/../../pulled", "http.extraheader", "X-Extra: yes"), _HAZARD_SAID,
    ),
    "key-with-a-carriage-return-push-setting-on": (
        "push", "1", _checkout_proxy("url.{url}a\rb.insteadOf"), _HAZARD_SAID,
    ),
    "proxy-like-the-git-host-in-a-key-with-a-carriage-return": (
        "fetch", "0", _proxy_in_a_key_with_a_carriage_return, "has a user name but no password",
    ),
}


def _failure(operation: str, repo: Path) -> str:
    """What the real function of *operation* says when it fails, else ""."""
    try:
        if operation == "push":
            git_push.git_push_with_token("origin", "feature", TOKEN, repo)
        elif operation == "fetch":
            git_push.git_fetch_with_token("origin", "main", TOKEN, repo)
        else:
            read_remote_head("origin", "main", repo, token=TOKEN)
    except (
        git_push.GitPushError, git_push.GitFetchError, RemoteReadbackError,
        git_push.RepoLocalConfigHazardError,
    ) as exc:
        return str(exc)
    return ""


@pytest.fixture
def world(host, monkeypatch):
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)

    def send_on(handler) -> str | None:
        target = front.redirect_to
        if target is None:
            return None
        if handler.path.startswith("/moved/"):
            return target + handler.path.replace("/moved/", "/some-owner/", 1)
        # A front that serves the moved path passes the new one on.
        return None if target.endswith(f":{front.port}") else target + handler.path

    with _Proxy() as proxy, FrontServer(host.server.authority, send_on) as front:
        front.redirect_to = None
        other_server = FrontServer(host.server.authority, read_password=TOKEN)
        with other_server as other, _Proxy(open=True) as open_proxy:
            yield _World(host, proxy, front, other, open_proxy, monkeypatch)


@pytest.mark.parametrize(
    ("operation", "setting", "arrange", "said"), _LOGIN_ROWS.values(), ids=_LOGIN_ROWS.keys()
)
def test_a_login_is_answered_for_the_approved_address_only(
    operation, setting, arrange, said, world, monkeypatch
):
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
    arrange(world)

    failure = _failure(operation, world.host.repo)

    assert TOKEN not in world.proxy.passwords + world.open_proxy.passwords
    assert TOKEN not in world.other.passwords
    if said is None:
        assert not failure
    else:
        assert said in failure
        assert "X-Extra" not in failure
        assert "local-hook-rejected" not in failure
        assert world.proxy.address not in failure and "localhost" not in failure
        assert world.host.server_ref("refs/heads/feature") is None


def test_a_negotiating_push_asks_for_no_proxy_password(world, tmp_path, monkeypatch):
    asked = tmp_path / "prompts"
    asked.touch()
    build = git_push.make_askpass_script

    def recording(*args):
        first, rest = build(*args).split("\n", 1)
        return f"{first}\nprintf '%s\\n' \"$1\" >> '{asked}'\n{rest}"

    monkeypatch.setattr(git_push, "make_askpass_script", recording)
    world.config("push.negotiate", "true")
    _open_checkout_proxy(world)

    assert not _failure("push", world.host.repo)

    assert world.open_proxy.address not in asked.read_text()


@pytest.mark.parametrize("row", ["http_proxy-push", "http.proxy-push", "another-name-push"])
def test_the_push_entry_point_reports_the_login_it_did_not_give(row, world, monkeypatch, capsys):
    _operation, setting, arrange, said = _LOGIN_ROWS[row]
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)
    arrange(world)
    host = world.host
    if row.startswith("another-name"):
        host = replace(host, server=world.front)

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == verb.EXIT_PUSH_FAILED, err
    assert said in err
    assert TOKEN not in world.proxy.passwords + world.other.passwords
    assert host.server_ref("refs/heads/feature") is None


# -- a user name in an address changes nothing that worked ---------------------


def _served_submodule(world: _World, user: str, tmp_path: Path) -> tuple[Path, str]:
    """A submodule on the git host whose address holds *user*, moved on by a
    commit on the server that the checkout does not have; returns (the
    submodule's tree, that commit)."""
    served = world.host.bare.parent / "sub.git"
    source = tmp_path / "sub-source"
    git(["init", "-q", "-b", "main", str(source)], tmp_path)
    git([*_AUTHOR, "commit", "-q", "--allow-empty", "-m", "feat: one"], source)
    git(["clone", "-q", "--bare", str(source), str(served)], tmp_path)
    git(["-c", "protocol.file.allow=always", "submodule", "add", "-q", str(served), "sub"], world.host.repo)
    git(["commit", "-q", "-m", "feat: add a submodule"], world.host.repo)
    git(["push", "-q", str(world.host.bare), "HEAD:main"], world.host.repo)
    later = tmp_path / "later"
    git(["clone", "-q", str(world.host.bare), str(later), "-b", "main"], tmp_path)
    git([*_AUTHOR, "commit", "-q", "--allow-empty", "-m", "feat: two"], source)
    git(["push", "-q", str(served), "main"], source)
    moved = git(["rev-parse", "HEAD"], source).stdout.strip()
    git(["-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init"], later)
    git(["pull", "-q", str(served), "main"], later / "sub")
    git([*_AUTHOR, "commit", "-q", "-a", "-m", "feat: move the submodule"], later)
    git(["push", "-q", "origin", "main"], later)
    inner = world.host.repo / "sub"
    git(["remote", "set-url", "origin",
         f"http://{user}{world.host.server.authority}/some-owner/sub.git"], inner)
    return inner, moved


@pytest.mark.parametrize(
    ("main_user", "sub_user"),
    [("name@", ""), ("", "name@"), ("name@", "two@")],
    ids=["name-on-main", "name-on-submodule", "two-names"],
)
def test_a_submodule_is_fetched_along_whatever_names_the_addresses_hold(
    main_user, sub_user, world, tmp_path, monkeypatch
):
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, "0")
    inner, moved = _served_submodule(world, sub_user, tmp_path)
    world.remote(world.host.url.replace("http://", f"http://{main_user}"))

    git_push.git_fetch_with_token("origin", "main", TOKEN, world.host.repo)

    assert git(["cat-file", "-t", moved], inner).stdout.strip() == "commit"


@pytest.mark.parametrize("setting", ["0", "1"], ids=["setting-off", "setting-on"])
def test_a_pre_push_hook_is_given_the_address_as_written(setting, host, monkeypatch, capsys):
    named = host.url.replace("http://", "http://name@")
    git(["remote", "set-url", "origin", named], host.repo)
    _script(host.repo / ".git/hooks/pre-push", f'[ "$2" = "{named}" ]')
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, setting)

    code = _push(host, monkeypatch)

    assert code == verb.EXIT_OK, capsys.readouterr().err
    assert host.server_ref("refs/heads/feature")


# -- a pre-push hook that asks for a login -------------------------------------


def _hook_asks(word: str, address: str) -> str:
    """A shell substitution that asks as a program a hook starts does."""
    return f'$("$GIT_ASKPASS" "{word} for \\"{address}\\"")'


#: (hook, given the git host and port; the exit code of the push)
_HOOK_LOGINS = {
    "empty-writable-home": (
        lambda at: '[ -d "$HOME" ] && [ -z "$(ls -A "$HOME")" ] && : > "$HOME/written"',
        verb.EXIT_OK,
    ),
    "approved-address": (
        lambda at: (
            f'[ "{_hook_asks("Username", f"http://{at}")}" = x-access-token ] && '
            f'[ "{_hook_asks("Password", f"http://x-access-token@{at}")}" = {TOKEN} ]'
        ),
        verb.EXIT_OK,
    ),
    "declined-address": (
        lambda at: (
            'echo "the hook says no"\n'
            f': "{_hook_asks("Password", "http://other.invalid")}"\nexit 1'
        ),
        verb.EXIT_PUSH_FAILED,
    ),
}


@pytest.mark.parametrize(("hook", "expected"), _HOOK_LOGINS.values(), ids=_HOOK_LOGINS.keys())
def test_a_pre_push_hook_that_asks_for_a_login(hook, expected, host, monkeypatch, capsys):
    _script(host.repo / ".git/hooks/pre-push", hook(host.server.authority))
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, "0")

    code = _push(host, monkeypatch)

    _out, err = capsys.readouterr()
    assert code == expected, err
    assert TOKEN not in err
    if expected == verb.EXIT_OK:
        assert host.server_ref("refs/heads/feature")
        return
    envelope = json.loads(next(line for line in err.splitlines() if line.startswith("{")))
    assert envelope["sub_cause"] == "local-hook-rejected"
    assert "the hook says no" in envelope["local_hook_lines"]
    assert _DECLINED_SAID in err


@pytest.mark.parametrize("callers", [True, False], ids=["xdg-set", "xdg-unset"])
def test_the_checks_and_the_call_share_home_and_differ_in_xdg_config_home(
    callers, host, temporary_directory, tmp_path, monkeypatch, capsys
):
    if callers:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    else:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    expected = str(tmp_path / "xdg") if callers else None
    seen: dict[str, list[dict]] = {"check": [], "guard": [], "call": []}
    real_run = subprocess.run

    def spy(cmd, **kwargs):
        env = kwargs.get("env") or {}
        if "--show-origin" in cmd:
            seen["check"].append(env)
        elif "get-url" in cmd and "HOME" in env and env["HOME"].startswith(str(temporary_directory)):
            seen["guard"].append(env)
        elif "push" in cmd and "GIT_ASKPASS" in env:
            seen["call"].append(env)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)

    code = _push(host, monkeypatch)

    assert code == verb.EXIT_OK, capsys.readouterr().err
    assert all(seen.values())
    homes = [Path(env["HOME"]) for envs in seen.values() for env in envs]
    assert {(home.name, home.parent.parent) for home in homes} == {("home", temporary_directory)}
    for env in seen["check"] + seen["guard"]:
        assert env["XDG_CONFIG_HOME"] == env["HOME"]
    assert [env.get("XDG_CONFIG_HOME") for env in seen["call"]] == [expected]


def _broken_config(repo: Path, tmp_path: Path) -> None:
    with (repo / ".git" / "config").open("a") as config:
        config.write("[broken\n")


def _broken_included_file(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "included.config").write_text("[broken\n")
    git(["config", "include.path", str(tmp_path / "included.config")], repo)


@pytest.mark.parametrize(
    "arrange", [_broken_config, _broken_included_file], ids=["config", "included-file"]
)
def test_a_push_names_a_config_it_cannot_read(arrange, host, tmp_path, monkeypatch, capsys):
    arrange(host.repo, tmp_path)

    code = _push(host, monkeypatch)

    out, err = capsys.readouterr()
    assert code == verb.EXIT_HERMETICITY_FAILED, err
    assert "git could not read the checkout's config" in err
    assert str(tmp_path) not in out + err
    assert host.server_ref("refs/heads/feature") is None
