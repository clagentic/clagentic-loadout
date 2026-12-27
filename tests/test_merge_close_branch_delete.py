"""test_merge_close_branch_delete.py — the three ways of deleting a branch.

loadout-close-pr --delete-branch, loadout-merge (--delete-branch or
merge.delete_branch_after_merge) and `clagentic-loadout branches`, each driven
end to end through one stateful stub host for BOTH platforms (no network).
"""

from __future__ import annotations

import io
import json
import re
import urllib.error
import urllib.parse

import pytest

from clagentic_loadout import cli
from clagentic_loadout.merge import branches_verb, close_verb
from clagentic_loadout.merge import verb as merge_verb
from clagentic_loadout.transport import list_paging
from clagentic_loadout.transport.attestation import Identity
from tests._gate_repo import init_gate_repo
from tests._support.merge_verb import base_args
from tests._support.platform_openers import forgejo_opener, github_opener

_OWNER = "some-owner"
_REPO = "some-repo"
_BRANCH = "chore/some-work"
_PR_SHA = "a" * 40
_NEWER_SHA = "b" * 40
_FORGEJO_BASE = "https://git.example.test"


class _Token:
    def resolve_token(self, role: str) -> str:
        return "tok-123"


class _Allow:
    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        return True


class _Resp:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StubHost:
    """One repository on one platform. `calls` records (method, route) for
    every request, where route is the platform-neutral operation name."""

    def __init__(self, platform: str, **overrides):
        self.platform = platform
        self.calls: list[tuple[str, str]] = []
        self.head_repo = f"{_OWNER}/{_REPO}"
        self.head_ref = _BRANCH
        self.base_ref = "main"
        self.base_sha = None
        self.default_branch = "main"
        self.branch_tip: str | None = _PR_SHA
        self.protected = False
        self.delete_status = 204
        self.pr_sha = _PR_SHA
        # A push that lands between the close and the cleanup: the branch tip
        # and the PR record's head both move once the close has happened.
        self.advance_on_close = False
        self.fail_pr_reads = 0
        self.open_pulls: list[dict] = []
        # The first open pull request closes once the first page was served.
        self.first_open_closes = False
        # None: the one head branch / pull request #42 built from the fields
        # above. A listing test sets both.
        self.branches: dict[str, tuple[str, bool]] | None = None
        self.pulls: list[dict] | None = None
        self.pull_refs: dict[int, str] = {}
        self.page_cap = 50
        self.list_status = 200
        self.repeat_page = False
        self.fail_page = 0
        self.deleted: list[str] = []
        self.delete_fails_for: set[str] = set()
        # Serves every other request of the merge verb.
        self.inner = None
        self.readback_merged = True
        for key, value in overrides.items():
            setattr(self, key, value)

    def _pr(self) -> dict:
        head_repo = {"full_name": self.head_repo} if self.head_repo else None
        return {
            "state": "closed",
            "head": {"ref": self.head_ref, "sha": self.pr_sha, "repo": head_repo},
            "base": {
                "ref": self.base_ref, "repo": {"full_name": f"{_OWNER}/{_REPO}"},
                **({"sha": self.base_sha} if self.base_sha else {}),
            },
        }

    def _branch_rows(self) -> dict[str, tuple[str, bool]]:
        if self.branches is not None:
            return self.branches
        if self.branch_tip is None:
            return {}
        return {self.head_ref: (self.branch_tip, self.protected)}

    def _branch_record(self, name: str) -> dict:
        tip, protected = self._branch_rows()[name]
        key = "id" if self.platform == "forgejo" else "sha"
        return {"name": name, "commit": {key: tip}, "protected": protected}

    def _page(self, items: list, query: dict) -> list:
        size = min(self.page_cap, int(query.get("per_page", query.get("limit", ["100"]))[0]))
        page = 1 if self.repeat_page else int(query["page"][0])
        return items[(page - 1) * size : page * size]

    def _route(self, method: str, url: str) -> tuple[str, str]:
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        if self.platform == "forgejo":
            path = path.removeprefix("/api/v1")
        root = f"/repos/{_OWNER}/{_REPO}"
        if path.endswith(("/pulls/42", "/issues/42")):
            return ("close" if method == "PATCH" else "pr"), ""
        if method == "GET" and path == root:
            return "repo", ""
        if method == "GET" and path == f"{root}/pulls":
            return "pull-list", urllib.parse.parse_qs(parsed.query)["state"][0]
        if method == "GET" and path == f"{root}/branches":
            return "branch-list", ""
        if method == "GET" and path.startswith(f"{root}/git/refs/pull/"):
            return "pull-ref", path.split("/")[-2]
        if path.startswith(f"{root}/branches/"):
            name = urllib.parse.unquote(path.removeprefix(f"{root}/branches/"))
            if name == self.head_ref or (self.branches is not None and name in self.branches):
                if method == "GET":
                    return "branch", name
                if method == "DELETE" and self.platform == "forgejo":
                    return "delete", name
        if method == "DELETE" and path.startswith(f"{root}/git/refs/heads/"):
            if self.platform == "github":
                return "delete", urllib.parse.unquote(path.removeprefix(f"{root}/git/refs/heads/"))
        if self.inner is not None:
            return "other", ""
        raise AssertionError(f"unexpected {method} {url}")

    def _error(self, req, status: int):
        raise urllib.error.HTTPError(
            req.full_url, status, "err", {}, io.BytesIO(b'{"message": "denied"}')
        )

    def opener(self, req, timeout=15):
        method = req.get_method()
        route, arg = self._route(method, req.full_url)
        self.calls.append((method, route))
        if route == "other":
            return self.inner(req, timeout=timeout)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        if route == "close":
            if self.advance_on_close:
                self.branch_tip = _NEWER_SHA
                self.pr_sha = _NEWER_SHA
            return _Resp(200, b"{}")
        if route == "pr":
            if self.fail_pr_reads > 0:
                self.fail_pr_reads -= 1
                self._error(req, 500)
            if self.inner is not None and self.readback_merged:
                return self.inner(req, timeout=timeout)
            return _Resp(200, json.dumps(self._pr()).encode())
        if route == "repo":
            return _Resp(200, json.dumps({"default_branch": self.default_branch}).encode())
        if route in ("pull-list", "branch-list"):
            page = int(query["page"][0])
            if self.list_status != 200 or page == self.fail_page:
                self._error(req, 403)
            if route == "branch-list":
                items = [self._branch_record(n) for n in self._branch_rows()]
            elif arg == "open":
                items = self.open_pulls
            else:
                items = self.pulls if self.pulls is not None else [
                    {**self._pr(), "number": 42, "merged_at": "2026-01-01T00:00:00Z"},
                ]
            served = self._page(items, query)
            if route == "pull-list" and arg == "open" and self.first_open_closes:
                self.first_open_closes = False
                self.open_pulls = self.open_pulls[1:]
            return _Resp(200, json.dumps(served).encode())
        if route == "pull-ref":
            sha = self.pull_refs.get(int(arg), self.pr_sha)
            body = {"ref": f"refs/pull/{arg}/head", "object": {"sha": sha}}
            return _Resp(200, json.dumps(body).encode())
        if route == "branch":
            if arg not in self._branch_rows():
                return _Resp(404, b"{}")
            return _Resp(200, json.dumps(self._branch_record(arg)).encode())
        if self.delete_status >= 300 or arg in self.delete_fails_for:
            self._error(req, self.delete_status if self.delete_status >= 300 else 403)
        self.deleted.append(arg)
        return _Resp(self.delete_status, b"")

    @property
    def routes(self) -> list[str]:
        return [r for _, r in self.calls]


