"""``clagentic-loadout workflow-dispatch``: no real network and no real credential."""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest
import yaml

from clagentic_loadout import cli
from clagentic_loadout.provisioning.roles import DEFAULT_ROLE_VERBS, KNOWN_VERBS
from clagentic_loadout.transport.attestation import Identity
from clagentic_loadout.transport.credential_provider import CredentialProviderError
from clagentic_loadout.workflow import exits, verb

_ORIGIN = "https://github.com/some-owner/some-repo.git"
_LIST = "workflow_dispatch:\n  - {workflow: build.yml, refs: [main]}\n"
_TOKEN = "tok-synthetic"
_SECRET = "input-value-zzz"
_URL = "https://github.com/some-owner/some-repo/actions/runs/7"


class _Tokens:
    def __init__(self, fail: bool = False) -> None:
        self.calls, self.fail = [], fail

    def resolve_token(self, role: str, repo: str | None = None) -> str:
        self.calls.append((role, repo))
        if self.fail:
            raise CredentialProviderError("helper said something")
        return _TOKEN


class _Answer(io.BytesIO):
    def __init__(self, status: int, body: object) -> None:
        super().__init__(b"" if body is None else json.dumps(body).encode())
        self.status, self.headers = status, {"Content-Type": "application/json"}


class _Host:
    def __init__(self, status: int = 204, body: object = None) -> None:
        self.status, self.body, self.requests = status, body, []

    def __call__(self, request, timeout=30):
        self.requests.append((request.get_method(), request.full_url, json.loads(request.data)))
        if not self.status:
            raise urllib.error.URLError("unreachable-detail")
        if self.status >= 400:
            raise urllib.error.HTTPError(
                request.full_url, self.status, "", {}, _Answer(self.status, self.body)
            )
        return _Answer(self.status, self.body)


def _checkout(path: Path, origin: str | None = _ORIGIN, config: str | None = _LIST) -> Path:
    path.mkdir(exist_ok=True)
    if origin is not None:
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    if config is not None:
        (path / ".clagentic" / "loadout").mkdir(parents=True)
        (path / ".clagentic" / "loadout" / "config.yaml").write_text(config, encoding="utf-8")
    return path


def _call(path: Path, *extra: str, host, tokens, workflow="build.yml", ref="main", actor="role-a"):
    return verb.main(
        ["--caller", "role-a", "--workflow", workflow, "--ref", ref, "--repo-path", str(path), *extra],
        token_provider=tokens,
        opener=host,
        identity_provider=lambda: Identity(actor, "configured"),
    )


def _tracking_github_remote(tree: Path) -> None:
    for args in (
        ("remote", "add", "hub", _ORIGIN),
        ("config", "branch.main.remote", "hub"),
        ("symbolic-ref", "HEAD", "refs/heads/main"),
    ):
        subprocess.run(["git", "-C", str(tree), *args], check=True)


_NOT_ENABLED = (exits.EXIT_NOT_ENABLED, "not enabled", "config.yaml", "'workflow_dispatch'")
_ELSEWHERE = "https://git.example.com/some-owner/some-repo.git"

#: id -> (checkout keywords, call keywords, exit code, words in the message)
_REFUSALS = {
    "no-config": ({"config": None}, {}, *_NOT_ENABLED),
    "no-key": ({"config": "roles: {}\n"}, {}, *_NOT_ENABLED),
    "empty-list": ({"config": "workflow_dispatch: []\n"}, {}, *_NOT_ENABLED),
    "other-workflow": ({}, {"workflow": "deploy.yml"}, exits.EXIT_NOT_LISTED, "does not list"),
    "other-ref": ({}, {"ref": "main2"}, exits.EXIT_NOT_LISTED, "does not list"),
    "not-a-list": ({"config": "workflow_dispatch: build.yml\n"}, {}, exits.EXIT_ALLOWLIST_INVALID,
                   "must be a list"),
    "bad-entry": ({"config": "workflow_dispatch: [{workflow: build.yml}]\n"}, {},
                  exits.EXIT_ALLOWLIST_INVALID, "workflow_dispatch[0]"),
    "bad-yaml": ({"config": "a: [b\n"}, {}, exits.EXIT_ALLOWLIST_INVALID, "as YAML"),
    "other-host": ({"origin": _ELSEWHERE}, {}, exits.EXIT_ORIGIN_REFUSED, "git.example.com"),
    "userinfo": ({"origin": "https://github.com@other.example/o/r"}, {},
                 exits.EXIT_ORIGIN_REFUSED, "other.example"),
    "suffix": ({"origin": "https://github.com.example/o/r"}, {}, exits.EXIT_ORIGIN_REFUSED,
               "github.com.example"),
    "prefix": ({"origin": "git@notgithub.com:o/r"}, {}, exits.EXIT_ORIGIN_REFUSED, "notgithub.com"),
    "no-git-tree": ({"origin": None}, {}, exits.EXIT_ORIGIN_REFUSED, "origin remote"),
    "other-identity": ({}, {"actor": "role-b"}, exits.EXIT_CALLER_INVOKER_MISMATCH, "attested"),
    "workflow-path": ({}, {"workflow": "../build.yml"}, exits.EXIT_USAGE, "file name"),
}


