"""Credentialed requests go to the configured git host.

One table over every verb that sends a token to Forgejo or hands one to git,
each driven through its own entry point. The other host is a real HTTP server on
the loopback interface and the token is a dummy: the server must see no
credential and the token provider must record no mint."""

from __future__ import annotations

import io
import json
import subprocess
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.acquire import verb as acquire_verb
from clagentic_loadout.acquire.forgejo_backend import ForgejoAcquireBackend
from clagentic_loadout.acquire.github_backend import GithubAcquireBackend
from clagentic_loadout.ci import verb as ci_verb
from clagentic_loadout.doctor import checks as doctor_checks
from clagentic_loadout.doctor.git_host_check import check_git_host_destination
from clagentic_loadout.merge import close_verb, post_merge_verb, procedure_verb, tag_release_verb
from clagentic_loadout.merge import verb as merge_verb
from clagentic_loadout.push import verb as push_verb
from clagentic_loadout.review import cli as review_cli
from clagentic_loadout.review import ruling_verb
from clagentic_loadout.review import verb as review_verb
from clagentic_loadout.review.policy_reader import GitPolicyReader, HostPolicyReader
from clagentic_loadout.review.policy_source import DISPOSITIONS_PATH, PROFILE_PATH
from clagentic_loadout.transport import git_host_api, provider_config
from clagentic_loadout.transport.credential_provider import CredentialProviderError
from tests._review_cli_support import identity_provider, make_diff
from tests._review_evaluate_support import commit_files, facts, make_repo
from tests._support.fakes import RecordingTokenProvider, json_resp
from tests._support.review_host import FORGEJO_BASE_URL, ReviewHost

pytestmark = pytest.mark.real_destination_rule

CONFIGURED = "https://git.example.com"
HEAD = "a" * 40
BASE_URL_ENV = "CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL"
#: A value whose credentials part holds an unencoded "/", and the parts of it.
UNREADABLE = "http://someone:40917/hidden-part@git.example.com"
UNREADABLE_PARTS = ("someone", "40917", "hidden-part")


class _Recorder(BaseHTTPRequestHandler):
    def _answer(self):
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization")))
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        # A git client presents its credential only when challenged.
        challenge = ".git/" in self.path and self.headers.get("Authorization") is None
        body = b"{}"
        self.send_response(401 if challenge else 200)
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _answer

    def log_message(self, format, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    httpd.seen = []
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


@dataclass
class Ctx:
    root: Path
    url: str
    provider: RecordingTokenProvider
    monkeypatch: pytest.MonkeyPatch

    @property
    def cfg(self) -> Path:
        return self.root / "user-config"

    def configure(self, **sections) -> None:
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / "config.yaml").write_text(yaml.safe_dump(sections), encoding="utf-8")

    def base(self) -> list[str]:
        return ["--git-host-base-url", self.url]

    def checkout(self, *, remote: str | None = None) -> Path:
        repo = self.root / "checkout"

        def git(*args):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

        repo.mkdir()
        git("init", "-q", "-b", "main")
        git("config", "user.email", "author@example.com")
        git("config", "user.name", "Author")
        git("commit", "-q", "--allow-empty", "-m", "chore: base")
        git("checkout", "-q", "-b", "feature")
        git("commit", "-q", "--allow-empty", "-m", "feat: work")
        if remote is not None:
            git("remote", "add", "origin", remote)
        return repo


