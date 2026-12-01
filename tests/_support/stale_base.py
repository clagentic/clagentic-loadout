"""A checkout whose local base branch is behind its remote-tracking ref, and a
`loadout-push --update-pr` run over it, for the push report tests.

The branch is rebased onto the remote-tracking ref, so against that ref it adds
nothing the reports name; against the stale local base it appears to carry the
upstream commits too."""

from __future__ import annotations

import json
from pathlib import Path

from tests._gate_repo import git
from tests._support.push_verb import RecordingTokenProvider, json_resp, run_main
from tests.test_spec_removals import commit_changes


def make_local_base_stale(
    repo: Path, base_files: dict[str, str | None], upstream_change: dict[str, str | None]
) -> None:
    """Commit *base_files* on the local `main`, then land *upstream_change* only
    on `origin/main` and rebase the checked-out branch onto it. Local `main`
    stays at the base commit."""
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    git(repo, "checkout", "-q", "main")
    commit_changes(repo, base_files)
    git(repo, "checkout", "-q", "-b", "upstream-work")
    upstream_head = commit_changes(repo, upstream_change)
    git(repo, "update-ref", "refs/remotes/origin/main", upstream_head)
    git(repo, "checkout", "-q", branch)
    git(repo, "rebase", "-q", "upstream-work")
    git(repo, "branch", "-q", "-D", "upstream-work")


def drop_remote_tracking_base(repo: Path) -> None:
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")


def _opener(req, timeout=15):
    if req.get_method() == "POST" and req.full_url.endswith("/pulls"):
        return json_resp(201, {"number": 42})
    if req.get_method() == "GET":
        return json_resp(200, {"body": "existing body"})
    return json_resp(200, {})


def run_create(repo: Path, monkeypatch, capsys, extra_args: list[str] = ()) -> str:
    """Run the normal create path over *repo* through the verb and return its stderr."""
    code = run_main(
        [
            "--repo-path", str(repo), "--platform", "forgejo", "--title", "feat: t",
            "--body-stdin", *extra_args,
        ],
        token_provider=RecordingTokenProvider(), opener=_opener,
        stdin_text=json.dumps({"body": "new body"}), monkeypatch=monkeypatch,
    )
    assert code == 0
    return capsys.readouterr().err


def run_update_pr(repo: Path, monkeypatch, capsys, extra_args: list[str] = ()) -> str:
    """Run `--update-pr` over *repo* through the verb and return its stderr."""
    code = run_main(
        [
            "--repo-path", str(repo), "--platform", "forgejo",
            "--update-pr", "--pr", "42", "--body-stdin", "--replace-body", *extra_args,
        ],
        token_provider=RecordingTokenProvider(), opener=_opener,
        stdin_text=json.dumps({"body": "new body"}), monkeypatch=monkeypatch,
    )
    assert code == 0
    return capsys.readouterr().err