def _run(host: _StubHost, capsys, *extra: str):
    argv = [
        "--platform", host.platform, "--repo", f"{_OWNER}/{_REPO}", "--pr", "42",
        "--git-host-base-url", _FORGEJO_BASE, *extra,
    ]
    code = close_verb.main(
        argv, token_provider=_Token(), authority_provider=_Allow(), opener=host.opener
    )
    captured = capsys.readouterr()
    return code, json.loads(captured.out.strip().splitlines()[-1]), captured.err


@pytest.fixture(params=["forgejo", "github"])
def platform(request):
    return request.param


class TestDeleteBranch:
    def test_deleted(self, platform, capsys):
        host = _StubHost(platform)
        code, payload, err = _run(host, capsys, "--delete-branch")
        assert code == close_verb.EXIT_OK
        assert payload["readback"]["verified"] is True
        assert payload["branch_deletion"]["outcome"] == "deleted"
        assert payload["branch_deletion"]["branch"] == _BRANCH
        assert host.routes[-1] == "delete"
        assert f"branch deletion deleted -- branch '{_BRANCH}' in {_OWNER}/{_REPO}" in err

    @pytest.mark.parametrize(
        "overrides, reason",
        [
            ({"head_repo": "someone-else/fork"}, "fork-head"),
            ({"head_repo": None}, "head-repo-unavailable"),
            ({"branch_tip": _NEWER_SHA}, "head-advanced"),
            ({"protected": True}, "protected"),
            ({"head_ref": "main"}, "base-branch"),
            ({"head_ref": "trunk", "default_branch": "trunk"}, "default-branch"),
            ({"branch_tip": None}, "branch-absent"),
        ],
    )
    def test_kept_with_reason_and_close_unaffected(self, platform, capsys, overrides, reason):
        host = _StubHost(platform, **overrides)
        code, payload, err = _run(host, capsys, "--delete-branch")
        assert code == close_verb.EXIT_OK
        assert payload["readback"]["verified"] is True
        assert payload["branch_deletion"]["outcome"] == "kept"
        assert payload["branch_deletion"]["reason"] == reason
        assert "delete" not in host.routes
        assert "branch deletion kept" in err and reason in err

    def test_delete_api_error_is_reported_not_raised(self, platform, capsys):
        host = _StubHost(platform, delete_status=403)
        code, payload, err = _run(host, capsys, "--delete-branch")
        assert code == close_verb.EXIT_OK
        assert payload["readback"]["verified"] is True
        assert payload["branch_deletion"]["outcome"] == "error"
        assert "403" in payload["branch_deletion"]["reason"]
        assert "branch deletion error" in err

    def test_flag_absent_makes_no_branch_call_and_no_new_key(self, platform, capsys):
        host = _StubHost(platform)
        code, payload, err = _run(host, capsys)
        assert code == close_verb.EXIT_OK
        assert "branch_deletion" not in payload
        assert host.routes == ["close", "pr"]
        assert "branch deletion" not in err

    def test_push_after_pre_close_read_is_kept(self, platform, capsys):
        host = _StubHost(platform, advance_on_close=True)
        code, payload, _ = _run(host, capsys, "--delete-branch")
        assert code == close_verb.EXIT_OK
        assert payload["branch_deletion"]["outcome"] == "kept"
        assert payload["branch_deletion"]["reason"] == "head-advanced"
        assert host.routes[:3] == ["pr", "close", "pr"]
        assert "delete" not in host.routes

    def test_pre_close_read_failure_keeps_branch_and_still_closes(self, platform, capsys):
        host = _StubHost(platform, fail_pr_reads=1)
        code, payload, _ = _run(host, capsys, "--delete-branch")
        assert code == close_verb.EXIT_OK
        assert payload["readback"]["verified"] is True
        assert payload["branch_deletion"]["outcome"] == "kept"
        assert payload["branch_deletion"]["reason"] == "head-unknown"
        assert "delete" not in host.routes

    def test_flag_absent_adds_no_pre_close_read(self, platform, capsys):
        host = _StubHost(platform)
        _run(host, capsys)
        assert host.routes[0] == "close"

    def test_unconfirmed_close_never_reaches_branch_deletion(self, platform, capsys):
        host = _StubHost(platform)
        original = host._pr
        host._pr = lambda: {**original(), "state": "open"}
        code = close_verb.main(
            ["--platform", platform, "--repo", f"{_OWNER}/{_REPO}", "--pr", "42",
             "--git-host-base-url", _FORGEJO_BASE, "--delete-branch"],
            token_provider=_Token(), authority_provider=_Allow(), opener=host.opener,
        )
        assert code == close_verb.EXIT_CLOSE_READBACK_FAILED
        assert host.routes == ["pr", "close", "pr"]


