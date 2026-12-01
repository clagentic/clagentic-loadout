"""Every push path hands the reports the same base refs: the remote-tracking ref of
the base first, the bare base second. Driven through the verb, recording what the
verification step is given."""

from __future__ import annotations

import json

import pytest

from clagentic_loadout.push import verb as push_verb
from tests._gate_repo import git
from tests._support.push_verb import (
    RecordingTokenProvider,
    repo_with_remote,  # noqa: F401  (fixture reused)
    run_main,
)
from tests._support.stale_base import (
    _opener,
    drop_remote_tracking_base,
    make_local_base_stale,
    run_create,
    run_update_pr,
)

REMOTE_FIRST = ("refs/remotes/origin/main", "main")
FRESH_SYMBOL = {"lib/c.py": "def fresh():\n    pass\n"}


@pytest.fixture
def recorded_base_refs(monkeypatch):
    seen: list[tuple[str, ...]] = []
    real = push_verb._run_verification_outcome

    def record(*args, **kwargs):
        seen.append(tuple(kwargs["base_refs"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(push_verb, "_run_verification_outcome", record)
    return seen


@pytest.mark.parametrize("tracking", [True, False], ids=["remote-tracking-ref", "no-remote-tracking-ref"])
def test_the_update_and_create_paths_pass_the_same_base_refs(
    repo_with_remote, monkeypatch, capsys, recorded_base_refs, tracking
):
    repo, _remote = repo_with_remote
    make_local_base_stale(repo, {"lib/a.py": "def keep():\n    pass\n"}, FRESH_SYMBOL)
    if not tracking:
        drop_remote_tracking_base(repo)

    update_err = run_update_pr(repo, monkeypatch, capsys)
    create_err = run_create(repo, monkeypatch, capsys)

    # The remote-tracking ref is listed first even when it does not exist, so the
    # reports fall back to the bare base exactly as the create path does.
    assert recorded_base_refs == [REMOTE_FIRST, REMOTE_FIRST]
    fallback_line = "new public symbol with no caller and no test"
    assert (fallback_line in update_err) is (fallback_line in create_err) is (not tracking)


TARGET = "some-owner/some-repo"
FORK_URL = "http://git-host.example.com/fork-owner/some-repo.git"
TARGET_URL = "http://git-host.example.com/some-owner/some-repo.git"
UPSTREAM_FIRST = ("refs/remotes/upstream/main", "main")


@pytest.mark.parametrize(
    "target_remote, expected",
    [(True, UPSTREAM_FIRST), (False, REMOTE_FIRST)],
    ids=["target-remote-named-by-url", "no-remote-names-the-target"],
)
@pytest.mark.parametrize("path", ["create", "update"])
def test_report_base_refs_follow_the_remote_naming_the_pr_target(
    repo_with_remote, monkeypatch, capsys, recorded_base_refs, path, target_remote, expected
):
    repo, _remote = repo_with_remote
    make_local_base_stale(repo, {"lib/a.py": "def keep():\n    pass\n"}, FRESH_SYMBOL)
    # The branch tracks a fork (origin); the target's base lives on `upstream`.
    git(repo, "remote", "set-url", "origin", FORK_URL)
    git(repo, "config", "branch.feature.remote", "origin")
    if target_remote:
        git(repo, "remote", "add", "upstream", TARGET_URL)
        git(repo, "update-ref", "refs/remotes/upstream/main", "refs/remotes/origin/main")
        git(repo, "update-ref", "refs/remotes/origin/main", "main")

    common = ["--repo-path", str(repo), "--platform", "forgejo", "--repo", TARGET, "--body-stdin"]
    extra = (
        ["--title", "feat: t"]
        if path == "create"
        else ["--update-pr", "--pr", "42", "--replace-body"]
    )
    code = run_main(
        [*common, *extra], token_provider=RecordingTokenProvider(), opener=_opener,
        stdin_text=json.dumps({"body": "new body"}), monkeypatch=monkeypatch,
    )
    assert code == 0
    assert recorded_base_refs == [expected]
