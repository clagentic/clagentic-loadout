"""test_merge_post_merge_verb.py — CLI-level coverage for
clagentic_loadout.merge.post_merge_verb (loadout-post-merge, lr-dd99e7).

Mirrors test_merge_verb_post_merge.py's / test_merge_close_verb.py's own
discipline (NO real network call; a REAL local git repo for the tree-sync
path exactly like test_merge_verb_post_merge.py's _init_repo_with_origin;
everything else driven through an injected opener + injected token/authority
providers):

  - --help / --version exit EXIT_OK without needing any other argument.
  - --platform, --repo, --pr, --repo-path are all mandatory (argparse
    enforces it) -- --repo-path has NO --no-post-merge-tree/--skip-post-merge
    escape hatch on this verb, unlike loadout-merge's own optional flag.
  - Namespace guard runs BEFORE any credential mint or authority check.
  - Merge-authority check runs BEFORE any credential mint.
  - The platform guard fires BEFORE any credential mint, for BOTH
    wrong-platform directions.
  - THE CORE REGRESSION (acceptance criterion): re-running against an
    ALREADY-MERGED PR advances --repo-path to the merged SHA and actually
    executes post_merge_steps -- without ever calling a merge endpoint.
  - A PR that is NOT merged (open, or closed-without-merging) is refused
    (EXIT_PR_NOT_MERGED), never silently treated as a no-op success.
  - A configured on_failure:"fail" step surfaces EXIT_POST_MERGE_FAILED.
  - No configured steps is a clean no-op (EXIT_OK, steps_run=0).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.merge import post_merge_verb
from clagentic_loadout.transport import provider_config
from clagentic_loadout.transport.credential_provider import CredentialProviderError
from tests._gate_repo import CONFIRMABLE_GITHUB_ORIGIN, make_origin_confirmable
from tests._support.served_remote import TRACKING_REMOTES, tracking_remote
from tests._merge_support import (
    INSTALL_CHANNEL_ROWS,
    make_post_merge_github_opener as _make_github_opener,
    make_post_merge_opener as _make_opener,
    post_merge_base_args as _base_args,
)

_PY = sys.executable
_OWNER = "some-owner"
_REPO = "some-repo"
_MERGED_SHA = "b" * 40
_BASE_BRANCH = "main"


def _run_git(args: list[str], *, cwd) -> None:
    result = subprocess.run(["git", *args], capture_output=True, text=True, cwd=str(cwd))
    assert result.returncode == 0, f"git {args!r} failed: {result.stderr}"


def _init_repo_with_origin(tmp_path):
    """Build a REAL local git repo at *tmp_path* with a bare 'origin' remote
    sharing the same base-branch content -- mirrors
    test_merge_verb_post_merge.py's own fixture of the same name exactly,
    since this verb's tree-sync call is the SAME advance_repo_to_merged_sha
    function merge.verb's own step 10 uses. Returns the resulting merged
    commit SHA."""
    remote_dir = tmp_path.parent / f"{tmp_path.name}-origin.git"
    _run_git(["init", "--bare", "-b", _BASE_BRANCH, str(remote_dir)], cwd=tmp_path.parent)

    _run_git(["init", "-b", _BASE_BRANCH, str(tmp_path)], cwd=tmp_path.parent)
    _run_git(["config", "user.email", "test@example.com"], cwd=tmp_path)
    _run_git(["config", "user.name", "test"], cwd=tmp_path)
    (tmp_path / "README.md").write_text("seed\n", encoding="utf-8")
    _run_git(["add", "README.md"], cwd=tmp_path)
    _run_git(["commit", "-m", "seed"], cwd=tmp_path)
    _run_git(["remote", "add", "origin", str(remote_dir)], cwd=tmp_path)
    _run_git(["push", "origin", f"{_BASE_BRANCH}:{_BASE_BRANCH}"], cwd=tmp_path)
    make_origin_confirmable(tmp_path)

    rev_parse = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=str(tmp_path)
    )
    return rev_parse.stdout.strip()


@pytest.fixture(autouse=True)
def _isolate_user_config_root(tmp_path, monkeypatch):
    """Same isolation precedent test_merge_verb_post_merge.py's own fixture
    uses -- post_merge_config.resolve_env_overrides falls through to
    DEFAULT_USER_CONFIG_ROOT (the REAL ~/.config/clagentic/loadout/
    directory) when nothing pins it; point that default at an empty
    per-test directory."""
    isolated_root = tmp_path / "isolated-user-config-root"
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", isolated_root)


class _RecordingTokenProvider:
    def __init__(self, token: str = "tok-123"):
        self.resolved_for: list[str] = []
        self._token = token

    def resolve_token(self, role: str) -> str:
        self.resolved_for.append(role)
        return self._token


class _RefusingTokenProvider:
    def resolve_token(self, role: str) -> str:
        raise AssertionError(
            f"token provider must not be called before the namespace/"
            f"authority/platform guards refuse (role={role!r})"
        )


class _MissingCredsTokenProvider:
    def resolve_token(self, role: str) -> str:
        raise CredentialProviderError("no credentials configured for this role")


class _AllowingAuthorityProvider:
    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        return True


class _DenyingAuthorityProvider:
    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        return False


class _RefusingAuthorityProvider:
    def authority_allows(self, role, owner, repo, pr_number) -> bool:
        raise AssertionError("authority provider must not be called")


class _FakeResponse:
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


def _bare_git_tree(path) -> None:
    """Make *path* an empty git tree: --repo-path must be inside one before the
    guards under test run."""
    _run_git(["init", "-b", _BASE_BRANCH, str(path)], cwd=path.parent)


def _write_merge_config(repo_root, steps: list[dict]) -> None:
    config_dir = repo_root / ".clagentic" / "loadout"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump({"merge": {"post_merge_steps": steps}}), encoding="utf-8"
    )


class TestHelpAndVersion:
    def test_help_exits_ok_with_no_other_args(self):
        assert post_merge_verb.main(["--help"]) == post_merge_verb.EXIT_OK

    def test_version_exits_ok(self):
        assert post_merge_verb.main(["--version"]) == post_merge_verb.EXIT_OK


class TestMandatoryFlags:
    def test_missing_repo_path_is_argparse_usage_error(self):
        # argparse itself raises SystemExit(2) for a missing required
        # argument (its own convention, distinct from this verb's own
        # EXIT_USAGE=1 for a caller-input-shape error caught downstream of
        # argparse) -- main() propagates that code verbatim, matching
        # merge.verb's/merge.close_verb's own --platform-missing behavior.
        argv = [
            "--platform", "forgejo",
            "--repo", f"{_OWNER}/{_REPO}",
            "--pr", "1",
            "--authorized-role", "merger",
        ]
        code = post_merge_verb.main(
            argv,
            token_provider=_RefusingTokenProvider(),
            authority_provider=_RefusingAuthorityProvider(),
        )
        assert code == 2

    def test_malformed_repo_is_usage_error(self, tmp_path):
        argv = _base_args(str(tmp_path), **{"--repo": "not-owner-slash-repo"})
        code = post_merge_verb.main(
            argv,
            token_provider=_RefusingTokenProvider(),
            authority_provider=_RefusingAuthorityProvider(),
        )
        assert code == post_merge_verb.EXIT_USAGE


class TestGateOrdering:
    def test_namespace_guard_runs_before_any_credential_or_authority_check(self, tmp_path):
        _bare_git_tree(tmp_path)
        argv = _base_args(str(tmp_path), **{"--allowed-namespace": "different-owner"})
        code = post_merge_verb.main(
            argv,
            token_provider=_RefusingTokenProvider(),
            authority_provider=_RefusingAuthorityProvider(),
        )
        assert code == post_merge_verb.EXIT_NAMESPACE_DENIED

    def test_authority_denied_runs_before_any_credential_mint(self, tmp_path):
        _bare_git_tree(tmp_path)
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RefusingTokenProvider(),
            authority_provider=_DenyingAuthorityProvider(),
        )
        assert code == post_merge_verb.EXIT_AUTHORITY_DENIED

    def test_token_fetch_failure_surfaces_exit_token_fetch_failed(self, tmp_path):
        _bare_git_tree(tmp_path)
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_MissingCredsTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
        )
        assert code == post_merge_verb.EXIT_TOKEN_FETCH_FAILED


class TestPrNotMergedRefusal:
    def test_open_pr_is_refused_never_treated_as_a_noop_success(self, tmp_path):
        marker = tmp_path / "should-not-run.txt"
        _bare_git_tree(tmp_path)
        _write_merge_config(
            tmp_path, [{"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ran')"]}]
        )
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merged=False),
        )
        assert code == post_merge_verb.EXIT_PR_NOT_MERGED
        assert not marker.exists()


class TestPostMergeRerunAgainstAlreadyMergedPr:
    """THE CORE ACCEPTANCE CRITERION (lr-dd99e7): NAOMI can re-run
    post_merge_steps for a specified already-merged PR without re-merging."""

    @pytest.mark.parametrize("remote", TRACKING_REMOTES)
    def test_step_runs_against_the_merged_sha_without_any_merge_call(
        self, tmp_path, monkeypatch, capsys, remote
    ):
        merged_sha = _init_repo_with_origin(tmp_path)
        marker = tmp_path / "redeployed.txt"
        _write_merge_config(
            tmp_path,
            [{"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ok')"]}],
        )
        with tracking_remote(tmp_path, remote, "tok-123", monkeypatch) as (extra, later):
            argv = _base_args(str(tmp_path), **extra)
            code = post_merge_verb.main(
                argv,
                token_provider=_RecordingTokenProvider(),
                authority_provider=_AllowingAuthorityProvider(),
                # merge_commit_sha intentionally omitted (None) so tree_sync
                # takes the base-branch-fallback path -- proves the SAME
                # advance_repo_to_merged_sha function this verb reuses lands on
                # the real merged tip fetched from origin, exactly like
                # merge.verb's own step 10 does for the Forgejo backend (which
                # has no merged-SHA response field either).
                opener=_make_opener(merge_commit_sha=None),
            )
        assert code == post_merge_verb.EXIT_OK
        assert marker.read_text() == "ok"

        rev_parse = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=str(tmp_path)
        )
        assert rev_parse.stdout.strip() == (later or merged_sha)
        err = capsys.readouterr().err
        assert ("from a private repository" in err) is remote.endswith("-on")

    def test_github_platform_dispatches_to_github_backend(self, tmp_path):
        merged_sha = _init_repo_with_origin(tmp_path)
        make_origin_confirmable(tmp_path, url=CONFIRMABLE_GITHUB_ORIGIN)
        marker = tmp_path / "redeployed.txt"
        _write_merge_config(
            tmp_path,
            [{"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ok')"]}],
        )
        argv = _base_args(str(tmp_path), **{"--platform": "github"})
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_github_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_OK
        assert marker.read_text() == "ok"
        rev_parse = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=str(tmp_path)
        )
        assert rev_parse.stdout.strip() == merged_sha

    def test_no_configured_steps_is_a_clean_noop(self, tmp_path):
        _init_repo_with_origin(tmp_path)
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_OK

    def test_fail_step_surfaces_exit_post_merge_failed(self, tmp_path):
        _init_repo_with_origin(tmp_path)
        _write_merge_config(
            tmp_path,
            [{"cmd": [_PY, "-c", "import sys; sys.exit(1)"], "on_failure": "fail"}],
        )
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_POST_MERGE_FAILED

    def test_warn_step_failure_still_returns_ok_and_runs_later_steps(self, tmp_path):
        _init_repo_with_origin(tmp_path)
        marker = tmp_path / "after.txt"
        _write_merge_config(
            tmp_path,
            [
                {"cmd": [_PY, "-c", "import sys; sys.exit(1)"], "on_failure": "warn"},
                {"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ok')"]},
            ],
        )
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_OK
        assert marker.read_text() == "ok"


class TestLandsOnBaseBranchAfterRerun:
    """lr-cd3644: before this fix, this verb's step 5
    (advance_repo_to_merged_sha) ALWAYS performed a real, detached checkout,
    but nothing ever moved --repo-path off that detached HEAD afterward --
    every standalone `loadout-post-merge` invocation left the tree
    PERMANENTLY DETACHED, regardless of whether any post_merge_steps ran.
    This is the direct regression proof: after a successful re-run (with
    steps configured, AND with none configured), --repo-path must end up ON
    base_branch, not detached, pointed at the merged SHA."""

    def _current_branch(self, repo_dir):
        return subprocess.run(
            ["git", "symbolic-ref", "--short", "HEAD"],
            capture_output=True, text=True, cwd=str(repo_dir),
        )

    def _assert_landed(self, repo_dir, expected_sha: str) -> None:
        """lr-cd3644 fold-in #4 (PEACHES finding on PR #30's re-review,
        comment 5875590535): a landing assertion that only checks
        `git symbolic-ref --short HEAD` proves the tree is ON a branch, but
        NOT that the branch actually points at the merged commit -- a stale
        or wrongly-resolved `land_on_base_branch` call could repoint
        base_branch at the WRONG sha and this style of assertion would never
        catch it. Every landing test in this class now asserts THREE
        independent facts: (1) the tree is on base_branch, not detached;
        (2) the working HEAD (`git rev-parse HEAD`) resolves to the exact
        merged sha; (3) the branch REF ITSELF (`git rev-parse
        refs/heads/<base>`), not merely the symbolic HEAD pointer, also
        resolves to that same sha -- `git checkout -B` moves both HEAD and
        the ref together, but asserting the ref directly is what actually
        proves `refs/heads/<base>` -- not merely a detached-but-crossed-
        checkout with a matching HEAD -- is what got repointed.
        """
        branch = self._current_branch(repo_dir)
        assert branch.returncode == 0
        assert branch.stdout.strip() == _BASE_BRANCH
        rev_parse_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=str(repo_dir)
        )
        assert rev_parse_head.stdout.strip() == expected_sha
        rev_parse_ref = subprocess.run(
            ["git", "rev-parse", f"refs/heads/{_BASE_BRANCH}"],
            capture_output=True, text=True, cwd=str(repo_dir),
        )
        assert rev_parse_ref.returncode == 0
        assert rev_parse_ref.stdout.strip() == expected_sha

    def test_lands_on_base_branch_when_steps_ran(self, tmp_path):
        merged_sha = _init_repo_with_origin(tmp_path)
        marker = tmp_path / "redeployed.txt"
        _write_merge_config(
            tmp_path,
            [{"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ok')"]}],
        )
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_OK
        self._assert_landed(tmp_path, merged_sha)

    def test_lands_on_base_branch_even_with_no_configured_steps(self, tmp_path):
        # No post_merge_steps configured at all -- step 5's checkout still
        # happens unconditionally on this verb (unlike merge.verb's own
        # fetch-only branch), so the land step must still run afterward.
        merged_sha = _init_repo_with_origin(tmp_path)
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_OK
        self._assert_landed(tmp_path, merged_sha)

    def test_fail_step_still_lands_tree_on_base_branch(self, tmp_path):
        """lr-cd3644 fold-in #3 (PR #30 re-review finding C): step 5's
        checkout ALWAYS happens on this verb (unlike merge.verb's own
        fetch-only branch), so a step-6 failure (on_failure: fail) must
        still return EXIT_POST_MERGE_FAILED (the ORIGINAL failure) while
        ALSO landing the already-checked-out tree on base_branch -- never
        leaving --repo-path permanently detached just because the step
        that ran against it failed."""
        merged_sha = _init_repo_with_origin(tmp_path)
        _write_merge_config(
            tmp_path,
            [{"cmd": [_PY, "-c", "import sys; sys.exit(1)"], "on_failure": "fail"}],
        )
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_POST_MERGE_FAILED
        self._assert_landed(tmp_path, merged_sha)

    def test_malformed_config_still_lands_tree_on_base_branch(self, tmp_path):
        """lr-cd3644 fold-in #4 (PEACHES finding on PR #30's re-review,
        comment 5875590535): THE PRECISE REGRESSION PROOF for the defect
        this fold-in closes. Before this fix, `load_post_merge_steps` ran in
        its OWN try/except BEFORE the try/except/else that only wrapped the
        step-RUN path -- a malformed `.clagentic/loadout/config.yaml` (a
        `PostMergeConfigError` at LOAD time, never reaching
        `run_post_merge_steps` at all) therefore raised straight through
        `_fail()` and unwound PAST the land call entirely, leaving
        --repo-path PERMANENTLY DETACHED at the merged sha even though step
        5 had already performed a real, verified checkout. This must now
        return EXIT_POST_MERGE_FAILED (the ORIGINAL config-load failure,
        unchanged) while STILL landing the tree on base_branch -- the exact
        same contract `test_fail_step_still_lands_tree_on_base_branch`
        already proves for a step-RUN failure, but for a config-LOAD
        failure specifically."""
        merged_sha = _init_repo_with_origin(tmp_path)
        # Malformed YAML -- fails at load_post_merge_steps time, never
        # reaches run_post_merge_steps.
        config_dir = tmp_path / ".clagentic" / "loadout"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.yaml").write_text("merge: [unclosed", encoding="utf-8")
        argv = _base_args(str(tmp_path))
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_POST_MERGE_FAILED
        self._assert_landed(tmp_path, merged_sha)

    def test_land_failure_surfaces_exit_post_merge_failed(self, tmp_path, monkeypatch):
        _init_repo_with_origin(tmp_path)
        argv = _base_args(str(tmp_path))

        def _boom(*a, **kw):
            from clagentic_loadout.merge.tree_sync import TreeSyncError
            raise TreeSyncError("simulated land failure")

        monkeypatch.setattr(post_merge_verb, "land_on_base_branch", _boom)
        code = post_merge_verb.main(
            argv,
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_POST_MERGE_FAILED


def _head_sha(repo_dir) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=str(repo_dir)
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _wrapper_layout(tmp_path, steps: list[dict], *, declare: bool):
    """A non-git wrapper X holding the config, and the git tree T = X/repo."""
    wrapper = tmp_path / "wrapper"
    tree = wrapper / "repo"
    tree.mkdir(parents=True)
    _init_repo_with_origin(tree)
    config_dir = wrapper / ".clagentic" / "loadout"
    config_dir.mkdir(parents=True)
    merge_section: dict = {"post_merge_steps": steps}
    if declare:
        merge_section["git_working_tree"] = "repo"
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump({"merge": merge_section}), encoding="utf-8"
    )
    return wrapper, tree


class TestWrapperRepoPathIsRefusedUpFront:
    """--repo-path must be the git tree. A non-git wrapper that only holds the
    tree is refused before any credential is minted or the tree is touched."""

    @pytest.mark.parametrize("declare", [True, False], ids=["declared", "undeclared"])
    def test_a_wrapper_is_refused_before_any_mint_or_checkout(self, tmp_path, capsys, declare):
        marker = tmp_path / "should-not-run.txt"
        wrapper, tree = _wrapper_layout(
            tmp_path, [{"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ran')"]}], declare=declare
        )
        head_before = _head_sha(tree)
        token_provider = _RecordingTokenProvider()
        code = post_merge_verb.main(
            _base_args(str(wrapper)),
            token_provider=token_provider,
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_USAGE
        assert token_provider.resolved_for == []
        assert not marker.exists()
        assert _head_sha(tree) == head_before
        err = capsys.readouterr().err
        assert "is not inside a git working tree" in err
        assert (f"pass {str(tree.resolve())!r} instead" in err) is declare

    def test_a_wrapper_with_no_config_is_refused_the_same_way(self, tmp_path):
        wrapper = tmp_path / "wrapper"
        tree = wrapper / "repo"
        tree.mkdir(parents=True)
        _init_repo_with_origin(tree)
        token_provider = _RecordingTokenProvider()
        code = post_merge_verb.main(
            _base_args(str(wrapper)),
            token_provider=token_provider,
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_USAGE
        assert token_provider.resolved_for == []

    def test_the_git_tree_is_accepted_and_runs_the_steps_from_the_declared_wrapper(self, tmp_path):
        marker = tmp_path / "ran-in-cwd.txt"
        wrapper, tree = _wrapper_layout(
            tmp_path,
            [{"cmd": [_PY, "-c", f"import os; open(r'{marker}', 'w').write(os.getcwd())"]}],
            declare=True,
        )
        code = post_merge_verb.main(
            _base_args(str(tree)),
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=None),
        )
        assert code == post_merge_verb.EXIT_OK
        assert Path(marker.read_text()).resolve() == tree.resolve()


def _push_origin_commit(tmp_path, *, branch: str) -> str:
    """Land one more commit on *branch* of the fixture's bare origin from a
    separate clone, so --repo-path itself stays behind. Returns its SHA."""
    remote_dir = tmp_path.parent / f"{tmp_path.name}-origin.git"
    pusher = tmp_path.parent / f"{tmp_path.name}-pusher-{branch}"
    _run_git(["clone", str(remote_dir), str(pusher)], cwd=tmp_path.parent)
    _run_git(["config", "user.email", "test@example.com"], cwd=pusher)
    _run_git(["config", "user.name", "test"], cwd=pusher)
    if branch != _BASE_BRANCH:
        _run_git(["checkout", "-b", branch], cwd=pusher)
    (pusher / f"{branch}.txt").write_text(f"{branch}\n", encoding="utf-8")
    _run_git(["add", f"{branch}.txt"], cwd=pusher)
    _run_git(["commit", "-m", f"commit on {branch}"], cwd=pusher)
    _run_git(["push", "origin", f"{branch}:{branch}"], cwd=pusher)
    return _head_sha(pusher)


class TestStepsRunAtBaseBranchTip:
    """The steps run at the base branch tip read at run time, never at an older
    merge SHA, and the output says which SHA they ran at and why."""

    @pytest.mark.parametrize(
        "shape, reason_fragment",
        [
            ("superseded", "is contained in the newer tip"),
            ("at_tip", None),
            ("not_contained", "is not contained in the tip"),
            ("tip_unreadable", "could not be read"),
        ],
    )
    def test_steps_sha_and_its_report(self, tmp_path, monkeypatch, capsys, shape, reason_fragment):
        import json

        from clagentic_loadout.merge import tree_sync
        from clagentic_loadout.merge.fetch_transport import MergeFetchFailedError

        merged_sha = _init_repo_with_origin(tmp_path)
        expected_steps_sha = merged_sha
        if shape == "superseded":
            expected_steps_sha = _push_origin_commit(tmp_path, branch=_BASE_BRANCH)
        elif shape == "not_contained":
            merged_sha = _push_origin_commit(tmp_path, branch="side")
            expected_steps_sha = _head_sha(tmp_path)
        elif shape == "tip_unreadable":
            real_fetch = tree_sync.fetch_from_tracking_remote

            def _tip_fetch_fails(git_tree, base_branch, target, fetch_auth):
                if target == base_branch:
                    raise MergeFetchFailedError("git fetch exited 128")
                return real_fetch(git_tree, base_branch, target, fetch_auth)

            monkeypatch.setattr(tree_sync, "fetch_from_tracking_remote", _tip_fetch_fails)

        marker = tmp_path / "steps-ran-at.txt"
        _write_merge_config(
            tmp_path,
            [{"cmd": [
                _PY, "-c",
                "import subprocess; "
                f"open(r'{marker}', 'w').write(subprocess.check_output("
                "['git', 'rev-parse', 'HEAD'], text=True).strip())",
            ]}],
        )
        code = post_merge_verb.main(
            _base_args(str(tmp_path)),
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=merged_sha),
        )
        captured = capsys.readouterr()
        assert code == post_merge_verb.EXIT_OK
        assert marker.read_text() == expected_steps_sha

        result = json.loads(captured.out.strip().splitlines()[-1])
        assert result["merged_sha"] == merged_sha
        assert result["steps_sha"] == expected_steps_sha
        if reason_fragment is None:
            assert "steps_sha_reason" not in result
            assert "newer tip" not in captured.err
        else:
            assert reason_fragment in result["steps_sha_reason"]
            assert f"post-merge: {result['steps_sha_reason']}" in captured.err
            assert merged_sha in captured.err
            assert expected_steps_sha in captured.err
        if shape in ("superseded", "not_contained"):
            landed = subprocess.run(
                ["git", "rev-parse", f"refs/heads/{_BASE_BRANCH}"],
                capture_output=True, text=True, cwd=str(tmp_path),
            )
            assert landed.stdout.strip() == expected_steps_sha

    def test_steps_come_from_the_steps_sha_when_the_checkout_is_left_untouched(self, tmp_path):
        # --repo-path is on another branch, so it is never moved and its own
        # config file still declares a step. The tip no longer declares it: the
        # steps are read at the SHA they run at, so the step must not run.
        merged_sha = _init_repo_with_origin(tmp_path)
        marker = tmp_path / "removed-at-tip.txt"
        _write_merge_config(
            tmp_path, [{"cmd": [_PY, "-c", f"open(r'{marker}', 'w').write('ran')"]}]
        )
        _run_git(["checkout", "-b", "feature"], cwd=tmp_path)
        remote_dir = tmp_path.parent / f"{tmp_path.name}-origin.git"
        pusher = tmp_path.parent / f"{tmp_path.name}-config-pusher"
        _run_git(["clone", str(remote_dir), str(pusher)], cwd=tmp_path.parent)
        _run_git(["config", "user.email", "test@example.com"], cwd=pusher)
        _run_git(["config", "user.name", "test"], cwd=pusher)
        _write_merge_config(pusher, [])
        _run_git(["add", "-f", ".clagentic/loadout/config.yaml"], cwd=pusher)
        _run_git(["commit", "-m", "declare no steps"], cwd=pusher)
        _run_git(["push", "origin", f"{_BASE_BRANCH}:{_BASE_BRANCH}"], cwd=pusher)

        code = post_merge_verb.main(
            _base_args(str(tmp_path)),
            token_provider=_RecordingTokenProvider(),
            authority_provider=_AllowingAuthorityProvider(),
            opener=_make_opener(merge_commit_sha=merged_sha),
        )
        assert code == post_merge_verb.EXIT_OK
        assert not marker.exists()


_CHANNEL_STEP = (
    "import json, os, sys; open(sys.argv[1], 'w').write("
    "json.dumps([os.environ.get('CLAGENTIC_LOADOUT_INSTALL_CHANNEL'), sys.argv[2]]))"
)

@pytest.mark.parametrize(
    "configured, flag, channel, source, forced, code", INSTALL_CHANNEL_ROWS
)
def test_install_channel_reaches_the_step_and_the_result(
    tmp_path, monkeypatch, capsys, configured, flag, channel, source, forced, code
):
    _init_repo_with_origin(tmp_path)
    marker = tmp_path / "channel.json"
    _write_merge_config(
        tmp_path,
        [{"cmd": [_PY, "-c", _CHANNEL_STEP, str(marker), "{install_channel}"]}],
    )
    if configured is not None:
        root = provider_config.DEFAULT_USER_CONFIG_ROOT
        root.mkdir(parents=True, exist_ok=True)
        (root / "config.yaml").write_text(
            yaml.safe_dump({"update": {"channel": configured}}), encoding="utf-8"
        )
    # An ambient value is no input: the step gets the resolved channel.
    monkeypatch.setenv("CLAGENTIC_LOADOUT_INSTALL_CHANNEL", "ambient")
    extra = {} if flag is None else {"--install-channel": flag}

    rc = post_merge_verb.main(
        _base_args(str(tmp_path), **extra),
        token_provider=_RecordingTokenProvider(),
        authority_provider=_AllowingAuthorityProvider(),
        opener=_make_opener(merge_commit_sha=None),
    )

    assert rc == code
    if code != 0:
        assert not marker.exists()
        return
    assert json.loads(marker.read_text()) == [channel, channel]
    out = capsys.readouterr()
    result = json.loads(next(ln for ln in out.out.splitlines() if ln.startswith("{")))
    assert result["install_channel"] == channel
    assert result["install_channel_source"] == source
    assert result.get("install_channel_forced", False) is forced
    assert f"install channel {channel!r} (from {source})" in out.err


_WRITE_ARG = "import sys; open(sys.argv[1], 'w').write(sys.argv[2])"


def _write_both_step_lists(repo_root, post_marker, restore_marker) -> None:
    config_dir = repo_root / ".clagentic" / "loadout"
    config_dir.mkdir(parents=True, exist_ok=True)
    merge = {
        "post_merge_steps": [{"cmd": [_PY, "-c", _WRITE_ARG, str(post_marker), "ran"]}],
    }
    if restore_marker is not None:
        merge["restore_steps"] = [
            {"cmd": [_PY, "-c", _WRITE_ARG, str(restore_marker), "{merged_sha}"]}
        ]
    (config_dir / "config.yaml").write_text(yaml.safe_dump({"merge": merge}), encoding="utf-8")


def _restore(tmp_path, *, opener, authority=None) -> int:
    return post_merge_verb.main(
        [*_base_args(str(tmp_path)), "--restore"],
        token_provider=_RecordingTokenProvider(),
        authority_provider=authority or _AllowingAuthorityProvider(),
        opener=opener,
    )


def test_restore_runs_restore_steps_with_the_pr_merge_commit(tmp_path, capsys):
    merged_sha = _init_repo_with_origin(tmp_path)
    tip = _push_origin_commit(tmp_path, branch=_BASE_BRANCH)
    post, restored = tmp_path / "post.txt", tmp_path / "restored.txt"
    _write_both_step_lists(tmp_path, post, restored)

    code = _restore(tmp_path, opener=_make_opener(merge_commit_sha=merged_sha))

    out = capsys.readouterr()
    assert code == post_merge_verb.EXIT_OK, out.err
    assert restored.read_text() == merged_sha != tip
    assert not post.exists()
    assert _head_sha(tmp_path) == tip
    result = json.loads(next(ln for ln in out.out.splitlines() if ln.startswith("{")))
    assert result["restore"] is True and result["pr_merge_commit"] == merged_sha
    assert result["base_branch_holds_merged_change"] is True
    assert "still holds the merged change" in out.err


def test_restore_without_restore_steps_changes_nothing(tmp_path, capsys):
    merged_sha = _init_repo_with_origin(tmp_path)
    _push_origin_commit(tmp_path, branch=_BASE_BRANCH)
    post = tmp_path / "post.txt"
    _write_both_step_lists(tmp_path, post, None)
    head_before = _head_sha(tmp_path)

    code = _restore(tmp_path, opener=_make_opener(merge_commit_sha=merged_sha))

    assert code == post_merge_verb.EXIT_NO_RESTORE_STEPS
    assert "no merge.restore_steps declared" in capsys.readouterr().err
    assert not post.exists()
    assert _head_sha(tmp_path) == head_before


@pytest.mark.parametrize(
    "authority, merged, code",
    [
        (_DenyingAuthorityProvider, True, post_merge_verb.EXIT_AUTHORITY_DENIED),
        (_AllowingAuthorityProvider, False, post_merge_verb.EXIT_PR_NOT_MERGED),
        # A tree with no origin cannot be confirmed as a clone of --repo.
        (_AllowingAuthorityProvider, True, post_merge_verb.EXIT_USAGE),
    ],
    ids=["no-authority", "not-merged", "unconfirmed-repo-path"],
)
def test_restore_keeps_the_post_merge_refusals(tmp_path, authority, merged, code):
    _bare_git_tree(tmp_path)
    marker = tmp_path / "restored.txt"
    _write_both_step_lists(tmp_path, tmp_path / "post.txt", marker)

    got = _restore(tmp_path, opener=_make_opener(merged=merged), authority=authority())

    assert got == code
    assert not marker.exists()
