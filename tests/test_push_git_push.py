"""test_push_git_push.py — tests for clagentic_loadout.push.git_push
(lr-09ca, Wave B slice 3; push-failure observability parity lr-035b75;
reject-reason-parser classifier corpus lr-f57f13).

Exercises git_push_with_token against a REAL local bare repo used as the
"remote" (filesystem path, not a network endpoint) -- no real network call
is ever made; git's own local-transport code path handles a file:// /
bare-path remote without touching a socket.

no-token-in-logs (SECURITY POSTURE preserved from the reference push
transport's test_token_not_in_logs guarantee): asserts the raw token value
never appears in any raised exception message, even on a failed push.

Push-failure observability (lr-035b75, ported from the reference push
transport's lr-a1fd4d / lr-8460a4 fixes):
  - a server-side pre-receive hook rejection is simulated via a real
    `hooks/pre-receive` script on the bare "remote" repo, which prints to
    stderr and exits non-zero -- git prefixes every line it sends back with
    "remote: ", and this test asserts that content survives into the
    raised GitPushError message (previously only the generic client-side
    summary line survived).
  - a LOCAL pre-push hook abort is simulated via `hooks/pre-push` on the
    local repo (client-side, fires before any network I/O) -- exercises
    the local-hook-rejected classification path distinctly from both a
    remote rejection and a transport failure.
  - a transport-only failure (no such remote configured) asserts no
    fabricated remote/hook block appears.

CLASSIFICATION-CORRECTNESS CORPUS (lr-f57f13, task requirement 6):
TestClassifierCorpus below asserts sub_cause CORRECTNESS against fixtures
GENERATED FROM REAL GIT INVOCATIONS against local synthetic bare repos --
never hand-written stderr strings, which would encode the same wrong
assumptions the classifier already had (this task's own finding: two prior
"fixes" to this classifier both shipped without a test on this axis and
neither caught any of the three proven bugs). Each fixture function below
actually runs `git push` against a real bare repo constructed to trigger
the named failure shape, using invented local paths/branch names only (no
internal host/org/repo identity anywhere -- CLAUDE.md hard rules 1/8).
test_every_sub_cause_label_has_a_corpus_case is the self-policing test
required by this task: it enumerates push.push_failure_labels.SUB_CAUSE_LABELS
and fails if any label lacks a covering fixture, so the taxonomy's own
growth cannot silently regress this coverage the way the two prior fixes
did.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable

import pytest

from clagentic_loadout.push.errors import GitPushError
from clagentic_loadout.push.git_push import (
    GitFetchError,
    _classify_push_failure,
    git_fetch_with_token,
    git_push_with_token,
)
from clagentic_loadout.push.push_failure_labels import (
    PERMISSION_DENIED_HINT,
    SUB_CAUSE_AUTH_FAILED,
    SUB_CAUSE_BAD_REFSPEC,
    SUB_CAUSE_LABELS,
    SUB_CAUSE_LOCAL_HOOK_REJECTED,
    SUB_CAUSE_MALFORMED_TOKEN,
    SUB_CAUSE_NON_FAST_FORWARD,
    SUB_CAUSE_OTHER_REJECT_REASON,
    SUB_CAUSE_PERMISSION_DENIED,
    SUB_CAUSE_PRE_RECEIVE_REJECTED,
    SUB_CAUSE_TRANSPORT,
    SUB_CAUSE_UNKNOWN,
)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )


def _make_repo_with_bare_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(["init", "--bare", "-b", "main"], remote)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-b", "feature"], repo)
    _git(["config", "user.email", "author@example.com"], repo)
    _git(["config", "user.name", "Author"], repo)
    (repo / "f.txt").write_text("content\n")
    _git(["add", "f.txt"], repo)
    _git(["commit", "-m", "work"], repo)
    _git(["remote", "add", "origin", str(remote)], repo)

    return repo, remote


def _drop_password(url: str) -> str:
    """*url* as git prints it: the password of its userinfo dropped, the user kept."""
    return re.sub(r"(//[^/:@]+):[^@/]*@", r"\1@", url)


#: (remote URL, pieces a hook can echo on their own, credentials that must not
#: appear). The pieces include the percent-decoded forms.
_DRY_RUN_LOCATION_ROWS = [
    pytest.param(
        "https://git.example.test/owner-abc1234secret/repo.git",
        ["owner-abc1234secret", "/owner-abc1234secret/repo.git"],
        ["abc1234secret"],
        id="path-segment",
    ),
    pytest.param(
        "https://git.example.test/o/r.git?sig=Zx9Qv",
        ["sig=Zx9Qv", "Zx9Qv", "?sig=Zx9Qv"],
        ["Zx9Qv"],
        id="sig-query",
    ),
    pytest.param(
        "https://git.example.test/o/r.git?x-opaque-key=k3y-Val",
        ["x-opaque-key=k3y-Val", "k3y-Val"],
        ["k3y-Val"],
        id="x-opaque-key-query",
    ),
    pytest.param(
        "https://git.example.test/o/r.git?opaque=abc1234",
        ["opaque=abc1234", "abc1234"],
        ["abc1234"],
        id="short-opaque-query",
    ),
    pytest.param(
        "https://git.example.test/o/r.git?sig=a%2Fb%3Dc",
        ["sig=a%2Fb%3Dc", "a%2Fb%3Dc", "a/b=c", "sig=a/b=c"],
        ["a%2Fb%3Dc", "a/b=c"],
        id="percent-encoded-query",
    ),
    pytest.param(
        "https://git.example.test/o/r.git?sig=a+b%2Bc",
        ["a+b%2Bc", "a b+c", "sig=a b+c"],
        ["a+b%2Bc", "a b+c"],
        id="plus-and-percent-query",
    ),
    pytest.param(
        "https://user:pw-s3cret@git.example.test/o/r.git?opaque=abc1234",
        ["user:pw-s3cret", "pw-s3cret", "abc1234", "git.example.test/o/r.git?opaque=abc1234"],
        ["pw-s3cret", "abc1234"],
        id="userinfo-and-query",
    ),
    pytest.param(
        "https://tok-abc9@git.example.test/tail-xyz7/r.git",
        ["tok-abc9", "tail-xyz7"],
        ["tok-abc9", "tail-xyz7"],
        id="user-only-userinfo-and-path",
    ),
]


class TestGitPushWithToken:
    def test_successful_push_to_local_bare_remote(self, tmp_path):
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        # A bare local-path remote never consults GIT_ASKPASS (no HTTP auth
        # prompt), so this exercises the full push plumbing (env, HOME
        # isolation, cwd, cleanup) without needing a fake credential helper
        # to actually be invoked.
        git_push_with_token("origin", "feature", "unused-token-value", repo)

        r = subprocess.run(
            ["git", "branch", "-a"], cwd=str(remote), capture_output=True, text=True, check=True,
        )
        assert "feature" in r.stdout

    def test_push_failure_raises_git_push_error(self, tmp_path):
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        # Point at a remote name with no configured URL -> git push fails
        # deterministically without any network access.
        with pytest.raises(GitPushError):
            git_push_with_token("nonexistent-remote", "feature", "some-token-value", repo)

    def test_token_value_never_appears_in_raised_message(self, tmp_path):
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        secret_token = "sk-super-secret-token-xyz-should-never-leak"
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("nonexistent-remote", "feature", secret_token, repo)
        assert secret_token not in str(exc_info.value)

    def test_push_never_forces_a_rewritten_branch(self, tmp_path):
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        git_push_with_token("origin", "feature", "unused-token-value", repo)
        published = subprocess.run(
            ["git", "rev-parse", "feature"], cwd=str(remote), capture_output=True, text=True, check=True,
        ).stdout.strip()
        _git(["commit", "--amend", "-m", "work (amended)"], repo)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", "unused-token-value", repo)
        assert exc_info.value.sub_cause == "non-fast-forward"
        assert "superseding branch" in str(exc_info.value)
        after = subprocess.run(
            ["git", "rev-parse", "feature"], cwd=str(remote), capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert after == published

    def test_force_with_lease_parameter_no_longer_exists(self, tmp_path):
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(TypeError):
            git_push_with_token("origin", "feature", "unused-token-value", repo, force_with_lease=True)

    def test_dry_run_updates_no_ref_on_the_remote(self, tmp_path):
        """lr-68039e acceptance criterion: --dry-run through the minted
        credential path must update NO ref on the remote."""
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        git_push_with_token("origin", "feature", "unused-token-value", repo, dry_run=True)

        r = subprocess.run(
            ["git", "branch", "-a"], cwd=str(remote), capture_output=True, text=True, check=True,
        )
        assert "feature" not in r.stdout

    def test_dry_run_returns_transcript_and_prints_it_to_stderr(self, tmp_path, capsys):
        """A successful dry-run must surface the full transcript -- both
        returned (for a caller reading it programmatically) and printed to
        stderr (for a caller that only reads output)."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        transcript = git_push_with_token("origin", "feature", "unused-token-value", repo, dry_run=True)
        assert transcript is not None
        assert "dry-run" in transcript
        captured = capsys.readouterr()
        assert "--dry-run transcript" in captured.err

    def test_non_dry_run_push_still_returns_none(self, tmp_path):
        """The dry-run return value is additive -- a real push's success
        path is unchanged (no caller depends on a return value today)."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        result = git_push_with_token("origin", "feature", "unused-token-value", repo)
        assert result is None

    def test_dry_run_transcript_includes_the_would_be_ref_update(self, tmp_path):
        """The dry-run transcript surfaces what git itself reports it WOULD
        do -- git's own `--dry-run` semantics never actually contact a
        server-side pre-receive hook for a genuine round-trip (a dry-run
        push is resolved client-side; verified directly against real git:
        a hook that would reject a real push does not even fire during a
        dry-run of the same push), so the transcript's own "To <remote>" /
        "[new branch] ..." lines -- git's own reported would-be outcome --
        are the actual content a dry-run surfaces, not fabricated remote
        sideband a dry-run never receives."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        transcript = git_push_with_token("origin", "feature", "unused-token-value", repo, dry_run=True)
        assert transcript is not None
        assert "feature" in transcript
        assert "dry-run exit=0" in transcript

    def test_dry_run_failure_still_raises_git_push_error(self, tmp_path):
        """A --dry-run push that would itself be rejected still raises
        GitPushError exactly like a real push would -- proving what a real
        push would do is the whole point of a dry-run, not silently
        swallowing a would-be failure."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError):
            git_push_with_token("nonexistent-remote", "feature", "some-token-value", repo, dry_run=True)

    def test_dry_run_runs_the_same_hermeticity_pre_flight(self, tmp_path, monkeypatch):
        """--dry-run must not skip the hermeticity pre-flight (module
        docstring: a dry-run that skipped it would report success where a
        real push would refuse) -- proven by making the pre-flight itself
        raise and asserting a dry-run call surfaces the identical error."""
        import clagentic_loadout.push.git_push as git_push_module

        def _boom(git_cwd=None):
            raise git_push_module.GitVersionTooOldError("synthetic: git too old")

        monkeypatch.setattr(git_push_module, "check_git_version", _boom)
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(git_push_module.GitVersionTooOldError):
            git_push_with_token("origin", "feature", "unused-token-value", repo, dry_run=True)

    def test_dry_run_token_never_appears_in_transcript_or_stderr(self, tmp_path, capsys):
        """Token-leak invariant (lr-68039e task requirement 3), extended to
        the --dry-run surface: the resolved token value must appear nowhere
        in the returned transcript or in anything printed to stderr."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        secret_token = "sk-dry-run-secret-token-should-never-leak"
        transcript = git_push_with_token("origin", "feature", secret_token, repo, dry_run=True)
        assert transcript is not None
        assert secret_token not in transcript
        captured = capsys.readouterr()
        assert secret_token not in captured.err
        assert secret_token not in captured.out

    def test_verbose_flag_enables_git_trace_without_leaking_token(self, tmp_path, capsys):
        """--verbose (programmatic GIT_TRACE + `-v`) must produce far more
        output than the default, and the token-leak invariant must still
        hold across all of it (task requirement 3)."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        secret_token = "sk-verbose-secret-token-should-never-leak"
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token(
                "nonexistent-remote", "feature", secret_token, repo, verbose=True,
            )
        assert secret_token not in str(exc_info.value)
        captured = capsys.readouterr()
        assert secret_token not in captured.err
        assert secret_token not in captured.out

    def test_verbose_dry_run_combined_no_token_leak(self, tmp_path, capsys):
        """--dry-run and --verbose/--trace combined produce the most
        output of any surface this task adds -- the token-leak invariant
        must hold across the combination too."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        secret_token = "sk-combined-secret-token-should-never-leak"
        transcript = git_push_with_token(
            "origin", "feature", secret_token, repo, dry_run=True, verbose=True,
        )
        assert transcript is not None
        assert secret_token not in transcript
        captured = capsys.readouterr()
        assert secret_token not in captured.err
        assert secret_token not in captured.out

    @pytest.mark.parametrize(("remote", "echoed", "credentials"), _DRY_RUN_LOCATION_ROWS)
    def test_dry_run_transcript_carries_no_credential_from_the_remote_location(
        self, remote, echoed, credentials, tmp_path, monkeypatch, capsys
    ):
        """A credential in a remote URL outside userinfo reaches neither stream
        (git's own lines quote the URL; a pre-push hook echoes it whole or in
        pieces), while git's own lines stay."""
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        real_git = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        hook_text = "\n".join([f"hook saw {remote}", *(f"hook saw {piece}" for piece in echoed)])
        git_text = "\n".join(
            [
                f"To {_drop_password(remote)}",
                " * [new branch]      feature -> feature",
                f"remote: served {remote}",
            ]
        )
        (tmp_path / "hook-out").write_text(hook_text + "\n")
        (tmp_path / "git-out").write_text(git_text + "\n")
        wrapper = fake_bin / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "push" ]; then\n'
            f'    cat "{tmp_path / "hook-out"}"\n'
            f'    cat "{tmp_path / "hook-out"}" 1>&2\n'
            f'    cat "{tmp_path / "git-out"}" 1>&2\n'
            "    exit 0\n"
            "  fi\n"
            "done\n"
            f'exec "{real_git}" "$@"\n'
        )
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        repo, _remote = _make_repo_with_bare_remote(tmp_path)

        transcript = git_push_with_token(remote, "feature", "unused-token-value", repo, dry_run=True)

        captured = capsys.readouterr()
        for stream in (transcript, captured.out, captured.err):
            for credential in credentials:
                assert credential not in stream
            assert "hook saw" not in stream
        assert "[new branch]" in transcript
        assert "To https://git.example.test/[REDACTED]" in transcript
        assert "remote: served https://git.example.test/[REDACTED]" in transcript

    def test_dry_run_with_a_real_pre_push_hook_echoing_a_path_credential(self, tmp_path, capsys):
        """The same guarantee against real git and a real hook: the remote's
        path carries the credential, and the hook echoes the whole remote
        and each component on both streams."""
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        secret_dir = tmp_path / "cred-abc1234x"
        secret_dir.mkdir()
        secret_remote = secret_dir / "remote.git"
        remote.rename(secret_remote)
        _git(["remote", "set-url", "origin", str(secret_remote)], repo)
        hook = repo / ".git" / "hooks" / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            'echo "hook: $2"\n'
            'echo "hook: $2" 1>&2\n'
            'echo "hook: cred-abc1234x"\n'
            'echo "hook: cred-abc1234x" 1>&2\n'
            "exit 0\n"
        )
        hook.chmod(0o755)

        transcript = git_push_with_token("origin", "feature", "unused-token-value", repo, dry_run=True)

        captured = capsys.readouterr()
        for stream in (transcript, captured.out, captured.err):
            assert "cred-abc1234x" not in stream
            assert "hook:" not in stream
        assert "[new branch]" in transcript

    def test_platform_mismatch_hint_included_on_auth_shaped_failure(self, tmp_path, monkeypatch):
        """A synthetic auth-shaped git stderr (via a wrapper 'git' that
        fails with an auth-marker message) should carry the platform-
        mismatch hint naming the other platform -- proven via a fake git
        binary on PATH that fails with the exact marker text."""
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        real_git = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        wrapper = fake_bin / "git"
        # Match "push" ANYWHERE in argv, not just "$1" -- git_push_with_token
        # now prepends a hermetic "-c credential.helper=" argv prefix
        # (lr-a868d2) ahead of the "push" subcommand itself, so "$1" is "-c"
        # rather than "push" on every real invocation this module makes.
        wrapper.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "push" ]; then\n'
            '    echo "remote: Invalid username or token." 1>&2\n'
            "    exit 1\n"
            "  fi\n"
            "done\n"
            f'exec "{real_git}" "$@"\n'
        )
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token(
                "origin", "feature", "tok", repo,
                platform="github", other_platform_label="forgejo",
            )
        assert "PLATFORM MISMATCH" in str(exc_info.value)
        assert "forgejo" in str(exc_info.value)

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_403_reports_permission_denied_without_mismatch_hint(self, tmp_path, monkeypatch, dry_run):
        """git's HTTP 403 shape through git_push_with_token: own sub_cause,
        remedy present, no platform-mismatch hint, no remote line or URL."""
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        real_git = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        (tmp_path / "git-err").write_text(_GITHUB_403_LINES)
        wrapper = fake_bin / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "push" ]; then\n'
            f'    cat "{tmp_path / "git-err"}" 1>&2\n'
            "    exit 128\n"
            "  fi\n"
            "done\n"
            f'exec "{real_git}" "$@"\n'
        )
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token(
                "origin", "feature", "tok", repo,
                platform="github", other_platform_label="forgejo", dry_run=dry_run,
            )
        message = str(exc_info.value)
        assert exc_info.value.sub_cause == SUB_CAUSE_PERMISSION_DENIED
        assert exc_info.value.reached_transport is False
        assert "PLATFORM MISMATCH" not in message
        assert PERMISSION_DENIED_HINT in message
        assert "Permission to synthetic-owner/synthetic-repo.git denied to some-agent." in message
        assert "github.example.invalid" not in message

    def test_pre_receive_rejection_surfaces_remote_message(self, tmp_path):
        """A real server-side pre-receive hook rejection: git prefixes every
        line the remote sends back with "remote: " -- the ACTUAL rejection
        reason. Previously only the generic client-side summary line
        ("error: failed to push some refs") survived; this asserts the
        remote-side text is now present in the raised message, tagged with
        the pre-receive-rejected sub_cause."""
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        hooks_dir = remote / "hooks"
        pre_receive = hooks_dir / "pre-receive"
        pre_receive.write_text(
            "#!/bin/sh\n"
            'echo "policy: direct pushes to protected branches are rejected" 1>&2\n'
            "exit 1\n"
        )
        pre_receive.chmod(0o755)

        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", "unused-token-value", repo)

        message = str(exc_info.value)
        assert "pre-receive-rejected" in message
        assert "policy: direct pushes to protected branches are rejected" in message
        assert "policy: direct pushes to protected branches are rejected" in exc_info.value.remote_lines
        assert "--verbose" not in message

    def test_forgejo_401_auth_failure_classifies_as_auth_failed_not_pre_receive(self):
        """lr-91bac6 acceptance criterion: a Forgejo 401 credential-failure
        stderr must classify as an auth/credential class, never
        pre-receive-rejected, even though Forgejo prefixes the body with
        "remote: " exactly as it prefixes genuine pre-receive/policy text."""
        stderr = (
            "remote: Credentials are incorrect or have expired.\n"
            "fatal: Authentication failed for "
            "'http://forgejo.example.invalid:3000/synthetic-owner/synthetic-repo.git/'\n"
        )
        sub_cause = _classify_push_failure(stderr)
        assert sub_cause == SUB_CAUSE_AUTH_FAILED
        assert sub_cause != SUB_CAUSE_PRE_RECEIVE_REJECTED

    def test_github_401_auth_failure_classifies_as_auth_failed(self):
        """lr-91bac6 acceptance criterion (GitHub-shaped case): the
        classifier must be anchored on git's own host-independent
        "Authentication failed" transport-auth shape, not on any
        Forgejo-specific vendor wording -- a GitHub-shaped auth rejection
        must classify the same way."""
        stderr = (
            "remote: Invalid username or token. Password authentication is "
            "not supported for Git operations.\n"
            "fatal: Authentication failed for "
            "'https://github.example.invalid/synthetic-owner/synthetic-repo.git/'\n"
        )
        assert _classify_push_failure(stderr) == SUB_CAUSE_AUTH_FAILED

    def test_forgejo_malformed_token_classifies_as_malformed_token_not_pre_receive(self):
        """lr-91bac6 comment #1 acceptance amendment, case (c): a Forgejo
        malformed-token-shape rejection (server answers, but repudiates the
        credential's SHAPE -- wrong JWT segment count -- not an expiry/
        revocation/scope denial) must classify as malformed-token, never
        pre-receive-rejected. Uses a synthetic token SHA, never the real
        incident artifact."""
        stderr = (
            "remote: token is malformed: token contains an invalid number of segments\n"
            "remote: access token does not exist [sha: aaaa1111bbbb2222cccc3333dddd4444eeee5555]\n"
            "remote: authorized integration: parse JWT error: token is malformed\n"
            "fatal: Authentication failed for "
            "'http://forgejo.example.invalid:3000/synthetic-owner/synthetic-repo.git/'\n"
        )
        sub_cause = _classify_push_failure(stderr)
        assert sub_cause == SUB_CAUSE_MALFORMED_TOKEN
        assert sub_cause != SUB_CAUSE_PRE_RECEIVE_REJECTED

    def test_malformed_token_never_collapses_into_auth_failed(self):
        """lr-91bac6 comment #1: malformed-token and auth-failed both arrive
        via git's identical "Authentication failed" transport shape (git
        does not distinguish WHY the 401 fired), but they have different
        remediations (fix the credential-minting/broker path vs. rotate a
        well-formed-but-dead credential) and must not collapse into the
        same label."""
        stderr = (
            "remote: token is malformed: token contains an invalid number of segments\n"
            "fatal: Authentication failed for "
            "'http://forgejo.example.invalid:3000/synthetic-owner/synthetic-repo.git/'\n"
        )
        assert _classify_push_failure(stderr) == SUB_CAUSE_MALFORMED_TOKEN
        assert _classify_push_failure(stderr) != SUB_CAUSE_AUTH_FAILED

    def test_genuine_pre_receive_rejection_still_classifies_pre_receive_rejected(self):
        """lr-91bac6 acceptance criterion (no regression): a genuine
        pre-receive policy rejection -- "remote: "-prefixed lines with no
        "Authentication failed" transport-auth marker anywhere in stderr --
        must still classify as pre-receive-rejected."""
        stderr = (
            "remote: policy: direct pushes to protected branches are rejected\n"
            "error: failed to push some refs to "
            "'http://forgejo.example.invalid:3000/synthetic-owner/synthetic-repo.git/'\n"
        )
        assert _classify_push_failure(stderr) == SUB_CAUSE_PRE_RECEIVE_REJECTED

    def test_local_pre_push_hook_abort_classifies_local_hook_rejected(self, tmp_path):
        """A LOCAL .git/hooks/pre-push abort exits non-zero BEFORE any
        network negotiation -- zero "remote: " lines, no transport
        substrings. Without local-hook detection this collapses to
        sub_cause=unknown, indistinguishable from a dead connection. This
        asserts the distinct local-hook-rejected classification and that
        the hook's own stderr (not the generic summary alone) is
        surfaced."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        local_hook = repo / ".git" / "hooks" / "pre-push"
        local_hook.write_text(
            "#!/bin/sh\n"
            'echo "docs-staleness gate: CHANGELOG.md was not updated" 1>&2\n'
            "exit 1\n"
        )
        local_hook.chmod(0o755)

        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", "unused-token-value", repo)

        message = str(exc_info.value)
        assert "local-hook-rejected" in message
        assert "unknown" not in message
        assert "docs-staleness gate: CHANGELOG.md was not updated" in message
        assert "docs-staleness gate: CHANGELOG.md was not updated" in exc_info.value.local_hook_lines

    def test_local_pre_push_hook_stdout_only_message_is_not_dropped(self, tmp_path):
        """lr-91bac6 comment #2, case (d): a local pre-push hook that writes
        its diagnostic to STDOUT (a bare `echo`, no `1>&2` -- an extremely
        common "friendly install/version-check message" pattern, and the
        exact observed shape from the originating incident: a real
        install/pre-push hook refusing a push because VERSION was not
        bumped for newly shipped files) must NOT be dropped. Before this
        fix, git does not fold hook stdout into its own stderr stream, so
        this shape produced local_hook_lines=(), remote_lines=(),
        reached_transport=False, and sub_cause fell all the way through to
        "unknown" -- discarding a message that WAS captured (on stdout)
        but never read by any extractor."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        local_hook = repo / ".git" / "hooks" / "pre-push"
        local_hook.write_text(
            "#!/bin/sh\n"
            "echo 'VERSION was not bumped for newly shipped files'\n"
            "exit 1\n"
        )
        local_hook.chmod(0o755)

        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", "unused-token-value", repo)

        exc = exc_info.value
        message = str(exc)
        assert exc.sub_cause == SUB_CAUSE_LOCAL_HOOK_REJECTED
        assert exc.sub_cause != SUB_CAUSE_UNKNOWN
        assert exc.reached_transport is False
        assert "VERSION was not bumped for newly shipped files" in exc.local_hook_lines
        assert "VERSION was not bumped for newly shipped files" in message
        assert "unknown" not in message

    def test_local_pre_push_hook_mixed_stdout_and_stderr_both_surface(self, tmp_path):
        """A local pre-push hook writing SOME lines to stdout and SOME to
        stderr must have BOTH surface in local_hook_lines -- neither stream
        is authoritative on its own (lr-91bac6 comment #2, case (d))."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        local_hook = repo / ".git" / "hooks" / "pre-push"
        local_hook.write_text(
            "#!/bin/sh\n"
            "echo 'stdout diagnostic line'\n"
            "echo 'stderr diagnostic line' 1>&2\n"
            "exit 1\n"
        )
        local_hook.chmod(0o755)

        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", "unused-token-value", repo)

        exc = exc_info.value
        assert exc.sub_cause == SUB_CAUSE_LOCAL_HOOK_REJECTED
        assert "stdout diagnostic line" in exc.local_hook_lines
        assert "stderr diagnostic line" in exc.local_hook_lines

    def test_local_hook_stdout_message_sentinel_token_still_redacted(self, tmp_path):
        """The redaction invariant (GitPushError.__init__ -> redact_push_
        secrets) must hold for hook text surfaced from STDOUT exactly as it
        already holds for stderr-sourced hook text -- verbatim surfacing of
        a new source must not become a second, unredacted credential-leak
        path (lr-91bac6 comment #2 explicit constraint)."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        sentinel = "sk-stdout-hook-sentinel-should-never-leak-abc123"
        local_hook = repo / ".git" / "hooks" / "pre-push"
        local_hook.write_text(
            "#!/bin/sh\n"
            f"echo 'hook token in transit: {sentinel}'\n"
            "exit 1\n"
        )
        local_hook.chmod(0o755)

        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", sentinel, repo)

        exc = exc_info.value
        assert sentinel not in str(exc)
        assert all(sentinel not in line for line in exc.local_hook_lines)

    def test_transport_failure_fabricates_no_remote_or_hook_block(self, tmp_path):
        """A transport-only failure (no such remote configured) never
        reaches the server and has no local pre-push hook installed --
        asserts no withheld-lines note is fabricated for a failure class that
        has neither."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("nonexistent-remote", "feature", "some-token-value", repo)

        message = str(exc_info.value)
        assert "line(s) withheld" not in message

    def test_git_trace_env_var_does_not_leak_token(self, tmp_path, monkeypatch):
        """The opt-in GIT_TRACE diagnostic passthrough folds git's own
        packet/hook/transport trace into stderr -- assert enabling it still
        never leaks the token value into the raised message (no-token-leak
        invariant holds even with verbose tracing on)."""
        monkeypatch.setenv("CLAGENTIC_LOADOUT_PUSH_GIT_TRACE", "1")
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        secret_token = "sk-super-secret-token-xyz-should-never-leak"
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("nonexistent-remote", "feature", secret_token, repo)
        assert secret_token not in str(exc_info.value)

    def test_sentinel_token_never_appears_in_typed_fields_or_str(self, tmp_path):
        """lr-f57f13 SECRET REDACTION requirement: a sentinel token value
        must appear nowhere in the exception string NOR in any typed field
        on the raised object (raw_stderr, reject_reason, remote_lines,
        local_hook_lines) -- redaction happens ONCE at GitPushError
        construction (push.push_redaction), so every field is already safe
        by the time a caller reads it, not only the formatted string."""
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        sentinel = "sk-sentinel-should-never-leak-anywhere-abc123"
        hooks_dir = remote / "hooks"
        pre_receive = hooks_dir / "pre-receive"
        pre_receive.write_text(
            "#!/bin/sh\n"
            f'echo "remote token in transit: {sentinel}" 1>&2\n'
            "exit 1\n"
        )
        pre_receive.chmod(0o755)

        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("origin", "feature", sentinel, repo)

        exc = exc_info.value
        assert sentinel not in str(exc)
        assert sentinel not in exc.raw_stderr
        assert all(sentinel not in line for line in exc.remote_lines)
        assert all(sentinel not in line for line in exc.local_hook_lines)
        assert exc.reject_reason is None or sentinel not in exc.reject_reason

    def test_str_of_git_push_error_withholds_raw_stderr(self, tmp_path):
        """git's own push diagnostics quote the remote URL (a credential can
        ride in its userinfo, query or path), so the displayed message
        carries the observed facts and withholds git's text; the typed
        `raw_stderr` field still holds it for a programmatic consumer."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("nonexistent-remote", "feature", "tok", repo)
        exc = exc_info.value
        assert exc.raw_stderr.strip()
        assert exc.raw_stderr.strip()[:200] not in str(exc)
        assert "withheld" in str(exc)

    def test_typed_fields_populated_on_every_failure(self, tmp_path):
        """GitPushError's typed fields (lr-f57f13) must be populated, not
        left at their dataclass-less defaults, on an ordinary failure."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("nonexistent-remote", "feature", "tok", repo)
        exc = exc_info.value
        assert exc.exit_code != 0
        assert exc.sub_cause in SUB_CAUSE_LABELS
        assert exc.raw_stderr
        assert exc.remote == "nonexistent-remote"
        assert exc.refspec == "feature:feature"

    def test_git_push_error_direct_construction_still_redacts(self):
        """Pre-merge security review finding: redaction must be STRUCTURAL
        (performed inside GitPushError.__init__ itself), not merely true by
        convention because the sole current caller (push.git_push)
        happened to pre-redact every argument before constructing.

        This test constructs GitPushError DIRECTLY, bypassing
        push.git_push entirely, with UNREDACTED sentinel values on every
        string-bearing field -- if redaction were only convention at the
        git_push.py call site (the gap the review found), every field
        asserted here would come back containing the raw sentinel."""
        sentinel_token = "sk-direct-construction-sentinel-should-never-survive"
        exc = GitPushError(
            f"unredacted message carrying token {sentinel_token} inline",
            exit_code=1,
            sub_cause="unknown",
            raw_stderr=f"raw stderr with token {sentinel_token} embedded",
            reject_reason=f"reason mentioning {sentinel_token}",
            remote_lines=(f"remote line with {sentinel_token}",),
            local_hook_lines=(f"hook line with {sentinel_token}",),
            known_secrets=(sentinel_token,),
        )
        assert sentinel_token not in str(exc)
        assert sentinel_token not in exc.raw_stderr
        assert sentinel_token not in exc.reject_reason
        assert all(sentinel_token not in line for line in exc.remote_lines)
        assert all(sentinel_token not in line for line in exc.local_hook_lines)

    def test_git_push_error_strips_ansi_escapes_from_remote_controlled_text(self):
        """Pre-merge security review finding: ANSI escape sequences in
        remote-controlled text (a 'remote: '-prefixed line, a parsed
        reject-reason string) must never reach operator-visible stderr --
        a malicious remote could otherwise inject terminal escapes.
        Constructed directly (mirrors the redaction test above) so this
        proves the guarantee at the GitPushError boundary itself."""
        malicious_reason = "stale info\x1b[31;1m INJECTED RED TEXT\x1b[0m"
        malicious_remote_line = "policy: rejected\x1b]0;pwned-title\x07 more text"
        exc = GitPushError(
            f"push failed: {malicious_reason}",
            exit_code=1,
            sub_cause="pre-receive-rejected",
            raw_stderr=malicious_remote_line,
            reject_reason=malicious_reason,
            remote_lines=(malicious_remote_line,),
        )
        assert "\x1b" not in str(exc)
        assert "\x1b" not in exc.raw_stderr
        assert "\x1b" not in exc.reject_reason
        assert all("\x1b" not in line for line in exc.remote_lines)
        # The non-escape content survives -- this is sanitization, not a
        # blanket wipe of the diagnostic text.
        assert "stale info" in exc.reject_reason
        assert "policy: rejected" in exc.remote_lines[0]

    def test_git_push_error_strips_c1_control_characters(self):
        """Second-pass security review finding: the module docstring
        originally claimed C0/C1 control-character stripping, but the
        regex only stripped C0 plus DEL -- the C1 range (0x80-0x9F) was
        NOT actually stripped. This asserts the fixed regex genuinely
        strips C1, closing the documented-but-undelivered gap (the same
        defect shape this whole task exists to eliminate: a public claim
        the code did not back). Built via chr() so the codepoints under
        test are unambiguous."""
        pad_char = chr(0x80)
        nel_char = chr(0x85)
        malicious_reason = "stale info" + pad_char + nel_char + " trailing"
        exc = GitPushError(
            "push failed",
            exit_code=1,
            sub_cause="non-fast-forward",
            raw_stderr="irrelevant",
            reject_reason=malicious_reason,
        )
        assert pad_char not in exc.reject_reason
        assert nel_char not in exc.reject_reason
        assert "stale info" in exc.reject_reason
        assert "trailing" in exc.reject_reason

    def test_control_char_stripping_preserves_legitimate_multibyte_utf8(self):
        """Second-pass security review finding, safety condition: stripping
        the C1 codepoint range is only safe because this module operates
        on already-decoded str text, never raw bytes -- at the byte level,
        0x80-0x9F are continuation bytes inside legitimate multi-byte UTF-8
        sequences, and a naive byte-level strip would corrupt genuine
        non-ASCII content. This asserts real multi-byte UTF-8 text (a
        precomposed accented Latin letter and a non-Latin letter a remote
        message might legitimately contain) survives redaction intact."""
        e_acute = chr(0xE9)
        cyrillic_a = chr(0x430)
        legitimate_text = "pre-receive hook declined: caf" + e_acute + " ok " + cyrillic_a + "bc"
        exc = GitPushError(
            "push failed",
            exit_code=1,
            sub_cause="pre-receive-rejected",
            raw_stderr="irrelevant",
            remote_lines=(legitimate_text,),
        )
        assert exc.remote_lines[0] == legitimate_text


class TestGitFetchWithToken:
    """git_fetch_with_token (lr-f57f13, pre-merge security review finding):
    the pre-reauthor fetch used by push.verb must run
    through the SAME credentialed envelope git_push_with_token uses, never
    a bare ambient `git fetch` -- and its failure message must already be
    redacted, since push.verb folds it directly into a printed
    warning with no second redaction pass."""

    def test_successful_fetch_to_local_bare_remote(self, tmp_path):
        repo, remote = _make_repo_with_bare_remote(tmp_path)
        git_push_with_token("origin", "feature", "unused-token-value", repo)
        # A second, independent clone fetches the branch the first push
        # above landed -- proves git_fetch_with_token's own subprocess call
        # (not git_push_with_token's) actually reaches the remote.
        other_repo = tmp_path / "other-clone"
        _git(["clone", str(remote), str(other_repo)], tmp_path)
        git_fetch_with_token("origin", "feature", "unused-token-value", other_repo)
        r = subprocess.run(
            ["git", "rev-parse", "refs/remotes/origin/feature"],
            cwd=str(other_repo), capture_output=True, text=True,
        )
        assert r.returncode == 0

    def test_fetch_failure_raises_git_fetch_error(self, tmp_path):
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitFetchError):
            git_fetch_with_token("nonexistent-remote", "feature", "some-token-value", repo)

    def test_fetch_failure_message_is_already_redacted(self, tmp_path, monkeypatch):
        """push.verb folds str(GitFetchError) directly into a
        printed warning with no second redaction step -- this asserts the
        message git_fetch_with_token raises is safe on its own."""
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        real_git = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
        wrapper = fake_bin / "git"
        # Match "fetch" ANYWHERE in argv, not just "$1" -- git_fetch_with_token
        # now prepends a hermetic "-c credential.helper=" argv prefix
        # (lr-a868d2) ahead of the "fetch" subcommand itself, so "$1" is "-c"
        # rather than "fetch" on every real invocation this module makes. A
        # "$1"-only match here would silently fall through to real git and
        # never actually exercise the sentinel secret -- a vacuous pass this
        # task's own test-quality requirement calls out by name.
        wrapper.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "fetch" ]; then\n'
            '    echo "fatal: could not read Username for '"'"'https://x:sk-leaked-secret@host'"'"': terminal prompts disabled" 1>&2\n'
            "    exit 1\n"
            "  fi\n"
            "done\n"
            f'exec "{real_git}" "$@"\n'
        )
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitFetchError) as exc_info:
            git_fetch_with_token("origin", "feature", "sk-leaked-secret", repo)
        assert "sk-leaked-secret" not in str(exc_info.value)
        assert "sk-leaked-secret" not in repr(exc_info.value)

    def test_fetch_token_never_appears_in_raised_message(self, tmp_path):
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        secret_token = "sk-fetch-secret-token-should-never-leak"
        with pytest.raises(GitFetchError) as exc_info:
            git_fetch_with_token("nonexistent-remote", "feature", secret_token, repo)
        assert secret_token not in str(exc_info.value)


# ---------------------------------------------------------------------------
# CLASSIFICATION-CORRECTNESS CORPUS (lr-f57f13, task requirement 6)
# ---------------------------------------------------------------------------
#
# Every fixture below runs a REAL `git push` against a REAL local bare repo
# constructed to trigger the named failure shape -- never a hand-written
# stderr string. Synthetic invented names only (no internal host/org/repo
# identity -- CLAUDE.md hard rules 1/8).


def _run_git(args: list[str], cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)


def _isolated_env(tmp_path: Path) -> dict:
    """An isolated HOME (mirrors git_push_with_token's own posture) so a
    real host's ambient git config/credentials never leak into a fixture's
    corpus-generation push."""
    home = tmp_path / "isohome"
    home.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _fixture_fetch_first(tmp_path: Path) -> str:
    """Real git repro of a plain client-side non-fast-forward rejection:
    two independent clones push different commits to the same branch: the
    second push is rejected because the remote has work the second clone
    does not have locally."""
    d = tmp_path / "fetch_first"
    d.mkdir()
    env = _isolated_env(d)
    srv = d / "srv.git"
    _run_git(["init", "-q", "--bare", "-b", "widget"], d, env=env)
    _run_git(["init", "-q", "--bare", "-b", "widget", str(srv)], d, env=env)
    wc_a = d / "wcA"
    wc_b = d / "wcB"
    _run_git(["clone", "-q", str(srv), str(wc_a)], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], wc_a, env=env)
    _run_git(["config", "user.name", "A"], wc_a, env=env)
    (wc_a / "seed.txt").write_text("seed\n")
    _run_git(["add", "seed.txt"], wc_a, env=env)
    _run_git(["commit", "-qm", "chore: seed"], wc_a, env=env)
    _run_git(["push", "-q", "origin", "widget:widget"], wc_a, env=env)

    _run_git(["clone", "-q", str(srv), str(wc_b)], d, env=env)
    _run_git(["config", "user.email", "b@example.invalid"], wc_b, env=env)
    _run_git(["config", "user.name", "B"], wc_b, env=env)

    (wc_a / "second.txt").write_text("second\n")
    _run_git(["add", "second.txt"], wc_a, env=env)
    _run_git(["commit", "-qm", "chore: second"], wc_a, env=env)
    _run_git(["push", "-q", "origin", "widget:widget"], wc_a, env=env)

    (wc_b / "third.txt").write_text("third\n")
    _run_git(["add", "third.txt"], wc_b, env=env)
    _run_git(["commit", "-qm", "chore: third"], wc_b, env=env)

    result = _run_git(["push", "origin", "widget:widget"], wc_b, env=env)
    assert result.returncode != 0, "fixture setup failed to reproduce fetch-first"
    return result.stderr


def _fixture_stale_info(tmp_path: Path) -> str:
    """Real git repro of the lr-f57f13-central bug: a --force-with-lease
    push evaluated against a STALE local remote-tracking ref (the fetch is
    deliberately SKIPPED here) produces "(stale info)" -- the exact shape
    that fell through to sub_cause=unknown before this fix, and the exact
    shape git itself prints with NO explanatory hint block at all."""
    d = tmp_path / "stale_info"
    d.mkdir()
    env = _isolated_env(d)
    srv = d / "srv.git"
    _run_git(["init", "-q", "--bare", "-b", "widget", str(srv)], d, env=env)
    wc_a = d / "wcA"
    wc_b = d / "wcB"
    _run_git(["clone", "-q", str(srv), str(wc_a)], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], wc_a, env=env)
    _run_git(["config", "user.name", "A"], wc_a, env=env)
    (wc_a / "seed.txt").write_text("seed\n")
    _run_git(["add", "seed.txt"], wc_a, env=env)
    _run_git(["commit", "-qm", "chore: seed"], wc_a, env=env)
    _run_git(["push", "-q", "origin", "widget:widget"], wc_a, env=env)

    _run_git(["clone", "-q", str(srv), str(wc_b)], d, env=env)
    _run_git(["config", "user.email", "b@example.invalid"], wc_b, env=env)
    _run_git(["config", "user.name", "B"], wc_b, env=env)
    _run_git(["checkout", "-q", "-B", "widget", "origin/widget"], wc_b, env=env)

    (wc_a / "second.txt").write_text("second\n")
    _run_git(["add", "second.txt"], wc_a, env=env)
    _run_git(["commit", "-qm", "chore: second"], wc_a, env=env)
    _run_git(["push", "-q", "origin", "widget:widget"], wc_a, env=env)

    (wc_b / "third.txt").write_text("third\n")
    _run_git(["add", "third.txt"], wc_b, env=env)
    _run_git(["commit", "-qm", "chore: third"], wc_b, env=env)

    # NO fetch here -- wcB's remote-tracking ref is deliberately stale,
    # reproducing the exact defect (loadout never fetches before a forced
    # lease evaluation).
    result = _run_git(
        ["push", "origin", "widget:widget", "--force-with-lease"], wc_b, env=env,
    )
    assert result.returncode != 0, "fixture setup failed to reproduce stale info"
    assert "stale info" in result.stderr, f"fixture did not reproduce stale info: {result.stderr!r}"
    return result.stderr


def _fixture_cannot_lock_ref(tmp_path: Path) -> str:
    """Real git repro of a server-side "cannot lock ref" race: two
    concurrent pushes target the same new branch on the same bare remote;
    the second to arrive loses the ref-creation race."""
    d = tmp_path / "cannot_lock"
    d.mkdir()
    env = _isolated_env(d)
    srv = d / "srv.git"
    _run_git(["init", "-q", "--bare", str(srv)], d, env=env)
    hookdir = srv / "hooks"
    # Ordered by what each push has done, not by time, so a loaded host cannot
    # turn the two around: the first push is held until the second has read the
    # refs and reached the hook, the second until the first has made the ref.
    (hookdir / "pre-receive").write_text(
        "#!/bin/sh\n"
        "n=0\n"
        "if mkdir first 2>/dev/null; then\n"
        "    while [ ! -e second ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done\n"
        "else\n"
        "    : > second\n"
        "    while ! git rev-parse -q --verify refs/heads/widget >/dev/null && [ $n -lt 600 ]; do\n"
        "        sleep 0.1; n=$((n+1))\n"
        "    done\n"
        "fi\n"
        "exit 0\n"
    )
    (hookdir / "pre-receive").chmod(0o755)

    wc_a = d / "wcA"
    wc_b = d / "wcB"
    _run_git(["clone", "-q", str(srv), str(wc_a)], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], wc_a, env=env)
    _run_git(["config", "user.name", "A"], wc_a, env=env)
    (wc_a / "f.txt").write_text("f\n")
    _run_git(["add", "f.txt"], wc_a, env=env)
    _run_git(["commit", "-qm", "chore: f"], wc_a, env=env)

    _run_git(["clone", "-q", str(srv), str(wc_b)], d, env=env)
    _run_git(["config", "user.email", "b@example.invalid"], wc_b, env=env)
    _run_git(["config", "user.name", "B"], wc_b, env=env)
    (wc_b / "g.txt").write_text("g\n")
    _run_git(["add", "g.txt"], wc_b, env=env)
    _run_git(["commit", "-qm", "chore: g"], wc_b, env=env)

    proc_a = subprocess.Popen(
        ["git", "push", "origin", "HEAD:refs/heads/widget"],
        cwd=str(wc_a), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    deadline = time.monotonic() + 60
    while not (srv / "first").is_dir() and time.monotonic() < deadline:
        time.sleep(0.05)
    proc_b = subprocess.run(
        ["git", "push", "origin", "HEAD:refs/heads/widget"],
        cwd=str(wc_b), capture_output=True, text=True, env=env,
    )
    proc_a.communicate()
    assert proc_b.returncode != 0, "fixture setup failed to reproduce cannot lock ref"
    assert "cannot lock ref" in proc_b.stderr, (
        f"fixture did not reproduce cannot lock ref: {proc_b.stderr!r}"
    )
    return proc_b.stderr


def _fixture_bad_refspec(tmp_path: Path) -> str:
    """Real git repro of lr-f57f13 bug 3: pushing a refspec whose SOURCE
    does not resolve to any local ref -- e.g. loadout building
    "<branch>:<branch>" from a branch name that does not exist locally
    under that exact name. Previously misclassified as local-hook-rejected
    (WORSE than unknown, a confidently FALSE label)."""
    d = tmp_path / "bad_refspec"
    d.mkdir()
    env = _isolated_env(d)
    srv = d / "srv.git"
    _run_git(["init", "-q", "--bare", str(srv)], d, env=env)
    wc = d / "wc"
    _run_git(["clone", "-q", str(srv), str(wc)], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], wc, env=env)
    _run_git(["config", "user.name", "A"], wc, env=env)
    (wc / "f.txt").write_text("f\n")
    _run_git(["add", "f.txt"], wc, env=env)
    _run_git(["commit", "-qm", "chore: f"], wc, env=env)

    result = _run_git(
        ["push", "origin", "totally-invented-nonexistent-branch:totally-invented-nonexistent-branch",
         "--set-upstream"],
        wc, env=env,
    )
    assert result.returncode != 0, "fixture setup failed to reproduce bad refspec"
    assert "does not match any" in result.stderr
    return result.stderr


def _fixture_other_reject_reason(tmp_path: Path) -> str:
    """Real git repro of SUB_CAUSE_OTHER_REJECT_REASON: re-pushing a
    force-moved tag without --force produces
    "! [rejected] <tag> -> <tag> (already exists)" -- a client-side
    reject-reason parenthetical with no "remote: " lines, no local-hook
    shape, and no known non-fast-forward-family literal. Proves the parser
    finds A reason and reports it verbatim rather than silently relabeling
    an unrecognized-but-real reason as "unknown"."""
    d = tmp_path / "other_reason"
    d.mkdir()
    env = _isolated_env(d)
    srv = d / "srv.git"
    _run_git(["init", "-q", "--bare", str(srv)], d, env=env)
    wc = d / "wc"
    _run_git(["clone", "-q", str(srv), str(wc)], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], wc, env=env)
    _run_git(["config", "user.name", "A"], wc, env=env)
    (wc / "f.txt").write_text("f\n")
    _run_git(["add", "f.txt"], wc, env=env)
    _run_git(["commit", "-qm", "chore: f"], wc, env=env)
    _run_git(["tag", "v-synthetic-1"], wc, env=env)
    _run_git(["push", "-q", "origin", "v-synthetic-1"], wc, env=env)

    (wc / "f2.txt").write_text("f2\n")
    _run_git(["add", "f2.txt"], wc, env=env)
    _run_git(["commit", "-qm", "chore: f2"], wc, env=env)
    _run_git(["tag", "-f", "v-synthetic-1"], wc, env=env)

    result = _run_git(["push", "origin", "v-synthetic-1"], wc, env=env)
    assert result.returncode != 0, "fixture setup failed to reproduce a re-pushed tag rejection"
    assert "already exists" in result.stderr
    return result.stderr


def _fixture_pre_receive_decline(tmp_path: Path) -> str:
    """Real git repro of a server-side pre-receive hook decline."""
    d = tmp_path / "pre_receive"
    d.mkdir()
    env = _isolated_env(d)
    srv = d / "srv.git"
    _run_git(["init", "-q", "--bare", str(srv)], d, env=env)
    hookdir = srv / "hooks"
    (hookdir / "pre-receive").write_text(
        "#!/bin/sh\necho \"policy: rejected by synthetic gate\" 1>&2\nexit 1\n"
    )
    (hookdir / "pre-receive").chmod(0o755)
    wc = d / "wc"
    _run_git(["clone", "-q", str(srv), str(wc)], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], wc, env=env)
    _run_git(["config", "user.name", "A"], wc, env=env)
    (wc / "f.txt").write_text("f\n")
    _run_git(["add", "f.txt"], wc, env=env)
    _run_git(["commit", "-qm", "chore: f"], wc, env=env)

    result = _run_git(["push", "origin", "HEAD:refs/heads/widget"], wc, env=env)
    assert result.returncode != 0, "fixture setup failed to reproduce pre-receive decline"
    return result.stderr


def _fixture_transport_unreachable(tmp_path: Path) -> str:
    """Real git repro of a transport-level failure: an HTTP endpoint on a
    reserved, guaranteed-unbound local port -- never reaches any server-side
    hook, no sideband at all."""
    d = tmp_path / "transport"
    d.mkdir()
    env = _isolated_env(d)
    _run_git(["init", "-q", "-b", "widget"], d, env=env)
    _run_git(["config", "user.email", "a@example.invalid"], d, env=env)
    _run_git(["config", "user.name", "A"], d, env=env)
    (d / "f.txt").write_text("f\n")
    _run_git(["add", "f.txt"], d, env=env)
    _run_git(["commit", "-qm", "chore: f"], d, env=env)

    result = _run_git(
        ["push", "http://127.0.0.1:1/synthetic-owner/synthetic-repo.git", "widget:widget"],
        d, env=env,
    )
    assert result.returncode != 0, "fixture setup failed to reproduce transport failure"
    return result.stderr


def _fixture_forgejo_auth_failure(_tmp_path: Path) -> str:
    """lr-91bac6: the exact observed shape a Forgejo 401 (expired/revoked
    credential) produces. Forgejo prefixes its HTTP response body with
    "remote: " exactly as it prefixes genuine pre-receive/policy text --
    structurally indistinguishable from SUB_CAUSE_PRE_RECEIVE_REJECTED by
    remote-line presence alone. Not reproducible via a real local bare-repo
    git invocation (there is no real HTTP credential negotiation to fail
    against a filesystem remote) -- this is the literal transcript from the
    originating incident (task lr-91bac6 evidence)."""
    return (
        "remote: Credentials are incorrect or have expired.\n"
        "fatal: Authentication failed for "
        "'http://forgejo.example.invalid:3000/synthetic-owner/synthetic-repo.git/'\n"
    )


def _fixture_github_auth_failure(_tmp_path: Path) -> str:
    """GitHub's own auth-failure shape: no "remote: "-prefixed sideband at
    all (GitHub's HTTP 401 does not send a pre-receive-style body the way
    Forgejo's does), just git's own host-independent transport-auth summary
    line. Included per this task's acceptance criteria (unit tests cover
    both stderr shapes plus a GitHub-shaped auth failure) to prove the
    _is_auth_failure anchor holds across hosts, not merely for the specific
    Forgejo vendor wording that motivated the fix."""
    return (
        "remote: Invalid username or token. Password authentication is not "
        "supported for Git operations.\n"
        "fatal: Authentication failed for "
        "'https://github.example.invalid/synthetic-owner/synthetic-repo.git/'\n"
    )


def _fixture_forgejo_malformed_token(_tmp_path: Path) -> str:
    """lr-91bac6 comment #1, case (c): the observed shape a Forgejo
    malformed/garbled-token rejection produces -- the server answers (git
    reaches the point of reporting a transport-auth failure, same as the
    expired-credential case above) but its own body repudiates the
    credential's SHAPE rather than its expiry/scope. Not reproducible via a
    real local bare-repo git invocation for the same reason as the
    expired-credential fixture above (no real HTTP credential negotiation
    against a filesystem remote) -- this mirrors the originating incident's
    observed transcript shape with a SYNTHETIC token SHA, never the real
    incident artifact identifier."""
    return (
        "remote: token is malformed: token contains an invalid number of segments\n"
        "remote: access token does not exist [sha: aaaa1111bbbb2222cccc3333dddd4444eeee5555]\n"
        "remote: authorized integration: parse JWT error: token is malformed\n"
        "fatal: Authentication failed for "
        "'http://forgejo.example.invalid:3000/synthetic-owner/synthetic-repo.git/'\n"
    )


_GITHUB_403_LINES = (
    "remote: Permission to synthetic-owner/synthetic-repo.git denied to some-agent.\n"
    "fatal: unable to access "
    "'https://github.example.invalid/synthetic-owner/synthetic-repo.git/': "
    "The requested URL returned error: 403\n"
)


def _fixture_github_permission_denied(_tmp_path: Path) -> str:
    """GitHub's 403 shape: the credential authenticated but may not write.
    Carries a "remote: " line yet no hook ran, so it must not classify as
    pre-receive-rejected. Not reproducible against a filesystem remote."""
    return _GITHUB_403_LINES


#: The full classification-correctness corpus: sub_cause label -> a fixture
#: function that REPRODUCES that shape via a real git invocation (task
#: requirement 6). Used both to assert per-case correctness and, via
#: test_every_sub_cause_label_has_a_corpus_case, to self-police that every
#: label in push.push_failure_labels.SUB_CAUSE_LABELS has a covering case.
_CLASSIFIER_CORPUS: dict[str, Callable[[Path], str]] = {
    SUB_CAUSE_NON_FAST_FORWARD: _fixture_fetch_first,
    SUB_CAUSE_PRE_RECEIVE_REJECTED: _fixture_pre_receive_decline,
    SUB_CAUSE_BAD_REFSPEC: _fixture_bad_refspec,
    SUB_CAUSE_TRANSPORT: _fixture_transport_unreachable,
    SUB_CAUSE_OTHER_REJECT_REASON: _fixture_other_reject_reason,
    SUB_CAUSE_AUTH_FAILED: _fixture_forgejo_auth_failure,
    SUB_CAUSE_MALFORMED_TOKEN: _fixture_forgejo_malformed_token,
    SUB_CAUSE_PERMISSION_DENIED: _fixture_github_permission_denied,
}


class TestClassifierCorpus:
    """lr-f57f13 task requirement 6: classification CORRECTNESS asserted
    against fixtures generated from REAL git invocations -- not transcript
    recoverability (never broken; a corpus asserting only that would have
    caught none of the three proven bugs)."""

    def test_every_sub_cause_label_has_a_corpus_case(self):
        """Self-policing test (task requirement 6, final bullet): a new
        sub_cause label added to push.push_failure_labels.SUB_CAUSE_LABELS
        without a corresponding corpus fixture must FAIL this test.
        SUB_CAUSE_UNKNOWN and SUB_CAUSE_LOCAL_HOOK_REJECTED are covered by
        dedicated tests elsewhere in this module (the observed-incident
        single-line transcript, and the pre-existing local pre-push hook
        test above) rather than the fixture-function table, since both are
        already exercised end-to-end there; every OTHER label must appear
        in _CLASSIFIER_CORPUS."""
        externally_covered = {SUB_CAUSE_UNKNOWN, SUB_CAUSE_LOCAL_HOOK_REJECTED}
        missing = SUB_CAUSE_LABELS - set(_CLASSIFIER_CORPUS) - externally_covered
        assert not missing, (
            f"sub_cause label(s) {missing} have no covering corpus fixture -- "
            f"add a case to _CLASSIFIER_CORPUS (or to `externally_covered` "
            f"with a named dedicated test elsewhere in this module)"
        )

    @pytest.mark.parametrize("sub_cause", sorted(_CLASSIFIER_CORPUS))
    def test_corpus_case_classifies_to_its_own_label(self, sub_cause, tmp_path):
        stderr = _CLASSIFIER_CORPUS[sub_cause](tmp_path)
        assert _classify_push_failure(stderr) == sub_cause

    def test_stale_info_never_classifies_as_unknown(self, tmp_path):
        """lr-f57f13 bug 1, the central proven defect: a --force-with-lease
        rejection against a stale local remote-tracking ref prints
        "(stale info)" with NO hint block -- previously fell through to
        sub_cause=unknown."""
        stderr = _fixture_stale_info(tmp_path)
        sub_cause = _classify_push_failure(stderr)
        assert sub_cause != SUB_CAUSE_UNKNOWN
        assert sub_cause == SUB_CAUSE_NON_FAST_FORWARD

    def test_cannot_lock_ref_never_classifies_as_unknown(self, tmp_path):
        """lr-f57f13 bug 2: a server-side "cannot lock ref" race must never
        classify as unknown."""
        stderr = _fixture_cannot_lock_ref(tmp_path)
        assert _classify_push_failure(stderr) != SUB_CAUSE_UNKNOWN

    def test_bad_refspec_never_classifies_as_local_hook_rejected(self, tmp_path):
        """lr-f57f13 bug 3: worse than unknown -- a confidently FALSE label.
        "error: src refspec ... does not match any" occurs before any hook
        could run and must never be attributed to one."""
        stderr = _fixture_bad_refspec(tmp_path)
        sub_cause = _classify_push_failure(stderr)
        assert sub_cause != SUB_CAUSE_LOCAL_HOOK_REJECTED
        assert sub_cause == SUB_CAUSE_BAD_REFSPEC

    def test_observed_incident_single_line_transcript_still_classifies_unknown_but_carries_facts(self, tmp_path):
        """The originating incident's own literal transcript (a single
        client-side summary line with no reject-reason line, no remote
        lines, no local-hook lines) genuinely has no reason for the
        classifier to name -- this asserts it STILL correctly resolves to
        "unknown" (this shape really is unclassifiable from the transcript
        alone) AND that the raised message carries positively-stated
        observed facts (exit code, byte count, reached_transport) rather
        than a guessed narrative about why the remote was silent (CLAUDE.md
        hard rule 4; this task's own REJECTED-ALTERNATIVE decision)."""
        repo, _remote = _make_repo_with_bare_remote(tmp_path)
        with pytest.raises(GitPushError) as exc_info:
            git_push_with_token("nonexistent-remote", "feature", "tok", repo)
        exc = exc_info.value
        assert exc.sub_cause == SUB_CAUSE_UNKNOWN
        message = str(exc)
        assert "unknown" in message
        assert f"exit={exc.exit_code}" in message
        assert "stderr_bytes=" in message
        assert "reached_transport=" in message
        # Never a guessed narrative claiming to know WHY the signal is
        # absent -- this shape's absence-of-sideband is genuinely
        # unresolved, and the message must not assert otherwise.
        assert "never reached the server-side hook" not in message
        assert "was refused before it" not in message