@pytest.mark.parametrize("case", _REFUSALS)
def test_refused_before_any_credential_or_request(case, tmp_path, capsys):
    checkout, call, code, *words = _REFUSALS[case]
    host, tokens = _Host(), _Tokens()
    assert _call(_checkout(tmp_path / "tree", **checkout), host=host, tokens=tokens, **call) == code
    err = capsys.readouterr().err
    assert all(word in err for word in words), err
    assert (host.requests, tokens.calls) == ([], [])


@pytest.mark.parametrize("case", ["no-origin", "list-above-the-checkout", "tracked-remote"])
def test_only_origin_and_the_checkouts_own_list_count(case, tmp_path):
    tree = _checkout(tmp_path / "tree", None, None)
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    code = exits.EXIT_ORIGIN_REFUSED
    if case != "no-origin":
        origin = _ORIGIN if case == "list-above-the-checkout" else _ELSEWHERE
        subprocess.run(["git", "-C", str(tree), "remote", "add", "origin", origin], check=True)
    if case == "list-above-the-checkout":
        _checkout(tmp_path, None, _LIST)
        code = exits.EXIT_NOT_ENABLED
    if case == "tracked-remote":
        _tracking_github_remote(tree)
    host, tokens = _Host(), _Tokens()
    assert _call(tree, host=host, tokens=tokens) == code
    assert (host.requests, tokens.calls) == ([], [])


#: id -> (status, answer body, exit code, run id or words of the message)
_ANSWERS = {
    "run-named": (200, {"workflow_run_id": 7, "html_url": _URL}, exits.EXIT_OK, 7),
    "no-content": (204, None, exits.EXIT_OK, None),
    "no-url": (200, {"workflow_run_id": 7}, exits.EXIT_OK, None),
    "id-not-int": (200, {"workflow_run_id": "7", "html_url": _URL}, exits.EXIT_OK, None),
    "401": (401, {"message": f"Bad credentials {_TOKEN}"}, exits.EXIT_HOST_ERROR, "Bad credentials"),
    "403": (403, {"message": "Resource not accessible"}, exits.EXIT_FORBIDDEN, "actions: write"),
    "404": (404, {"message": "Not Found"}, exits.EXIT_HOST_ERROR, "Not Found"),
    "422": (422, {"message": f"Unexpected value '{_SECRET}'"}, exits.EXIT_HOST_ERROR, "Unexpected"),
    "422-at-the-cut": (422, {"message": "x" * 490 + _SECRET}, exits.EXIT_HOST_ERROR, "422"),
    "500": (500, {"message": "Server Error"}, exits.EXIT_HOST_ERROR, "Server Error"),
    "none": (0, None, exits.EXIT_HOST_ERROR, "no answer"),
}


@pytest.mark.parametrize("case", _ANSWERS)
def test_one_request_and_what_its_answer_says(case, tmp_path, capsys):
    status, body, code, expected = _ANSWERS[case]
    host, tokens = _Host(status, body), _Tokens()
    inputs = ("--input", f"channel={_SECRET}", "--input", "level=a=b")
    assert _call(_checkout(tmp_path / "tree"), *inputs, host=host, tokens=tokens) == code
    assert tokens.calls == [("role-a", "some-owner/some-repo")]
    assert host.requests == [(
        "POST",
        "https://api.github.com/repos/some-owner/some-repo/actions/workflows/build.yml/dispatches",
        {"ref": "main", "return_run_details": True, "inputs": {"channel": _SECRET, "level": "a=b"}},
    )]
    out, err = capsys.readouterr()
    assert not any(hidden in out + err for hidden in (_TOKEN, _SECRET[:8], "unreachable-detail"))
    if code != exits.EXIT_OK:
        assert expected in err
        return
    result = json.loads(out)
    assert result["run"] == ({"id": 7, "url": _URL} if expected else None)
    assert (result["note"] is None) == bool(expected)
    assert (result["repo"], result["status"]) == ("some-owner/some-repo", status)


@pytest.mark.parametrize(
    "extra",
    [("--input", _SECRET), ("--input", "k=1", "--input", f"k={_SECRET}"), ("a=1", f"b={_SECRET}"),
     (f"--help={_SECRET}",)],
    ids=["no-equals", "repeated-key", "stray-argument", "flag-with-value"],
)
def test_usage_errors_print_no_value(extra, tmp_path, capsys):
    assert _call(tmp_path, *extra, host=_Host(), tokens=_Tokens()) == exits.EXIT_USAGE
    assert _SECRET not in "".join(capsys.readouterr())


def test_a_failed_credential_makes_no_request(tmp_path, capsys):
    host = _Host()
    code = _call(_checkout(tmp_path / "tree"), host=host, tokens=_Tokens(fail=True))
    assert (code, host.requests) == (exits.EXIT_TOKEN_FETCH_FAILED, [])
    assert "helper said something" not in capsys.readouterr().err


def test_no_role_is_given_the_command_and_nothing_lists_a_workflow():
    label = "workflow-dispatch"
    assert label in cli._SIMPLE_VERBS
    assert label not in KNOWN_VERBS
    assert not any(label in verbs for verbs in DEFAULT_ROLE_VERBS.values())
    root = Path(__file__).resolve().parent.parent
    tracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "*config.yaml*", "*gate.yaml"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    assert tracked
    for name in tracked:
        document = yaml.safe_load((root / name).read_text(encoding="utf-8")) or {}
        assert "workflow_dispatch" not in document, name
