"""`clagentic-loadout unshipped`: real git repositories (a bare origin, linked
worktrees), the host faked at the opener, the version command a real executable.
One table for each part."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.merge.verdict import build_verdict_block
from clagentic_loadout.push import git_push
from clagentic_loadout.push.git_push import git_ls_remote_with_token
from clagentic_loadout.transport import destination_rule
from clagentic_loadout.transport.attestation import SOURCE_CONFIGURED, Identity
from clagentic_loadout.unshipped import installed, verb
from clagentic_loadout.unshipped.exits import EXIT_CONFIG, EXIT_OK, EXIT_USAGE
from clagentic_loadout.unshipped.host import list_open_pulls
from clagentic_loadout.unshipped.origin import list_remote_refs, parse_ls_remote
from tests._merge_support import RecordingTokenProvider, json_resp

FORGE = "https://git.example.com"
OPENED = "2020-01-01T00:00:00Z"


def git(cwd: Path, *args: str, **env: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
    )
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


class World:
    """A checkout on `main` with one pushed commit, and its bare origin."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bare = root / "origin.git"
        self.work = root / "work"
        git(root, "init", "--bare", "-b", "main", str(self.bare))
        git(root, "init", "-b", "main", str(self.work))
        git(self.work, "remote", "add", "origin", str(self.bare))
        self.commit("seed", "seed\n")
        git(self.work, "push", "origin", "main")

    def commit(self, name: str, text: str, message: str = "", where: Path | None = None) -> str:
        tree = where or self.work
        (tree / name).write_text(text, encoding="utf-8")
        git(tree, "add", name)
        git(tree, "commit", "-m", message or f"feat: {name}")
        return git(tree, "rev-parse", "HEAD")

    def branch(self, name: str, *files: tuple[str, str]) -> str:
        git(self.work, "checkout", "-b", name, "main")
        head = ""
        for filename, text in files:
            head = self.commit(filename, text)
        git(self.work, "checkout", "main")
        return head

    def push_main(self) -> None:
        git(self.work, "push", "origin", "main")

    def refs(self, _url: str = "", _token=None):
        return list_remote_refs(str(self.bare), lambda: None)

    def hosted(self) -> None:
        """Make the origin a repository of the self-hosted git host."""
        git(self.work, "remote", "set-url", "origin", f"{FORGE}/owner/repo.git")


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def executable(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def config_root(root: Path, repos: dict) -> Path:
    home = root / "config"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(yaml.safe_dump({"unshipped": {"repos": repos}}), encoding="utf-8")
    return home


def run(world: World, capsys, *extra: str, opener=None, version=None, **kwargs) -> dict:
    entry = {"path": str(world.work), **({"version_command": version} if version else {})}
    kwargs.setdefault("remote_refs", world.refs)
    code = verb.main(
        ["--json", "--caller", "builder", "--git-host-base-url", FORGE, *extra],
        opener=opener or forge(),
        config_root=config_root(world.root, {"repo": entry}),
        token_provider=kwargs.pop("token_provider", RecordingTokenProvider()),
        identity_provider=lambda: Identity("builder", SOURCE_CONFIGURED),
        **kwargs,
    )
    assert code == EXIT_OK
    return json.loads(capsys.readouterr().out)


def forge(pulls=(), *, base: str = "", comments=None, statuses=None, page_size: int = 50, refuse: str = ""):
    comments, statuses = comments or {}, statuses or {}

    def opener(req, timeout=15):
        url, path = req.full_url, req.full_url.split("?")[0]
        assert req.get_method() == "GET"
        if refuse and refuse in url:
            raise urllib.error.URLError("connection refused")
        if path.endswith("/pulls"):
            page = int(url.rsplit("page=", 1)[1])
            return json_resp(200, list(pulls)[(page - 1) * page_size : page * page_size])
        if path.endswith("/comments"):
            return json_resp(200, comments.get(int(path.split("/")[-2]), []))
        if "/branches/" in path:
            return json_resp(200, {"name": "main", "commit": {"id": base}})
        if path.endswith("/status"):
            state = statuses.get(path.split("/")[-2], "")
            entries = [{"status": state, "context": "ci"}] if state else []
            return json_resp(200, {"state": state, "statuses": entries})
        raise AssertionError(f"unexpected call: {url}")

    return opener


def pull(number: int, head: str, **extra) -> dict:
    return {
        "number": number,
        "title": f"feat: change {number}",
        "created_at": OPENED,
        "html_url": f"{FORGE}/owner/repo/pulls/{number}",
        "head": {"sha": head},
        "base": {"ref": "main"},
        **extra,
    }


# -- never pushed ------------------------------------------------------------


def never_pushed_head(world: World) -> str:
    return world.branch("local", ("a", "a\n"))


def pushed_head(world: World) -> str:
    head = world.branch("pushed", ("a", "a\n"), ("b", "b\n"))
    git(world.work, "push", "origin", "pushed")
    git(world.work, "branch", "step", "pushed~")
    return head


def pull_request_ref_only(world: World) -> str:
    head = world.branch("squashed", ("a", "a\n"))
    git(world.work, "push", "origin", "squashed:refs/pull/7/head")
    return head


def same_tree_new_author(world: World) -> str:
    head = world.branch("local", ("a", "a\n"), ("b", "b\n"))
    other = git(
        world.work, "commit-tree", f"{head}^{{tree}}", "-p", "main", "-m", "feat: rewritten",
        GIT_AUTHOR_NAME="someone else",
    )
    git(world.work, "push", "origin", f"{other}:refs/heads/rewritten")
    git(world.work, "branch", "step", "local~")
    return head


def same_files_on_default(world: World) -> str:
    head = world.branch("local", ("a", "one\n"), ("a", "two\n"))
    world.commit("a", "two\n", "feat: squashed")
    world.commit("unrelated", "x\n")
    world.push_main()
    return head


def same_patches_on_default(world: World) -> str:
    base = "".join(f"{n}\n" for n in range(20))
    world.commit("a", base)
    world.push_main()
    head = world.branch("local", ("a", base.replace("2\n", "two\n", 1)))
    git(world.work, "cherry-pick", head)
    world.commit("a", (world.work / "a").read_text().replace("18\n", "later\n"))
    world.push_main()
    return head


def one_patch_missing_on_default(world: World) -> str:
    head = world.branch("local", ("a", "a\n"), ("b", "b\n"))
    git(world.work, "cherry-pick", "local~")
    world.commit("a", "changed later\n")
    world.push_main()
    return head


def detached_worktree(world: World) -> str:
    git(world.work, "worktree", "add", "--detach", str(world.root / "tree"), "main")
    return world.commit("detached", "d\n", where=world.root / "tree")


@pytest.mark.parametrize(
    "build, listed",
    [
        pytest.param(never_pushed_head, True, id="never-pushed-branch"),
        pytest.param(detached_worktree, True, id="never-pushed-detached-worktree"),
        pytest.param(one_patch_missing_on_default, True, id="one-patch-not-landed"),
        pytest.param(pushed_head, False, id="pushed-head-and-its-ancestor"),
        pytest.param(pull_request_ref_only, False, id="pull-request-ref-only"),
        pytest.param(same_tree_new_author, False, id="same-tree-as-a-pushed-head"),
        pytest.param(same_files_on_default, False, id="every-file-same-at-default-tip"),
        pytest.param(same_patches_on_default, False, id="every-patch-on-default"),
    ],
)
def test_which_local_heads_are_listed(build, listed, world, capsys) -> None:
    head = build(world)

    part = run(world, capsys)["repositories"][0]["never_pushed"]

    assert part["state"] == "ok", part
    assert [e["head"] for e in part["entries"]] == ([head] if listed else [])


def nothing_has_arrived(world: World) -> None:
    pass


def earlier_step_arrived_by_content(world: World) -> None:
    world.commit("a", "1\n", "feat: squashed")
    world.push_main()


@pytest.mark.parametrize(
    "arrive, commits, branches, added",
    [
        pytest.param(nothing_has_arrived, 3, ["first", "third"], 4, id="nothing-arrived"),
        pytest.param(earlier_step_arrived_by_content, 2, ["third"], 3, id="earlier-step-arrived"),
    ],
)
def test_one_entry_stands_for_a_line_of_work(arrive, commits, branches, added, world: World, capsys) -> None:
    head = world.branch("third", ("a", "1\n"), ("b", "2\n2\n"), ("c", "3\n"))
    git(world.work, "branch", "first", "third~2")
    git(world.work, "worktree", "add", "--detach", str(world.root / "second"), "third~")
    arrive(world)

    entries = run(world, capsys)["repositories"][0]["never_pushed"]["entries"]

    assert len(entries) == 1
    entry = entries[0]
    assert (entry["head"], entry["commits"]) == (head, commits)
    assert entry["branches"] == branches
    assert entry["worktrees"] == [str(world.root / "second")]
    assert (entry["lines_added"], entry["lines_removed"]) == (added, 0)
    assert 0 <= entry["age_seconds"] < 3600


# -- reads only --------------------------------------------------------------


def git_dir_listing(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.lstat().st_size,
                                   hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "")
        for p in [root, *sorted(root.rglob("*"))]
    }