@pytest.fixture
def ctx(tmp_path, server, monkeypatch) -> Ctx:
    context = Ctx(
        root=tmp_path,
        url=f"http://127.0.0.1:{server.server_address[1]}",
        provider=RecordingTokenProvider("dummy-token"),
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", context.cfg)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    for name in (BASE_URL_ENV, "FORGEJO_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    context.configure(
        forgejo={"base_url": CONFIGURED},
        review={"profiles": {"reviewer": {"carrier": ["true"]}}},
        rulings={"path": str(tmp_path / "rulings.json")},
    )
    return context


# --- the sender table --------------------------------------------------------


def _git_host_api(*path):
    def call(ctx: Ctx, *extra: str) -> int:
        return git_host_api.main(
            ["--caller", "builder", *extra, "GET", *(path or ("/api/v1/user",))],
            token_provider=ctx.provider,
        )

    return call


def _api_option(ctx):
    return _git_host_api()(ctx, *ctx.base())


def _api_env(ctx):
    ctx.monkeypatch.setenv(BASE_URL_ENV, ctx.url)
    return _git_host_api()(ctx)


def _api_absolute_path(ctx):
    return _git_host_api(f"{ctx.url}/api/v1/user")(ctx, *ctx.base())


def _api_relative_path(ctx):
    authority = ctx.url.split("//")[1]
    return _git_host_api(f"@{authority}/api/v1/user")(ctx)


def _review_post(*extra):
    def call(ctx: Ctx) -> int:
        ctx.monkeypatch.setattr(
            "sys.stdin", io.TextIOWrapper(io.BytesIO(b'{"body": "text"}'))
        )
        return review_verb.main(
            ["--caller", "reviewer", "--platform", "forgejo", *ctx.base(), *extra],
            token_provider=ctx.provider,
        )

    return call


def _review(command, *extra):
    def call(ctx: Ctx) -> int:
        rest = [part.format(root=ctx.root) for part in extra]
        if command == "post":
            findings = ctx.root / "findings.json"
            findings.write_text("[]", encoding="utf-8")
            rest += ["--findings", str(findings), "--head-sha", HEAD]
        return review_cli.main(
            [
                command, "--caller", "reviewer", "--repo", "o/r", "--pr", "42",
                "--platform", "forgejo", *ctx.base(), *rest,
            ],
            token_provider=ctx.provider,
            identity_provider=identity_provider("reviewer"),
            config_root=ctx.cfg,
            run_root=ctx.root / "runs",
        )

    return call


def _acquire(ctx):
    return acquire_verb.main(
        ["--caller", "reviewer", "--platform", "forgejo", *ctx.base(), "o/r", "42"],
        token_provider=ctx.provider,
    )


def _merge_args(ctx, *extra):
    return [
        "--role", "merger", "--platform", "forgejo", "--repo", "o/r", "--pr", "42",
        "--authorized-role", "merger", *ctx.base(), *extra,
    ]


def _merge(ctx):
    return merge_verb.main(
        _merge_args(
            ctx, "--expected-head-sha", HEAD, "--required-reviewer", "reviewer:reviewer",
            "--skip-post-merge",
        ),
        token_provider=ctx.provider,
    )


def _close(ctx):
    return close_verb.main(_merge_args(ctx), token_provider=ctx.provider)


def _post_merge(ctx):
    return post_merge_verb.main(
        _merge_args(ctx, "--repo-path", str(ctx.checkout())), token_provider=ctx.provider
    )


def _tag_release(ctx):
    return tag_release_verb.main(
        [
            "--role", "merger", "--platform", "forgejo", "--repo", "o/r", "--tag", "v1.0.0",
            "--commit", HEAD, "--authorized-role", "merger", *ctx.base(),
        ],
        token_provider=ctx.provider,
    )


def _merge_procedure(ctx):
    return procedure_verb.main(
        [
            "--caller", "merger", "--role", "merger", "--platform", "forgejo", "--repo", "o/r",
            "--pr", "42", "--repo-path", str(ctx.checkout()), *ctx.base(),
        ],
        token_provider=ctx.provider,
        identity_provider=identity_provider("merger"),
        config_root=ctx.cfg,
    )


def _ci(ctx):
    return ci_verb.main(
        ["--caller", "builder", "--platform", "forgejo", "--repo", "o/r", "--run", "7", *ctx.base()],
        operation="cancel",
        token_provider=ctx.provider,
    )


def _ruling(ctx):
    return ruling_verb.main(
        [
            "--role", "merger", "record", "--platform", "forgejo", "--repo", "o/r", "--pr", "42",
            "--fence-comment", "1", "--fingerprint", "fp2:0123456789abcdef",
            "--kind", "false_positive", "--rationale", "checked", "--requested-by", "someone",
            "--source-ref", "note 1", *ctx.base(),
        ],
        token_provider=ctx.provider,
        identity_provider=identity_provider("merger"),
        config_root=ctx.cfg,
    )


def _push(*extra):
    def call(ctx: Ctx) -> int:
        repo = ctx.checkout(remote=f"{ctx.url}/o/r.git")
        ctx.monkeypatch.setattr(
            "sys.stdin", io.TextIOWrapper(io.BytesIO(b'{"body": "text"}'))
        )
        return push_verb.main(
            ["--caller", "builder", "--platform", "forgejo", "--repo-path", str(repo), *extra],
            token_provider=ctx.provider,
        )

    return call


class _NoCredential:
    def resolve_token(self, role: str) -> str:
        raise CredentialProviderError("none for this platform")


def _doctor_probe(ctx):
    results = doctor_checks.check_credential_validity(
        caller="builder",
        config_root=ctx.cfg,
        env={BASE_URL_ENV: ctx.url},
        token_provider_forgejo=ctx.provider,
        token_provider_github=_NoCredential(),
    )
    print("\n".join(result.summary for result in results))
    return 0 if all(result.ok for result in results) else 1


SENDERS = {
    "git-host-api, option": _api_option,
    "git-host-api, environment": _api_env,
    "git-host-api, absolute path": _api_absolute_path,
    "git-host-api, relative path": _api_relative_path,
    "review-post": _review_post("--body-stdin", "o/r", "42"),
    "review-post, delete own comment": _review_post("--delete-own-comment", "5", "o/r"),
    "review run": _review("run"),
    "review post": _review("post"),
    "review open": _review("open"),
    "review stage": _review("stage", "--out", "{root}/stage"),
    "review procedure": _review("procedure", "--role", "reviewer", "--out", "{root}/out"),
    "review churn": _review("churn"),
    "ruling record": _ruling,
    "acquire": _acquire,
    "merge": _merge,
    "merge procedure": _merge_procedure,
    "close": _close,
    "post-merge": _post_merge,
    "tag release": _tag_release,
    "ci cancel": _ci,
    "push, create": _push("--title", "feat: work", "--body-stdin"),
    "push, update": _push("--update-pr", "--pr", "1", "--title", "feat: work"),
    "doctor probe": _doctor_probe,
}


@pytest.mark.parametrize("sender", SENDERS.values(), ids=SENDERS.keys())
def test_a_credentialed_request_goes_to_the_configured_host(sender, ctx, server, capsys):
    code = sender(ctx)

    output = "".join(capsys.readouterr())
    assert [header for _, _, header in server.seen if header] == []
    assert ctx.provider.resolved_for == []
    assert code != 0
    assert "forgejo.base_url" in output
    assert "dummy-token" not in output


# --- what is accepted --------------------------------------------------------


def _sections(url: str) -> dict:
    return {
        "forgejo.base_url": {"forgejo": {"base_url": url}},
        "git_host.base_url": {"git_host": {"base_url": url}},
        "read list": {"read_host_guard": {"allowed_hosts": [url]}},
        "push list": {"push_host_guard": {"allowed_hosts": url}},
    }


@pytest.mark.parametrize("key", ["forgejo.base_url", "git_host.base_url", "read list", "push list"])
def test_a_host_the_config_names_receives_the_request(key, ctx, server, capsys):
    ctx.configure(**_sections(ctx.url)[key])

    assert _git_host_api()(ctx, *ctx.base()) == 0

    assert server.seen == [("GET", "/api/v1/user", "token dummy-token")]
    assert capsys.readouterr().out == "{}"


@pytest.mark.parametrize(
    "sections, says",
    [
        (None, "(this file does not exist)"),
        ({}, "it names no git host"),
        ({"forgejo": {"base_url": "http://127.0.0.1:9"}}, "127.0.0.1:9 (forgejo.base_url)"),
        ({"forgejo": {"base_url": CONFIGURED}}, f"{CONFIGURED} (forgejo.base_url)"),
        ({"forgejo": {"base_url": UNREADABLE}}, "the value of forgejo.base_url cannot be read"),
    ],
    ids=[
        "no config file", "no git host", "same host, another port", "names the scheme",
        "unreadable value",
    ],
)
def test_a_refusal_names_the_file_the_key_and_an_example(sections, says, ctx, server, capsys):
    path = ctx.cfg / "config.yaml"
    if sections is None:
        path.unlink()
    else:
        ctx.configure(**sections)
    ctx.monkeypatch.setenv(BASE_URL_ENV, ctx.url.replace("//", "//user:hidden-part@"))

    assert _git_host_api()(ctx) == git_host_api.EXIT_HOST_DENIED

    err = capsys.readouterr().err
    for expected in (str(path), says, "forgejo.base_url", "base_url: https://git.example.com"):
        assert expected in err
    assert not [part for part in UNREADABLE_PARTS if part in err]
    assert server.seen == [] and ctx.provider.resolved_for == []


def _base_url(entry: str) -> dict:
    return {"forgejo": {"base_url": entry}}


def _listed(entry: str) -> dict:
    # The push list: git-host-api's own read guard does not consult it, so the
    # row shows the destination rule alone.
    return {"push_host_guard": {"allowed_hosts": [entry]}}


H = "git.example.com"


@pytest.mark.parametrize(
    "configured, address, accepted",
    [
        (_base_url(f"https://{H}"), f"http://{H}", False),
        (_base_url(f"http://{H}"), f"https://{H}", False),
        (_base_url(f"https://{H}"), f"https://{H}:443", True),
        (_base_url(f"https://{H}:443"), f"https://{H}", True),
        (_base_url(f"http://{H}"), f"http://{H}:80", True),
        (_base_url(f"http://{H}:80"), f"http://{H}", True),
        (_base_url(f"https://{H}"), f"https://{H}:80", False),
        (_base_url(f"http://{H}"), f"http://{H}:443", False),
        (_base_url(H), f"http://{H}", True),
        (_base_url(H), f"https://{H}", True),
        (_base_url(H), f"https://{H}:443", False),
        (_base_url(f"{H}:443"), f"https://{H}", False),
        (_listed(f"https://{H}"), f"http://{H}", False),
        (_listed(f"https://{H}:443"), f"https://{H}", True),
        (_listed(H), f"http://{H}", True),
        (_base_url(f"http://{H}"), f"http://{H}%23.other.test", False),
        (_base_url(f"http://{H}"), f"http://{H}%3F.other.test", False),
        (_base_url(f"http://{H}"), f"http://{H}%5C.other.test", False),
        (_base_url(f"http://{H}"), f"http://{H}%20.other.test", False),
        (_base_url(f"http://{H}"), f"http://{H}%01.other.test", False),
        (_base_url(f"http://{H}"), f"http://{H}\\.other.test", False),
        (_base_url(f"http://{H}"), f"http://{H} .other.test", False),
        (_base_url(f"http://{H}"), f"http://{H}\x01.other.test", False),
        (_base_url(f"http://{H}"), f"http://someone@{H}", False),
        (_base_url(f"http://{H}"), f"http://someone%40{H}", False),
        (_base_url(f"http://{H}"), "http://:80", False),
        (_base_url(f"http://{H}"), f"http://{H}:port", False),
        # The client ends the authority at a plain "#" or "?".
        (_base_url(f"http://{H}"), f"http://{H}#.other.test", True),
        (_base_url(f"http://{H}"), f"http://{H}?.other.test", True),
        (_base_url(UNREADABLE), f"http://{H}", False),
        (_listed(UNREADABLE), "http://someone:40917", False),
    ],
)
def test_a_configured_entry_accepts_its_scheme_and_port(configured, address, accepted, ctx):
    ctx.configure(**configured)
    sent = []

    def opener(req, timeout=15):
        sent.append(req.full_url)
        return json_resp(200, {})

    code = git_host_api.main(
        ["--caller", "builder", "--git-host-base-url", address, "GET", "/api/v1/user"],
        token_provider=ctx.provider,
        opener=opener,
    )

    assert code == (0 if accepted else git_host_api.EXIT_HOST_DENIED)
    assert sent == ([f"{address}/api/v1/user"] if accepted else [])
    assert bool(ctx.provider.resolved_for) == accepted


@pytest.mark.parametrize(
    "entry, says, accepted",
    [
        (
            CONFIGURED,
            f"{CONFIGURED} (forgejo.base_url)",
            [{"host": "git.example.com", "scheme": "https", "key": "forgejo.base_url"}],
        ),
        (UNREADABLE, "the value of forgejo.base_url cannot be read", []),
    ],
    ids=["names the scheme", "unreadable value"],
)
def test_doctor_reports_the_configured_git_host(entry, says, accepted, ctx):
    ctx.configure(forgejo={"base_url": entry})

    result = check_git_host_destination(config_root=ctx.cfg, env={})

    assert says in result.summary
    assert result.resolved["accepted"] == accepted
    said = f"{result.summary} {result.resolved}"
    assert not [part for part in UNREADABLE_PARTS if part in said]


@pytest.mark.parametrize(
    "address",
    [None, f"http://{H}%23.other.test", f"https://{H}%3F.other.test", "http://api.github.com"],
    ids=["another host", "not a plain host", "not a plain host, https", "GitHub over http"],
)
def test_the_shared_sender_refuses_a_caller_that_skipped_the_rule(address, ctx, server):
    ctx.configure(forgejo={"base_url": H})
    sent = []

    def opener(req, timeout=15):
        sent.append(req.full_url)
        return json_resp(200, {})

    with pytest.raises(git_host_api.GitHostApiError) as refused:
        git_host_api.request(
            address or ctx.url, "GET", "/api/v1/user", "dummy-token", opener=opener
        )

    assert refused.value.code == git_host_api.EXIT_HOST_DENIED
    assert sent == [] and server.seen == []


@pytest.mark.parametrize(
    "scheme, flags, code, header, mints",
    [
        ("https", [], 0, "token dummy-token", 1),
        ("http", [], git_host_api.EXIT_HOST_DENIED, None, 0),
        ("http", ["--anonymous-fallback"], 0, None, 0),
    ],
    ids=["https", "http", "http, read without a credential"],
)
def test_a_github_call_needs_https_and_no_git_host_in_the_config(
    scheme, flags, code, header, mints, ctx, capsys
):
    (ctx.cfg / "config.yaml").unlink()
    sent = []

    def opener(req, timeout=15):
        sent.append((req.full_url, req.get_header("Authorization")))
        return json_resp(200, {"login": "someone"})

    url = f"{scheme}://api.github.com/user"
    result = git_host_api.main(
        ["--caller", "builder", *flags, "GET", url],
        token_provider=ctx.provider,
        opener=opener,
    )

    captured = capsys.readouterr()
    assert result == code
    assert sent == ([(url, header)] if code == 0 else [])
    assert len(ctx.provider.resolved_for) == mints
    assert ("use https" in captured.err) == (scheme == "http")
    if code == 0:
        assert json.loads(captured.out) == {"login": "someone"}


# --- post reads policy through the host API ----------------------------------


def test_post_takes_no_repo_path(ctx, monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError(f"no process may be started: {args!r}")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)

    code = review_cli.main(
        [
            "post", "--caller", "reviewer", "--repo", "o/r", "--pr", "42",
            "--repo-path", str(ctx.root),
        ],
        token_provider=ctx.provider,
        identity_provider=identity_provider("reviewer"),
        config_root=ctx.cfg,
    )

    assert code == review_cli.EXIT_USAGE
    assert "policy is read through the host API" in capsys.readouterr().err
    assert ctx.provider.resolved_for == []


_DISPOSITION = """\
dispositions:
  - path: "a.py"
    rule_id: R1
    kind: false_positive
    rationale: "checked by hand"
    by: a-maintainer
    at: 2026-09-01
"""


@pytest.mark.parametrize("platform", ["github", "forgejo"])
def test_post_reads_the_base_revision_through_the_host_api(platform, ctx, capsys):
    files = {PROFILE_PATH: "class: internal\n", DISPOSITIONS_PATH: _DISPOSITION}
    repo = make_repo(ctx.root)
    base = commit_files(repo, files)
    host = ReviewHost(platform, diff=make_diff({"a.py": 4}), base_sha=base, base_files=files)
    ctx.configure(forgejo={"base_url": FORGEJO_BASE_URL})
    backend = (
        GithubAcquireBackend("dummy-token", opener=host.opener)
        if platform == "github"
        else ForgejoAcquireBackend(
            "dummy-token", git_host_base=FORGEJO_BASE_URL, opener=host.opener
        )
    )
    remote, local = HostPolicyReader(backend, owner="o", repo="r"), GitPolicyReader(repo)
    assert sorted(remote.list_paths(base)) == sorted(local.list_paths(base))
    for name in files:
        assert remote.read_text(base, name) == local.read_text(base, name)

    findings = ctx.root / "findings.json"
    findings.write_text(
        json.dumps(
            [{"file": "a.py", "line": 1, "rule_id": "R1", "message": "m", "facts": facts()}]
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    code = review_cli.main(
        [
            "post", "--caller", "reviewer", "--repo", "some-owner/some-repo",
            *host.platform_args(), "--head-sha", host.head_sha, "--findings", str(findings),
        ],
        token_provider=ctx.provider,
        opener=host.opener,
        identity_provider=identity_provider("reviewer"),
        config_root=ctx.cfg,
    )

    captured = capsys.readouterr()
    assert code == 0, captured.err
    posted = json.loads(captured.out.strip().splitlines()[-1])
    # The disposition at the base revision is what makes this finding advisory.
    assert posted["verdict_outcome"] == "CLEAN"
    assert posted["blocking_count"] == 0
    assert any(f"/git/trees/{base}" in url for _, url in host.requests)
