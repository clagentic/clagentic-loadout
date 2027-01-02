"""test_merge_tag_release_verb.py — loadout-tag-release through its real main().

Every case drives merge.tag_release_verb.main with an injected opener that plays
one host (GitHub or Forgejo), an injected token provider and an injected
authority provider. No network and no git. The fake host's default branch is
named ``trunk`` so a verb that assumed another name could not pass. Cases are
table rows; the host records every call, so "writes nothing" and "makes no call
at all" are asserted on the record, not inferred.
"""

from __future__ import annotations

import io
import json
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest

from clagentic_loadout.merge import tag_release_verb as verb
from clagentic_loadout.transport import attestation
from clagentic_loadout.transport.credential_provider import CredentialProviderError
from clagentic_loadout.transport.git_host_api import DEFAULT_GIT_HOST_BASE_URL

_OWNER = "some-owner"
_REPO = "some-repo"
_TAG = "v0.1.0"
_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_OFF_BRANCH = "a" * 40
_UNKNOWN = "b" * 40
_TAG_OBJECT = "c" * 40
_WRONG = "d" * 40
_DEFAULT_BRANCH = "trunk"


class _Response:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(url: str, status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(b'{"message": "refused"}'))


class _Host:
    """One fake git host. `platform` picks the URL shapes; the other knobs shape
    the state and the failures a row needs."""

    def __init__(
        self,
        platform: str,
        *,
        tags: dict[str, str] | None = None,
        default_branch_status: int = 200,
        create_status: int = 201,
        tag_object_status: int = 201,
        readback_commit: str | None = None,
        page_size: int = 100,
        tag_list_status: int = 200,
    ):
        self.platform = platform
        self.tags: dict[str, tuple[str, str]] = {t: (c, "commit") for t, c in (tags or {}).items()}
        self.default_branch_status = default_branch_status
        self.create_status = create_status
        self.tag_object_status = tag_object_status
        self.readback_commit = readback_commit
        self.page_size = page_size
        self.tag_list_status = tag_list_status
        self.calls: list[tuple[str, str, dict | None]] = []

    @property
    def writes(self) -> list[tuple[str, str, dict | None]]:
        return [c for c in self.calls if c[0] != "GET"]

    def __call__(self, req, timeout=30):
        url = req.full_url
        path = urlsplit(url).path
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        method = req.get_method()
        self.calls.append((method, path, body))
        prefix = (
            f"/repos/{_OWNER}/{_REPO}"
            if self.platform == "github"
            else f"/api/v1/repos/{_OWNER}/{_REPO}"
        )
        assert path.startswith(prefix), f"unexpected path {path!r} for {self.platform}"
        route = path[len(prefix):]
        if route == "/tags" and method == "GET":
            status, payload = self._tag_list(int(parse_qs(urlsplit(url).query)["page"][0]))
        else:
            handler = self._github if self.platform == "github" else self._forgejo
            status, payload = handler(method, route, body)
        if status >= 300:
            raise _http_error(url, status)
        return _Response(status, payload)

    def _tag_list(self, page: int):
        """One page of the tag listing, the same shape on both platforms."""
        names = list(self.tags)[(page - 1) * self.page_size : page * self.page_size]
        return self.tag_list_status, [{"name": name} for name in names]

    def _reachability(self, route: str) -> tuple[bool, str]:
        branch, commit = route[len("/compare/"):].split("...")
        assert branch == _DEFAULT_BRANCH, f"compared against {branch!r}, not the default branch"
        return commit == _COMMIT, commit

    def _github(self, method: str, route: str, body):
        if route == "" and method == "GET":
            return self.default_branch_status, {"default_branch": _DEFAULT_BRANCH}
        if route.startswith("/compare/"):
            ok, commit = self._reachability(route)
            if commit == _UNKNOWN:
                return 404, {}
            return 200, {"status": "behind" if ok else "diverged"}
        if route.startswith("/git/ref/tags/"):
            tag = route.rsplit("/", 1)[1]
            if tag not in self.tags:
                return 404, {}
            sha, kind = self.tags[tag]
            if self.readback_commit and kind == "commit":
                sha = self.readback_commit
            return 200, {"object": {"sha": sha, "type": kind}}
        if route == "/git/tags" and method == "POST":
            return self.tag_object_status, {"sha": _TAG_OBJECT}
        if route == f"/git/tags/{_TAG_OBJECT}":
            return 200, {"object": {"sha": self.readback_commit or _COMMIT}}
        if route == "/git/refs" and method == "POST":
            if self.create_status != 201:
                return self.create_status, {"message": "refused"}
            tag = body["ref"].rsplit("/", 1)[1]
            self.tags[tag] = (body["sha"], "tag" if body["sha"] == _TAG_OBJECT else "commit")
            return 201, {"object": {"sha": body["sha"]}}
        raise AssertionError(f"unexpected GitHub call {method} {route}")

    def _forgejo(self, method: str, route: str, body):
        if route == "" and method == "GET":
            return self.default_branch_status, {"default_branch": _DEFAULT_BRANCH}
        if route.startswith("/compare/"):
            ok, commit = self._reachability(route)
            if commit == _UNKNOWN:
                return 404, {}
            return 200, {"total_commits": 0 if ok else 1, "commits": []}
        if route.startswith("/tags/"):
            tag = route.rsplit("/", 1)[1]
            if tag not in self.tags:
                return 404, {}
            sha, _kind = self.tags[tag]
            return 200, {"name": tag, "id": _TAG_OBJECT, "commit": {"sha": self.readback_commit or sha}}
        if route == "/tags" and method == "POST":
            if self.create_status != 201:
                return self.create_status, {"message": "refused"}
            self.tags[body["tag_name"]] = (body["target"], "commit")
            return 201, {"id": _TAG_OBJECT, "name": body["tag_name"]}
        raise AssertionError(f"unexpected Forgejo call {method} {route}")