def test_nothing_in_the_checkout_changes_and_no_configured_program_runs(world: World, capsys) -> None:
    world.commit("a", "a\n")
    world.push_main()
    detached_worktree(world)
    world.branch("local", ("b", "b\n"))
    marker = world.root / "ran"
    trap = executable(world.root / "trap", f'echo "$0 $*" >> {marker}; cat')
    hooks = world.root / "hooks"
    hooks.mkdir()
    for name in ("post-index-change", "reference-transaction", "post-checkout"):
        executable(hooks / name, f"echo {name} >> {marker}")
    for key, value in (
        ("core.fsmonitor", trap),
        ("core.hooksPath", str(hooks)),
        ("core.sshCommand", trap),
        ("core.alternateRefsCommand", trap),
        ("filter.x.clean", trap),
        ("filter.x.smudge", trap),
        ("filter.x.process", trap),
        ("diff.external", trap),
        ("diff.x.textconv", trap),
        ("diff.x.command", trap),
        ("remote.origin.uploadpack", trap),
    ):
        git(world.work, "config", key, value)
    (world.work / ".git" / "info" / "attributes").write_text("* filter=x diff=x\n", encoding="utf-8")
    os.utime(world.work / "seed", ns=(1, 1))
    before = git_dir_listing(world.work / ".git")

    data = run(world, capsys, version=[executable(world.root / "version", "echo " + "0" * 40)])

    assert data["repositories"][0]["never_pushed"]["state"] == "ok"
    assert git_dir_listing(world.work / ".git") == before
    assert not marker.exists(), marker.read_text()