# -- one guard, three ways ---------------------------------------------------


def _open_pull(number: int, *, head: str, base: str = "main", repo: str = f"{_OWNER}/{_REPO}") -> dict:
    return {
        "number": number, "state": "open",
        "head": {"ref": head, "sha": _NEWER_SHA, "repo": {"full_name": repo}},
        "base": {"ref": base},
    }


def _merge(host: _StubHost, capsys, *extra: str, repo_path=None, head: str = _PR_SHA):
    """Run loadout-merge against *host*; (exit code, result object or None, stderr)."""
    make = forgejo_opener if host.platform == "forgejo" else github_opener
    pr_info = {**host._pr(), "state": "open", "title": "feat: a change", "number": 42}
    host.inner = make(pr_info=pr_info)
    overrides = {
        "--platform": host.platform, "--pr": "42", "--git-host-base-url": _FORGEJO_BASE,
        "--expected-head-sha": head,
    }
    argv = base_args(**overrides)
    if repo_path is not None:
        argv.remove("--no-post-merge-tree")
        argv += ["--repo-path", str(repo_path), "--skip-post-merge"]
    code = merge_verb.main(
        [*argv, *extra], token_provider=_Token(), authority_provider=_Allow(), opener=host.opener
    )
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.startswith('{"pr_number"')]
    return code, json.loads(lines[-1]) if lines else None, captured.err