class _Tokens:
    def __init__(self):
        self.resolved_for: list[str] = []

    def resolve_token(self, role: str) -> str:
        self.resolved_for.append(role)
        return "tok-123"


class _NoTokens:
    def resolve_token(self, role: str) -> str:
        raise AssertionError(f"no credential may be resolved here (role={role!r})")


class _MissingTokens:
    def resolve_token(self, role: str) -> str:
        raise CredentialProviderError("no credentials configured for this role")


class _Authority:
    def __init__(self, allowed: bool):
        self.allowed = allowed
        self.asked = False

    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        self.asked = True
        return self.allowed


class _NoAuthority:
    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        raise AssertionError("the authority provider must not be consulted here")


def _argv(platform: str, *, tag: str = _TAG, commit: str = _COMMIT, extra: tuple[str, ...] = ()):
    return [
        "--platform", platform, "--repo", f"{_OWNER}/{_REPO}",
        "--tag", tag, "--commit", commit, *extra,
    ]


def _run(argv, host=None, *, tokens=None, authority=None, **kwargs):
    code = verb.main(
        argv,
        token_provider=tokens if tokens is not None else _Tokens(),
        authority_provider=authority if authority is not None else _Authority(True),
        opener=host,
        **kwargs,
    )
    return code


def _envelope(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


_PLATFORMS = ["github", "forgejo"]


class TestHelpAndUsage:
    def test_help_and_version_exit_ok(self):
        assert verb.main(["--help"]) == verb.EXIT_OK
        assert verb.main(["--version"]) == verb.EXIT_OK

    @pytest.mark.parametrize(
        "argv, code",
        [
            (["--repo", f"{_OWNER}/{_REPO}", "--tag", _TAG, "--commit", _COMMIT], 2),
            (["--platform", "github", "--repo", f"{_OWNER}/{_REPO}", "--commit", _COMMIT], 2),
            (_argv("github", extra=("--annotated",)), verb.EXIT_USAGE),
            (_argv("github", extra=("--message", "text")), verb.EXIT_USAGE),
            (
                ["--platform", "github", "--repo", "not-owner-slash-repo", "--tag", _TAG,
                 "--commit", _COMMIT],
                verb.EXIT_USAGE,
            ),
        ],
        ids=["no-platform", "no-tag", "annotated-without-message", "message-without-annotated",
             "malformed-repo"],
    )
    def test_usage_rows(self, argv, code):
        host = _Host("github")
        assert _run(argv, host, tokens=_NoTokens(), authority=_NoAuthority()) == code
        assert host.calls == []


class TestGuardChain:
    def test_namespace_outside_the_configured_one_refuses_before_authority_and_credential(self):
        host = _Host("github")
        code = _run(
            _argv("github", extra=("--allowed-namespace", "another-owner")),
            host, tokens=_NoTokens(), authority=_NoAuthority(),
        )
        assert code == verb.EXIT_NAMESPACE_DENIED
        assert host.calls == []

    def test_no_merge_authority_refuses_before_any_credential_or_call(self):
        host = _Host("github")
        authority = _Authority(False)
        code = _run(_argv("github"), host, tokens=_NoTokens(), authority=authority)
        assert code == verb.EXIT_AUTHORITY_DENIED
        assert authority.asked
        assert host.calls == []

    def test_static_provider_with_no_authorized_role_denies(self):
        host = _Host("github")
        code = verb.main(_argv("github"), token_provider=_NoTokens(), opener=host)
        assert code == verb.EXIT_AUTHORITY_DENIED
        assert host.calls == []

    @pytest.mark.parametrize("platform", _PLATFORMS)
    def test_missing_credentials_is_token_fetch_failed(self, platform):
        host = _Host(platform)
        assert _run(_argv(platform), host, tokens=_MissingTokens()) == verb.EXIT_TOKEN_FETCH_FAILED
        assert host.calls == []


#: (id, tag, commit, expected code, the value the message must name). Shape
#: refusals are made without any host call.
_SHAPE_REFUSALS = [
    ("no-v-prefix", "1.0.0", _COMMIT, verb.EXIT_TAG_NAME_INVALID, "1.0.0"),
    ("two-parts", "v1.0", _COMMIT, verb.EXIT_TAG_NAME_INVALID, "v1.0"),
    ("leading-zero", "v01.0.0", _COMMIT, verb.EXIT_TAG_NAME_INVALID, "v01.0.0"),
    ("build-metadata", "v1.0.0+build", _COMMIT, verb.EXIT_TAG_NAME_INVALID, "v1.0.0+build"),
    ("free-text", "release-1", _COMMIT, verb.EXIT_TAG_NAME_INVALID, "release-1"),
    ("abbreviated-sha", _TAG, _COMMIT[:7], verb.EXIT_COMMIT_NOT_FULL_SHA, _COMMIT[:7]),
    ("branch-name-as-sha", _TAG, _DEFAULT_BRANCH, verb.EXIT_COMMIT_NOT_FULL_SHA, _DEFAULT_BRANCH),
    ("uppercase-sha", _TAG, _COMMIT.upper(), verb.EXIT_COMMIT_NOT_FULL_SHA, _COMMIT.upper()),
]

#: Refusals that need the host. (id, host kwargs, commit, expected code, named value)
_HOST_REFUSALS = [
    ("tag-exists", {"tags": {_TAG: _COMMIT}}, _COMMIT, verb.EXIT_TAG_EXISTS, _TAG),
    ("off-default-branch", {}, _OFF_BRANCH, verb.EXIT_COMMIT_OFF_DEFAULT_BRANCH, _OFF_BRANCH),
    ("commit-unknown-to-host", {}, _UNKNOWN, verb.EXIT_COMMIT_OFF_DEFAULT_BRANCH, _UNKNOWN),
]


class TestRefusalsBeforeAnyWrite:
    @pytest.mark.parametrize("platform", _PLATFORMS)
    @pytest.mark.parametrize("tag, commit, code, named", [r[1:] for r in _SHAPE_REFUSALS],
                             ids=[r[0] for r in _SHAPE_REFUSALS])
    def test_shape_refusals_name_the_value_and_touch_no_host(
        self, platform, tag, commit, code, named, capsys
    ):
        host = _Host(platform)
        tokens = _NoTokens()
        assert _run(_argv(platform, tag=tag, commit=commit), host, tokens=tokens) == code
        assert named in capsys.readouterr().err
        assert host.calls == []

    @pytest.mark.parametrize("platform", _PLATFORMS)
    @pytest.mark.parametrize("kwargs, commit, code, named", [r[1:] for r in _HOST_REFUSALS],
                             ids=[r[0] for r in _HOST_REFUSALS])
    def test_host_refusals_name_the_value_and_write_nothing(
        self, platform, kwargs, commit, code, named, capsys
    ):
        host = _Host(platform, **kwargs)
        assert _run(_argv(platform, commit=commit), host) == code
        assert named in capsys.readouterr().err
        assert host.writes == []

    @pytest.mark.parametrize("platform", _PLATFORMS)
    def test_unreadable_default_branch_refuses_before_any_write(self, platform):
        host = _Host(platform, default_branch_status=500)
        assert _run(_argv(platform), host) == verb.EXIT_HOST_FACT_UNAVAILABLE
        assert host.writes == []


#: (id, platform, extra argv, expected write sequence as (method, route suffix)).
_CREATIONS = [
    ("github-lightweight", "github", (), [("POST", "/git/refs")]),
    ("github-annotated", "github", ("--annotated", "--message", "first"),
     [("POST", "/git/tags"), ("POST", "/git/refs")]),
    ("forgejo-lightweight", "forgejo", (), [("POST", "/tags")]),
    ("forgejo-annotated", "forgejo", ("--annotated", "--message", "first"), [("POST", "/tags")]),
]


class TestCreation:
    @pytest.mark.parametrize("platform, extra, writes", [r[1:] for r in _CREATIONS],
                             ids=[r[0] for r in _CREATIONS])
    def test_creates_the_tag_and_reads_it_back(self, platform, extra, writes, capsys):
        host = _Host(platform)
        tokens = _Tokens()
        assert _run(_argv(platform, extra=extra), host, tokens=tokens) == verb.EXIT_OK
        assert tokens.resolved_for
        assert [(m, p.split(f"/{_REPO}", 1)[1]) for m, p, _ in host.writes] == writes
        envelope = _envelope(capsys)
        annotated = bool(extra)
        assert envelope["repo"] == f"{_OWNER}/{_REPO}"
        assert envelope["tag"] == _TAG
        assert envelope["commit"] == _COMMIT
        assert envelope["annotated"] is annotated
        assert envelope["default_branch"] == _DEFAULT_BRANCH
        assert envelope["readback_sha"] == _COMMIT
        assert envelope["platform_response_id"] == (
            _TAG_OBJECT if annotated or platform == "forgejo" else _COMMIT
        )
        assert envelope["readback"]["verified"] is True
        assert envelope["readback"]["source"] == "api_get"

    def test_github_annotated_ref_points_at_the_tag_object_and_object_at_the_commit(self):
        host = _Host("github")
        _run(_argv("github", extra=("--annotated", "--message", "first")), host)
        (_, _, tag_body), (_, _, ref_body) = host.writes
        assert tag_body == {"tag": _TAG, "message": "first", "object": _COMMIT, "type": "commit"}
        assert ref_body == {"ref": f"refs/tags/{_TAG}", "sha": _TAG_OBJECT}

    def test_forgejo_lightweight_sends_no_message_and_annotated_sends_it(self):
        light, annotated = _Host("forgejo"), _Host("forgejo")
        _run(_argv("forgejo"), light)
        _run(_argv("forgejo", extra=("--annotated", "--message", "first")), annotated)
        assert light.writes[0][2] == {"tag_name": _TAG, "target": _COMMIT}
        assert annotated.writes[0][2] == {"tag_name": _TAG, "target": _COMMIT, "message": "first"}

    @pytest.mark.parametrize("platform", _PLATFORMS)
    def test_readback_that_does_not_resolve_to_the_commit_fails(self, platform, capsys):
        host = _Host(platform, readback_commit=_WRONG)
        assert _run(_argv(platform), host) == verb.EXIT_TAG_READBACK_FAILED
        assert _WRONG in capsys.readouterr().err


#: (id, platform, host kwargs, extra argv, expected code)
_CREATE_FAILURES = [
    ("github-ref-refused", "github", {"create_status": 422}, (), verb.EXIT_TAG_CREATE_FAILED),
    ("github-tag-object-refused", "github", {"tag_object_status": 422},
     ("--annotated", "--message", "first"), verb.EXIT_TAG_CREATE_FAILED),
    ("forgejo-server-error", "forgejo", {"create_status": 500}, (), verb.EXIT_TAG_CREATE_FAILED),
    ("forgejo-no-tag-route", "forgejo", {"create_status": 404}, (), verb.EXIT_HOST_UNSUPPORTED),
    ("forgejo-method-not-allowed", "forgejo", {"create_status": 405}, (), verb.EXIT_HOST_UNSUPPORTED),
]


class TestCreateFailure:
    @pytest.mark.parametrize("platform, kwargs, extra, code", [r[1:] for r in _CREATE_FAILURES],
                             ids=[r[0] for r in _CREATE_FAILURES])
    def test_failed_create_has_its_own_code_and_no_envelope(self, platform, kwargs, extra, code, capsys):
        host = _Host(platform, **kwargs)
        assert _run(_argv(platform, extra=extra), host) == code
        assert capsys.readouterr().out == ""

    def test_unsupported_forgejo_refusal_names_the_host(self, capsys):
        host = _Host("forgejo", create_status=404)
        assert _run(_argv("forgejo"), host) == verb.EXIT_HOST_UNSUPPORTED
        assert urlsplit(DEFAULT_GIT_HOST_BASE_URL).netloc in capsys.readouterr().err


#: Tags the host holds for the release rules: both channels, and names that are
#: no version.
_RELEASED = ("v1.0.0", "v2.0.0-beta.9", "v1.9.0", "nightly", "v3")

#: (id, tag, host tags, extra argv, expected code, what stderr names). A text
#: file's name in argv is replaced by its path.
_RULES = [
    ("older-than-the-last-stable", "v1.5.0", _RELEASED, (), verb.EXIT_NOT_IN_ORDER, "'1.9.0'"),
    ("older-than-the-last-prerelease", "v2.0.0-beta.2", _RELEASED, (), verb.EXIT_NOT_IN_ORDER,
     "'2.0.0-beta.9'"),
    ("newer-by-number-not-by-text", "v1.10.0", _RELEASED, (), verb.EXIT_OK, None),
    ("stable-after-its-prereleases", "v2.0.0", _RELEASED, (), verb.EXIT_OK, None),
    ("older-line-with-its-last-named", "v1.0.1", _RELEASED, ("--last-version", "1.0.0"),
     verb.EXIT_OK, None),
    ("not-newer-than-the-named-one", "v1.0.1", _RELEASED, ("--last-version", "v1.0.1"),
     verb.EXIT_NOT_IN_ORDER, "'1.0.1'"),
    ("channel-names-whose-last-is-read", "v1.5.0", _RELEASED, ("--channel", "prerelease"),
     verb.EXIT_NOT_IN_ORDER, "'2.0.0-beta.9'"),
    ("prerelease-to-stable", "v3.0.0-rc.1", _RELEASED, ("--channel", "stable"),
     verb.EXIT_NOT_IN_ORDER, "stable channel"),
    ("another-product-version", _TAG, (), ("--product-version", "0.2.0"), verb.EXIT_NOT_IN_ORDER,
     "'0.2.0'"),
    ("text-too-long", _TAG, (), ("--text", "long.md", "--limit", "5"), verb.EXIT_NOT_IN_ORDER,
     "6 characters"),
    ("two-faults-in-one-run", _TAG, (), ("--product-version", "0.2.0", "--text", "long.md",
     "--limit", "5"), verb.EXIT_NOT_IN_ORDER, ("6 characters", "'0.2.0'")),
    ("all-given-and-in-order", _TAG, (), ("--product-version", "0.1.0", "--channel", "stable",
     "--last-version", "none", "--text", "long.md"), verb.EXIT_OK, None),
    ("unreadable-text", _TAG, (), ("--text", "absent.md"), verb.EXIT_TEXT_UNREADABLE, "absent.md"),
    ("refused-caller-reads-no-file", _TAG, (), ("--role", "merger", "--text", "absent.md"),
     verb.EXIT_CALLER_INVOKER_MISMATCH, "merger"),
    ("last-version-no-version", _TAG, (), ("--last-version", "latest"), verb.EXIT_USAGE, "latest"),
]


class TestReleaseRules:
    @pytest.mark.parametrize("dry_run", [(), ("--dry-run",)], ids=["create", "dry-run"])
    @pytest.mark.parametrize("tag, tags, extra, code, named", [r[1:] for r in _RULES],
                             ids=[r[0] for r in _RULES])
    def test_rules_apply_before_any_write(
        self, tag, tags, extra, code, named, dry_run, tmp_path, capsys
    ):
        (tmp_path / "long.md").write_text("123456", encoding="utf-8")
        extra = tuple(str(tmp_path / a) if a.endswith(".md") else a for a in extra)
        host = _Host("github", tags={t: _COMMIT for t in tags})
        argv = _argv("github", tag=tag, extra=(*extra, *dry_run))
        # A row that names a role runs as another identity than it names.
        identity = attestation.Identity("builder", attestation.SOURCE_CONFIGURED)
        kwargs = {"identity_provider": lambda: identity} if "--role" in extra else {}
        assert _run(argv, host, **kwargs) == code
        if code != verb.EXIT_OK:
            err = capsys.readouterr().err
            for part in named if isinstance(named, tuple) else (named,):
                assert part in err
            assert host.writes == []

    @pytest.mark.parametrize("platform", _PLATFORMS)
    def test_the_newest_tag_is_found_on_a_later_page(self, platform, capsys):
        host = _Host(platform, tags={t: _COMMIT for t in ("v0.1.1", "v0.1.2", "v0.9.0")},
                     page_size=1)
        assert _run(_argv(platform, tag="v0.2.0"), host) == verb.EXIT_NOT_IN_ORDER
        assert "'0.9.0'" in capsys.readouterr().err
        assert host.writes == []

    @pytest.mark.parametrize("platform", _PLATFORMS)
    def test_unreadable_tag_list_refuses_before_any_write(self, platform):
        host = _Host(platform, tag_list_status=500)
        assert _run(_argv(platform), host) == verb.EXIT_HOST_FACT_UNAVAILABLE
        assert host.writes == []

    def test_the_result_names_what_was_not_checked(self, capsys):
        assert _run(_argv("github"), _Host("github")) == verb.EXIT_OK
        assert _envelope(capsys)["not_checked"] == ["product-version", "channel", "text-length"]


class TestDryRun:
    @pytest.mark.parametrize("platform", _PLATFORMS)
    @pytest.mark.parametrize("extra", [(), ("--annotated", "--message", "first")],
                             ids=["lightweight", "annotated"])
    def test_prints_the_plan_and_writes_nothing(self, platform, extra, capsys):
        host = _Host(platform)
        assert _run(_argv(platform, extra=("--dry-run", *extra)), host) == verb.EXIT_OK
        assert host.writes == []
        envelope = _envelope(capsys)
        assert envelope["dry_run"] is True
        assert envelope["tag"] == _TAG
        assert envelope["commit"] == _COMMIT
        assert envelope["default_branch"] == _DEFAULT_BRANCH
        assert "readback" not in envelope

    @pytest.mark.parametrize("platform", _PLATFORMS)
    def test_dry_run_still_refuses_an_existing_tag(self, platform):
        host = _Host(platform, tags={_TAG: _COMMIT})
        assert _run(_argv(platform, extra=("--dry-run",)), host) == verb.EXIT_TAG_EXISTS
        assert host.writes == []