def marking_programs(world: World, *keys: str) -> Path:
    """Configure programs in the checkout that leave a mark when started."""
    marker = world.root / "ran"
    trap = executable(world.root / "trap", f'echo "$0 $*" >> {marker}; exit 1')
    hooks = world.root / "hooks"
    hooks.mkdir()
    executable(hooks / "reference-transaction", f"echo hook >> {marker}")
    for key in keys:
        git(world.work, "config", key, trap)
    git(world.work, "config", "core.hooksPath", str(hooks))
    return marker


def object_files(repo: Path) -> set[Path]:
    return set((repo / ".git" / "objects").rglob("*"))


@pytest.mark.parametrize(
    "key, value",
    [
        pytest.param("remote.origin.partialclonefilter", "blob:none", id="filter-only"),
        pytest.param("remote.origin.promisor", "true", id="promisor"),
        pytest.param("extensions.partialclone", "origin", id="extension"),
    ],
)
def test_judging_a_partial_clone_starts_nothing_and_adds_nothing(key, value, world: World, capsys) -> None:
    base = gated(world)
    git(world.work, "remote", "set-url", "origin", "git@git.example.com:owner/repo.git")
    blob = git(world.work, "rev-parse", f"{base}:.clagentic/loadout/gate.yaml")
    (world.work / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    marker = marking_programs(world, "core.sshCommand", "remote.origin.uploadpack")
    git(world.work, "config", key, value)
    before = object_files(world.work)
    opener = forge([pull(1, HEADS[1])], base=base, refuse="/git/trees")

    part = run(world, capsys, opener=opener)["repositories"][0]["pull_requests"]

    assert not marker.exists(), marker.read_text()
    assert object_files(world.work) == before
    assert "reviews" in part["entries"][0]["unknown"], part


def recording_git(world: World, monkeypatch) -> Path:
    """A `git` first on PATH that writes down what each process is allowed."""
    real, log = shutil.which("git"), world.root / "git.log"
    directory = world.root / "bin"
    directory.mkdir()
    executable(
        directory / "git",
        'printf "%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n" "$(pwd -P) $*" "${GIT_ALLOW_PROTOCOL-unset}" '
        '"$GIT_NO_LAZY_FETCH" "$GIT_OPTIONAL_LOCKS" '
        f'"$({real} config --get core.hooksPath)" "$({real} config --get core.fsmonitor)" end >> {log}\n'
        f'exec {real} "$@"',
    )
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return log


def test_every_git_process_on_a_checkout_is_protected(world: World, capsys, monkeypatch) -> None:
    base = gated(world)
    opener = forge(
        [pull(1, HEADS[1])], base=base, comments={1: approval(1, HEADS[1])}, statuses={HEADS[1]: "success"}
    )
    log = recording_git(world, monkeypatch)
    before = dict(os.environ)

    run(world, capsys, opener=opener, remote_refs=lambda _url, _token: list_remote_refs(str(world.bare), None))

    seen = [line.split("\t") for line in log.read_text().splitlines() if str(world.work) in line]
    assert any("ls-tree" in row[0] for row in seen), "no process of the merge functions was seen"
    for row in seen:
        assert row[1:] == ["", "1", "0", os.devnull, "false", "end"], row[0]
    assert dict(os.environ) == before


def test_a_local_origin_is_read_without_starting_upload_pack(world: World, capsys, monkeypatch) -> None:
    head = never_pushed_head(world)
    marker = world.root / "ran"
    trap = executable(world.root / "trap", f'echo "$0 $*" >> {marker}; exit 1')
    for key in ("core.fsmonitor", "core.alternateRefsCommand", "uploadpack.packObjectsHook"):
        git(world.bare, "config", key, trap)
    trace = world.root / "trace"
    monkeypatch.setenv("GIT_TRACE2", str(trace))

    repo = run(world, capsys)["repositories"][0]

    assert [e["head"] for e in repo["never_pushed"]["entries"]] == [head]
    assert "upload-pack" not in trace.read_text()
    assert not marker.exists(), marker.read_text()


def test_a_local_origin_reads_the_refs_that_ls_remote_lists(world: World) -> None:
    world.branch("side", ("a", "a\n"))
    git(world.work, "tag", "-a", "v1", "-m", "v1", "side")
    git(world.work, "push", "origin", "side", "side:refs/pull/7/head", "v1")
    empty = world.root / "empty.git"
    git(world.root, "init", "--bare", str(empty))

    listed = parse_ls_remote(git_ls_remote_with_token(str(world.bare), None, None, empty).stdout)

    assert {"HEAD", "refs/heads/side", "refs/pull/7/head", "refs/tags/v1^{}"} <= set(listed.refs)
    assert listed.default_branch == "main"
    assert list_remote_refs(str(world.bare), lambda: None) == listed
    spaced = world.root / "with space.git"
    shutil.copytree(world.bare, spaced)
    assert "%20" in spaced.as_uri()
    assert list_remote_refs(spaced.as_uri(), lambda: None) == listed


# -- not installed -----------------------------------------------------------


def test_the_commits_after_the_installed_one_are_listed_oldest_first(world: World, capsys) -> None:
    have = git(world.work, "rev-parse", "HEAD")
    first, second = world.commit("a", "a\n"), world.commit("b", "b\n")
    world.push_main()

    part = run(world, capsys, version=[executable(world.root / "v", f"echo built from {have}")])[
        "repositories"
    ][0]["not_installed"]

    assert (part["state"], part["notes"]) == ("ok", [])
    assert [e["commit"] for e in part["entries"]] == [first, second]


# -- unknown parts -----------------------------------------------------------


class NoCredential:
    def __init__(self, *text: str) -> None:
        self.text = text

    def resolve_token(self, role: str) -> str:
        from clagentic_loadout.transport.credential_provider import CredentialProviderError

        raise CredentialProviderError(*self.text)


def unreachable_origin(_url: str, _token):
    return list_remote_refs("git://127.0.0.1:1/owner/repo.git", lambda: None)


PARTS = ("pull_requests", "not_installed", "never_pushed")


@pytest.mark.parametrize(
    "script, setup, unknown",
    [
        pytest.param(None, {}, {"not_installed": "no version_command"}, id="no-version-command"),
        pytest.param("exit 3", {}, {"not_installed": "exited 3"}, id="version-command-fails"),
        pytest.param("sleep 30", {}, {"not_installed": "did not finish"}, id="version-command-times-out"),
        pytest.param("echo abc123", {}, {"not_installed": "no full commit id"}, id="no-full-commit-id"),
        pytest.param(
            "SEED", {"opener": forge(refuse="/pulls")}, {"pull_requests": "could not be read"},
            id="refusing-host",
        ),
        pytest.param(
            "SEED", {"token_provider": NoCredential("no token for this role")},
            {"pull_requests": "no credential: no token for this role"}, id="no-credential",
        ),
        pytest.param(
            "SEED", {"token_provider": NoCredential()},
            {"pull_requests": "no credential: CredentialProviderError"}, id="no-credential-and-no-text",
        ),
        pytest.param(
            "SEED", {"remote_refs": unreachable_origin},
            {"not_installed": "ls-remote", "never_pushed": "ls-remote"}, id="unreachable-origin",
        ),
    ],
)
def test_exactly_the_part_that_cannot_be_read_is_unknown(
    script, setup, unknown, world, capsys, monkeypatch
) -> None:
    monkeypatch.setattr(installed, "VERSION_TIMEOUT_SECONDS", 1)
    if script == "SEED":
        script = "echo " + git(world.work, "rev-parse", "HEAD")
    version = [executable(world.root / "v", script)] if script else None
    world.hosted()

    repo = run(world, capsys, version=version, **setup)["repositories"][0]

    assert {p for p in PARTS if repo[p]["state"] == "unknown"} == set(unknown), repo
    for part, reason in unknown.items():
        assert reason in repo[part]["reason"]


CLOSED = "127.0.0.1:1"


def accept_the_closed_port(monkeypatch) -> None:
    real = destination_rule.accepted_destinations
    entry = destination_rule.AcceptedDestination(CLOSED, "test")
    monkeypatch.setattr(destination_rule, "accepted_destinations", lambda root=None: (*real(root), entry))


def refused_destination(world: World, monkeypatch, address: str) -> dict:
    return {}


def refused_by_the_config_check(world: World, monkeypatch, address: str) -> dict:
    accept_the_closed_port(monkeypatch)

    def hazard(*_args, places: list[str], **_kwargs):
        places.append("credential.* in a config file")
        return ["credential.*"]

    # The read runs from an empty repository, so no checkout config reaches the check.
    monkeypatch.setattr(git_push, "check_repo_local_config_hazards", hazard)
    return {}


def ls_remote_fails(world: World, monkeypatch, address: str) -> dict:
    accept_the_closed_port(monkeypatch)
    return {}


def git_cannot_be_started(world: World, monkeypatch, address: str) -> dict:
    accept_the_closed_port(monkeypatch)

    def cannot_start(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "git")

    monkeypatch.setattr(git_push, "run_to_completion", cannot_start)
    return {}


def provider_quotes_the_address(world: World, monkeypatch, address: str) -> dict:
    accept_the_closed_port(monkeypatch)
    return {"token_provider": NoCredential(f"no token for {address}")}


@pytest.mark.parametrize(
    "userinfo, secrets",
    [
        pytest.param("qzuser:qzpassword-invented", ("qzuser", "qzpassword-invented"), id="password"),
        pytest.param("qztoken-invented-0123456789", ("qztoken-invented",), id="token-as-user"),
    ],
)
@pytest.mark.parametrize(
    "fail, said",
    [
        pytest.param(refused_destination, "destination rule accepts none", id="destination-refused"),
        pytest.param(refused_by_the_config_check, "credential.*", id="config-check-refused"),
        pytest.param(ls_remote_fails, "failed with exit 128", id="ls-remote-fails"),
        pytest.param(git_cannot_be_started, "No such file or directory", id="git-cannot-start"),
        pytest.param(provider_quotes_the_address, "no credential: no token for", id="provider-quotes-it"),
    ],
)
def test_a_failed_read_never_shows_the_credential_in_the_address(
    fail, said, userinfo, secrets, world: World, capfd, monkeypatch
) -> None:
    address = f"https://{userinfo}@{CLOSED}/owner/repo.git"
    git(world.work, "remote", "set-url", "origin", address)
    seed = git(world.work, "rev-parse", "HEAD")
    version = [executable(world.root / "v", f"echo {seed}")]
    home = config_root(world.root, {"repo": {"path": str(world.work), "version_command": version}})
    kwargs = {"token_provider": RecordingTokenProvider(), **fail(world, monkeypatch, address)}

    for extra in ([], ["--json"]):
        code = verb.main(
            ["--caller", "builder", "--git-host-base-url", f"https://{CLOSED}", *extra],
            opener=forge(),
            config_root=home,
            identity_provider=lambda: Identity("builder", SOURCE_CONFIGURED),
            **kwargs,
        )
        out, err = capfd.readouterr()
        assert code == EXIT_OK
        assert said in out, out
        for secret in (*secrets, address):
            assert secret not in out + err


def test_a_missing_checkout_does_not_stop_the_others(world: World, capsys) -> None:
    never_pushed_head(world)
    home = config_root(
        world.root,
        {"gone": {"path": str(world.root / "gone")}, "repo": {"path": str(world.work)}},
    )

    assert verb.main([], config_root=home, remote_refs=world.refs, now=4_000_000_000) == EXIT_OK

    out = capsys.readouterr().out
    assert "is missing" in out
    assert out.strip().splitlines()[-1].startswith("oldest of all: ")
    assert "repo  never pushed:" in out.strip().splitlines()[-1]


# -- open pull requests ------------------------------------------------------


def gated(world: World) -> str:
    gate = world.work / ".clagentic" / "loadout"
    gate.mkdir(parents=True)
    base = world.commit(
        ".clagentic/loadout/gate.yaml",
        "merge:\n  required_reviewer_roles: [reviewer]\n",
    )
    world.push_main()
    world.hosted()
    return base


def approval(number: int, head: str, status: str = "clean") -> list[dict]:
    return [
        {
            "id": number * 10,
            "user": {"login": "reviewer"},
            "body": build_verdict_block("reviewer", status, head, number),
            "created_at": "2020-01-02T00:00:00Z",
        }
    ]


HEADS = {n: str(n) * 40 for n in range(1, 6)}


@pytest.mark.parametrize(
    "number, comments, ci, extra, waits",
    [
        pytest.param(1, [], "success", {}, ["reviews"], id="no-review"),
        pytest.param(2, approval(2, "f" * 40), "success", {}, ["reviews"], id="outdated-review"),
        pytest.param(3, approval(3, HEADS[3]), "pending", {}, ["checks"], id="running-check"),
        pytest.param(3, approval(3, HEADS[3]), "failure", {}, ["checks"], id="failing-check"),
        pytest.param(4, approval(4, HEADS[4]), "success", {"draft": True}, ["draft"], id="draft"),
        pytest.param(5, approval(5, HEADS[5]), "success", {}, ["merge"], id="all-clear"),
        pytest.param(
            1, [], "failure", {"draft": True}, ["draft", "reviews", "checks"], id="several-missing"
        ),
    ],
)
def test_what_a_pull_request_waits_for(number, comments, ci, extra, waits, world, capsys) -> None:
    base = gated(world)
    opener = forge(
        [pull(number, HEADS[number], **extra)],
        base=base,
        comments={number: comments},
        statuses={HEADS[number]: ci},
    )

    part = run(world, capsys, opener=opener)["repositories"][0]["pull_requests"]

    entry = part["entries"][0]
    assert (entry["waits_for"], entry["unknown"]) == (waits, {}), part
    assert entry["required_reviewers"] == ["reviewer"]


@pytest.mark.parametrize(
    "ci, waits",
    [
        pytest.param("failure", ["checks"], id="failing-check"),
        pytest.param("success", [], id="no-failing-check"),
    ],
)
def test_an_unreadable_gate_leaves_reviews_and_required_checks_unknown(ci, waits, world: World, capsys) -> None:
    gated(world)
    opener = forge([pull(1, HEADS[1])], base="e" * 40, statuses={HEADS[1]: ci}, refuse="/git/trees")

    entry = run(world, capsys, opener=opener)["repositories"][0]["pull_requests"]["entries"][0]

    assert entry["waits_for"] == waits
    assert set(entry["unknown"]) == {"reviews", "checks"}
    assert "required checks are not known" in entry["unknown"]["checks"]


@pytest.mark.parametrize("platform", ["github", "forgejo"])
def test_every_page_of_open_pull_requests_is_listed(platform) -> None:
    pulls = [pull(n, "a" * 40) for n in range(1, 8)]

    found = list_open_pulls(
        platform, "owner", "repo", token="t", forgejo_base=FORGE, opener=forge(pulls, page_size=3)
    )

    assert [p["number"] for p in found] == list(range(1, 8))


# -- the whole command -------------------------------------------------------


def test_all_three_parts_in_json_and_text(world: World, capsys) -> None:
    have = git(world.work, "rev-parse", "HEAD")
    landed = world.commit("shipped", "s\n")
    world.push_main()
    local = never_pushed_head(world)
    git(world.work, "branch", "done", "main")
    world.hosted()
    version = [executable(world.root / "v", f"echo {have}")]
    kwargs = {"opener": forge([pull(9, "a" * 40)], base=landed), "version": version}
    now = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()

    data = run(world, capsys, now=now, **kwargs)
    repo = data["repositories"][0]

    assert data["schema_version"] == 1
    assert [e["number"] for e in repo["pull_requests"]["entries"]] == [9]
    assert [e["commit"] for e in repo["not_installed"]["entries"]] == [landed]
    assert [e["head"] for e in repo["never_pushed"]["entries"]] == [local]
    assert data["oldest"]["part"] == "pull_requests"

    code = verb.main(
        ["--caller", "builder", "--git-host-base-url", FORGE, "--repo-path", str(world.work)],
        opener=kwargs["opener"],
        config_root=config_root(world.root, {"repo": {"path": str(world.work), "version_command": version}}),
        token_provider=RecordingTokenProvider(),
        identity_provider=lambda: Identity("builder", SOURCE_CONFIGURED),
        remote_refs=world.refs,
        now=now,
    )
    text = capsys.readouterr().out
    assert code == EXIT_OK
    for wanted in ("#9", landed, local, "oldest of all: 3653d 0h  repo  open pull requests: #9"):
        assert wanted in text


@pytest.mark.parametrize(
    "content, argv, code",
    [
        pytest.param(None, [], EXIT_USAGE, id="nothing-configured"),
        pytest.param(None, ["--nope"], EXIT_USAGE, id="unknown-flag"),
        pytest.param("unshipped: [", [], EXIT_CONFIG, id="not-yaml"),
        pytest.param("unshipped: {repos: {a: {}}}", [], EXIT_CONFIG, id="entry-without-a-path"),
        pytest.param(
            "unshipped: {repos: {a: {path: /x, version_command: tool --version}}}",
            [], EXIT_CONFIG, id="command-not-a-list",
        ),
    ],
)
def test_exit_codes(content, argv, code, tmp_path, capsys) -> None:
    if content is not None:
        (tmp_path / "config.yaml").write_text(content, encoding="utf-8")

    assert verb.main(argv, config_root=tmp_path) == code
    assert capsys.readouterr().err