def _branches(host: _StubHost, capsys, *extra: str, role: str | None = "merger", authority=None):
    """`clagentic-loadout branches` against *host*; (exit code, stdout, stderr)."""
    argv = [
        "--platform", host.platform, "--repo", f"{_OWNER}/{_REPO}",
        "--git-host-base-url", _FORGEJO_BASE, *(["--role", role] if role else []), *extra,
    ]
    code = branches_verb.main(
        argv, token_provider=_Token(), authority_provider=authority or _Allow(),
        opener=host.opener, identity_provider=lambda: Identity("merger", "configured"),
    )
    captured = capsys.readouterr()
    return code, captured.out, captured.err


_CASES = {
    "deletable": ({}, None),
    "base of an open pull request": (
        {"open_pulls": [_open_pull(7, head="other", base=_BRANCH)]}, "open-pr-base",
    ),
    "head of another open pull request": (
        {"open_pulls": [_open_pull(7, head=_BRANCH)]}, "open-pr-head",
    ),
    "its own pull request still listed as open": (
        {"open_pulls": [_open_pull(42, head=_BRANCH)]}, "open-pr-head",
    ),
    "an open one that a single paged read misses": (
        {
            "open_pulls": [
                _open_pull(8, head="one"),
                _open_pull(7, head="other", base=_BRANCH),
                _open_pull(9, head="two"),
            ],
            "page_cap": 1,
            "first_open_closes": True,
        },
        "open-pr-base",
    ),
    "a fork's open pull request of the same name": (
        {"open_pulls": [_open_pull(7, head=_BRANCH, repo="someone-else/fork")]}, None,
    ),
    "protected": ({"protected": True}, "protected"),
    "default": ({"head_ref": "trunk", "default_branch": "trunk"}, "default-branch"),
    "own base": ({"head_ref": "release", "base_ref": "release"}, "base-branch"),
    "moved since": ({"branch_tip": _NEWER_SHA}, "head-advanced"),
    "fork": ({"head_repo": "someone-else/fork"}, "fork-head"),
    "gone": ({"branch_tip": None}, "branch-absent"),
    "open list unreadable": ({"list_status": 403}, "open-prs-unreadable"),
}


@pytest.mark.parametrize("way", ["close", "merge", "branches"])
@pytest.mark.parametrize("case", _CASES)
def test_one_guard_decides_in_every_way(way, case, platform, capsys):
    overrides, reason = _CASES[case]
    host = _StubHost(platform, **overrides)
    if way == "close":
        code, payload, _ = _run(host, capsys, "--delete-branch")
        got = payload["branch_deletion"]
    elif way == "merge":
        code, payload, _ = _merge(host, capsys, "--delete-branch")
        got = payload["branch_deletion"]
    else:
        code, out, err = _branches(
            host, capsys, "--delete", "--include-closed", "--branch", host.head_ref, "--json"
        )
        if case == "open list unreadable":
            assert code == branches_verb.EXIT_LIST_FAILED and not host.deleted
            assert "HTTP 403" in err and "nothing was deleted" in err and not out
            return
        got = json.loads(out)["branches"][0]
    assert code == 0
    if reason is None:
        assert got["outcome"] == "deleted" and host.deleted == [host.head_ref]
        return
    assert (got["outcome"], got["reason"], host.deleted) == ("kept", reason, [])
    if reason.startswith("open-pr-"):
        assert f"#{42 if case.startswith('its own') else 7} " in got["detail"]


# -- loadout-merge -----------------------------------------------------------


def _branch_routes(host: _StubHost) -> set[str]:
    return {"repo", "branch", "delete", "pull-list"} & set(host.routes)


def test_merge_with_the_option_only_adds_the_deletion(platform, capsys):
    plain, asked = _StubHost(platform), _StubHost(platform)
    plain_code, plain_payload, plain_err = _merge(plain, capsys)
    code, payload, err = _merge(asked, capsys, "--delete-branch")

    assert (plain_code, code) == (0, 0)
    assert not _branch_routes(plain) and "branch deletion" not in plain_err
    assert payload.pop("branch_deletion") == {
        "outcome": "deleted", "branch": _BRANCH, "detail": f"head {_PR_SHA}", "commit": _PR_SHA,
    }
    assert payload == plain_payload
    added = [line for line in err.splitlines() if line.startswith("merge: branch deletion")]
    assert len(added) == 1
    # The attestation readback prints the time it ran.
    timeless = lambda lines: [re.sub(r"[0-9-]{10}T[0-9:.+]+", "T", line) for line in lines]
    kept = [line for line in err.splitlines() if line != added[0]]
    assert timeless(kept) == timeless(plain_err.splitlines())
    assert asked.calls[: len(plain.calls)] == plain.calls
    assert asked.routes[-1] == "delete"


@pytest.mark.parametrize(
    "overrides, outcome",
    [({"delete_status": 403}, "error"), ({"list_status": 403}, "kept"), ({"protected": True}, "kept")],
)
def test_merge_result_is_unchanged_by_a_branch_that_stays(platform, capsys, overrides, outcome):
    _, plain_payload, _ = _merge(_StubHost(platform), capsys)
    code, payload, err = _merge(_StubHost(platform, **overrides), capsys, "--delete-branch")
    deletion = payload.pop("branch_deletion")
    assert (code, deletion["outcome"], payload) == (0, outcome, plain_payload)
    assert deletion["reason"] and "merge-completion attestation posted" in err


@pytest.mark.parametrize(
    "case", ["stale head", "merge refused", "readback unconfirmed", "report only"]
)
def test_merge_that_did_not_land_deletes_nothing(platform, capsys, case):
    host = _StubHost(platform)
    extra, head = ["--delete-branch"], _PR_SHA
    if case == "stale head":
        head = _NEWER_SHA
    elif case == "report only":
        extra.append("--report-only")
    elif case == "readback unconfirmed":
        host.readback_merged = False
    elif case == "merge refused":
        real = host.opener

        def refusing(req, timeout=15):
            if req.full_url.endswith("/merge"):
                host._error(req, 409)
            return real(req, timeout=timeout)

        host.opener = refusing
    code, _, _ = _merge(host, capsys, *extra, head=head)
    assert (code == 0) == (case == "report only")
    assert not _branch_routes(host) and not host.deleted


@pytest.mark.parametrize("setting, code", [(True, 0), (False, 0), ("yes", 1)])
def test_merge_reads_the_repository_setting(platform, tmp_path, capsys, setting, code):
    repo = init_gate_repo(
        tmp_path / "repo", tracked_gate=None,
        deployment_merge={"delete_branch_after_merge": setting},
    )
    host = _StubHost(platform, pr_sha=repo.head_sha, branch_tip=repo.head_sha, base_sha=repo.base_sha)
    got, payload, err = _merge(host, capsys, repo_path=repo.path, head=repo.head_sha)
    assert got == code, err
    if setting is True:
        assert payload["branch_deletion"]["outcome"] == "deleted"
    elif setting is False:
        assert "branch_deletion" not in payload and not _branch_routes(host)
    else:
        assert "config.yaml" in err and "merge.delete_branch_after_merge" in err
        assert not any(method in ("POST", "PUT") for method, _ in host.calls)


# -- clagentic-loadout branches ----------------------------------------------


def _ended(number: int, head: str, sha: str, *, merged: bool, repo: str = f"{_OWNER}/{_REPO}") -> dict:
    return {
        "number": number, "state": "closed",
        "merged_at": "2026-01-01T00:00:00Z" if merged else None,
        "head": {"ref": head, "sha": sha, "repo": {"full_name": repo}},
        "base": {"ref": "main"},
    }


def _listing_host(platform: str, **overrides) -> _StubHost:
    host = _StubHost(platform, **overrides)
    host.branches = {
        "main": (_PR_SHA, False),
        "feat/merged": (_PR_SHA, False),
        "feat/closed": (_PR_SHA, False),
        "feat/moved": (_NEWER_SHA, False),
        "feat/own": (_PR_SHA, False),
    }
    host.pulls = [
        _ended(1, "feat/merged", _PR_SHA, merged=True),
        _ended(2, "feat/closed", _PR_SHA, merged=False),
        _ended(3, "feat/moved", _PR_SHA, merged=True),
    ]
    return host


def test_listing_reads_only_and_names_every_branch_once(platform, capsys):
    host = _listing_host(platform)
    argv = [
        "branches", "--platform", platform, "--repo", f"{_OWNER}/{_REPO}", "--role", "merger",
        "--git-host-base-url", _FORGEJO_BASE, "--json",
    ]
    real = branches_verb.main
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            branches_verb, "main",
            lambda args: real(
                args, token_provider=_Token(), opener=host.opener,
                identity_provider=lambda: Identity("merger", "configured"),
            ),
        )
        assert cli.main(argv) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1
    assert [(e["branch"], e["status"], e.get("reason"), e.get("pull_request")) for e in data["branches"]] == [
        ("main", "kept", "default-branch", None),
        ("feat/merged", "merged", None, 1),
        ("feat/closed", "closed", None, 2),
        ("feat/moved", "kept", "head-advanced", None),
        ("feat/own", "kept", "no-pull-request", None),
    ]
    assert {method for method, _ in host.calls} == {"GET"}


def test_forgejo_record_naming_the_live_tip_does_not_count_as_the_ended_head(capsys):
    host = _listing_host("forgejo")
    host.pulls = [_ended(3, "feat/moved", _NEWER_SHA, merged=True)]
    host.pull_refs = {3: _PR_SHA}
    _, out, _ = _branches(host, capsys, "--delete", "--branch", "feat/moved", "--json")
    assert json.loads(out)["branches"][0]["reason"] == "head-advanced" and not host.deleted


def test_listing_text_says_a_closed_branch_was_not_merged(platform, capsys):
    code, out, _ = _branches(_listing_host(platform), capsys)
    assert code == 0
    assert f"closed  feat/closed  {_PR_SHA}  #2  closed, not merged" in out.splitlines()


@pytest.mark.parametrize(
    "extra, deleted",
    [
        ([], []),
        (["--delete"], ["feat/merged"]),
        (["--delete", "--include-closed"], ["feat/merged", "feat/closed"]),
        (["--delete", "--branch", "feat/closed", "--branch", "feat/nope"], []),
    ],
)
def test_only_delete_deletes_and_closed_needs_its_own_flag(platform, capsys, extra, deleted):
    host = _listing_host(platform)
    code, out, _ = _branches(host, capsys, *extra, "--json")
    assert (code, host.deleted) == (0, deleted)
    entries = {e["branch"]: e for e in json.loads(out)["branches"]}
    for name in deleted:
        assert entries[name]["outcome"] == "deleted" and entries[name]["commit"] == _PR_SHA
    if "feat/nope" in extra:
        assert set(entries) == {"feat/closed", "feat/nope"}
        assert entries["feat/closed"]["reason"] == "closed-not-merged"
        assert entries["feat/nope"]["reason"] == "branch-absent"


def test_one_failed_deletion_does_not_stop_the_others(platform, capsys):
    host = _listing_host(platform, delete_fails_for={"feat/merged"})
    code, out, _ = _branches(host, capsys, "--delete", "--include-closed", "--json")
    entries = {e["branch"]: e for e in json.loads(out)["branches"]}
    assert code == branches_verb.EXIT_DELETE_FAILED and host.deleted == ["feat/closed"]
    assert (entries["feat/merged"]["outcome"], entries["feat/merged"]["reason"]) == ("error", "delete-failed")
    assert "denied" not in out


class _Deny:
    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        return False


@pytest.mark.parametrize(
    "extra, role, authority, expected, says",
    [
        (["--delete"], "merger", _Deny(), branches_verb.EXIT_AUTHORITY_DENIED, "no merge authority"),
        (["--delete", "--allowed-namespace", "elsewhere"], "merger", None,
         branches_verb.EXIT_NAMESPACE_DENIED, "namespace"),
        ([], None, None, branches_verb.EXIT_USAGE, "--role"),
        ([], "someone", None, branches_verb.EXIT_CALLER_INVOKER_MISMATCH, "attested"),
    ],
)
def test_listing_call_refuses_before_any_host_read(capsys, extra, role, authority, expected, says):
    host = _listing_host("forgejo")
    code, _, err = _branches(host, capsys, *extra, role=role, authority=authority)
    assert (code, host.calls) == (expected, [])
    assert says in err


def test_every_page_of_a_large_repository_is_read(platform, capsys):
    host = _StubHost(platform, page_cap=50)
    host.branches = {f"b{n}": (_PR_SHA, False) for n in range(1500)}
    host.pulls = [_ended(n, f"b{n % 1500}", _PR_SHA, merged=True) for n in range(2500)]
    code, out, _ = _branches(host, capsys, "--json")
    entries = json.loads(out)["branches"]
    assert code == 0 and len(entries) == 1500
    assert {e["status"] for e in entries} == {"merged"}


@pytest.mark.parametrize(
    "overrides, says",
    [
        ({"repeat_page": True}, "stopped advancing"),
        ({"fail_page": 2}, "HTTP 403"),
    ],
)
def test_a_short_list_ends_the_call_and_deletes_nothing(platform, capsys, overrides, says):
    host = _listing_host(platform, page_cap=2, **overrides)
    code, out, err = _branches(host, capsys, "--delete")
    assert (code, out, host.deleted) == (branches_verb.EXIT_LIST_FAILED, "", [])
    assert says in err


def test_a_list_past_the_page_limit_is_refused(platform, capsys, monkeypatch):
    monkeypatch.setattr(list_paging.read_all, "__kwdefaults__", {"max_pages": 2})
    code, _, err = _branches(_listing_host(platform, page_cap=1), capsys, "--delete")
    assert code == branches_verb.EXIT_LIST_FAILED and "more than 2 pages" in err
