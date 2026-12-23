"""Tests for push.verify (repo-declared verification commands run by
loadout-push): config loading, runner, and the verb integration on the
create-PR and --update-pr paths."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.push import detached_verify, verb
from clagentic_loadout.push.remote_readback import RemoteReadback
from clagentic_loadout.bounded_capture import TailBuffer
from clagentic_loadout.push.push_redaction import TRUNCATION_MARKER
from clagentic_loadout.push.verify_config import (
    InvalidVerifyConfigError,
    VerifyEntry,
    load_verify_entries,
)
from clagentic_loadout.repo_checks.spec import ChecksBlockError, parse_checks_block
from clagentic_loadout.repo_test import locks as test_locks
from clagentic_loadout.repo_test import store as test_store
from clagentic_loadout.repo_test.verb import _describe_start
from clagentic_loadout.push.verify_run import (
    FORWARDED_LINE_RE,
    SECTION_BEGIN_MARKER,
    SECTION_END_MARKER,
    VerificationFailedError,
    VerifyResult,
    append_section,
    append_to_existing,
    build_child_env,
    describe_command,
    render_skipped_section,
    render_verification_section,
    run_verifications,
)
from clagentic_loadout.verdict_record.emit import emit_record
from clagentic_loadout.verdict_record.record import KIND_PUSH_VERIFY, gate_name, utc_timestamp
from clagentic_loadout.verdict_record.store import records_at_head, records_root
from tests._repo_test_support import own_session_child_program, pid_is_gone, profile_text, wait_for_file
from tests._support.push_verb import (  # noqa: F401  (fixtures reused, not redefined)
    RecordingTokenProvider as _RecordingTokenProvider,
    RefusingTokenProvider as _RefusingTokenProvider,
    forgejo_create_opener as _forgejo_create_opener,
    isolate_user_config_root,
    json_resp as _json_resp,
    repo_with_remote,
    run_main as _run_main,
)

PY = sys.executable


def _write_verify(repo, entries) -> None:
    config_dir = repo / ".clagentic" / "loadout"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump({"push": {"verify": entries}}), encoding="utf-8"
    )
    # Keep the config out of `git status`: the tree must read clean unless a
    # test makes it dirty on purpose. Skipped for non-git scratch dirs.
    git_dir = repo / ".git"
    if git_dir.is_dir():
        exclude = git_dir / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ".clagentic/" not in existing:
            exclude.write_text(existing + ".clagentic/\n", encoding="utf-8")


def _fenced_bodies_are_safe(section: str) -> bool:
    """True when no backtick run inside a fenced block is as long as the
    block's opening fence, i.e. the content cannot close the fence early."""
    lines = section.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].rstrip()
        fence = stripped[: len(stripped) - len(stripped.lstrip("`"))]
        if len(fence) >= 3 and stripped.startswith(fence + "text"):
            j = i + 1
            while j < len(lines) and lines[j].strip() != fence:
                if fence in lines[j]:
                    return False
                j += 1
            if j == len(lines):
                return False
            i = j
        i += 1
    return True


def _py(name, code, timeout=30):
    return {"name": name, "argv": [PY, "-c", code], "timeout_seconds": timeout}


def _capturing_create_opener(captured: list):
    def opener(req, timeout=15):
        if req.get_method() == "POST" and req.full_url.endswith("/pulls"):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(201, {"number": 42})
        raise AssertionError(f"unexpected: {req.get_method()} {req.full_url}")

    return opener


def _create_argv(repo, *extra):
    return [
        "--repo-path", str(repo), "--platform", "forgejo",
        "--title", "feat: t", "--body-stdin", *extra,
    ]


def _remote_has_branch(remote, branch="feature") -> bool:
    out = subprocess.run(
        ["git", "ls-remote", str(remote), f"refs/heads/{branch}"],
        capture_output=True, text=True, check=True,
    ).stdout
    return bool(out.strip())


def _track_upstream_at_head(repo) -> None:
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/feature", "HEAD"], cwd=repo, check=True
    )
    subprocess.run(
        ["git", "branch", "--set-upstream-to=origin/feature"],
        cwd=repo, check=True, capture_output=True,
    )


def _head(repo) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_ahead(repo) -> None:
    """Track the upstream at HEAD, then commit one more change so the
    checkout is ahead of it."""
    _track_upstream_at_head(repo)
    (repo / "more.txt").write_text("more\n")
    subprocess.run(["git", "add", "more.txt"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: more work"], cwd=repo, check=True, capture_output=True
    )


class TestConfig:
    def test_absent_config_is_empty(self, tmp_path):
        assert load_verify_entries(tmp_path) == ()

    def test_loads_entries_with_default_timeout(self, tmp_path):
        _write_verify(tmp_path, [{"name": "unit", "argv": ["make", "test"]}])
        (entry,) = load_verify_entries(tmp_path)
        assert entry.name == "unit"
        assert entry.argv == ("make", "test")
        assert entry.timeout_seconds > 0

    @pytest.mark.parametrize(
        "bad",
        [
            "not-a-list",
            [{"name": "x", "argv": "make test"}],
            [{"name": "x", "argv": []}],
            [{"name": "", "argv": ["a"]}],
            [{"name": "x", "argv": ["a"], "timeout_seconds": 0}],
            [{"name": "x", "argv": ["a"], "timeout_seconds": True}],
            [{"name": "x", "argv": ["a"], "timeout_seconds": float("nan")}],
            [{"name": "x", "argv": ["a"], "timeout_seconds": float("inf")}],
            [{"name": "x", "argv": ["a"], "timeout_seconds": float("-inf")}],
            [{"name": "x", "argv": ["a"]}, {"name": "x", "argv": ["b"]}],
            ["bare-string"],
        ],
    )
    def test_malformed_config_raises(self, tmp_path, bad):
        _write_verify(tmp_path, bad)
        with pytest.raises(InvalidVerifyConfigError):
            load_verify_entries(tmp_path)


class TestNullVerifyKey:
    def test_explicit_null_is_malformed(self, tmp_path):
        _write_verify(tmp_path, None)
        with pytest.raises(InvalidVerifyConfigError):
            load_verify_entries(tmp_path)

    def test_explicit_null_exits_config_invalid(self, repo_with_remote, monkeypatch):
        repo, remote = repo_with_remote
        _write_verify(repo, None)
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_CONFIG_INVALID == 39
        assert not _remote_has_branch(remote)
        assert sent == []


class TestBoundedCapture:
    def test_tail_buffer_never_exceeds_twice_the_limit(self):
        buf = TailBuffer(100)
        for _ in range(1000):
            buf.append(b"x" * 37)
            assert len(buf._data) <= 200 + 37
        assert len(buf.value()) == 100 and buf.dropped

    def test_tail_buffer_under_limit_is_not_marked_dropped(self):
        buf = TailBuffer(100)
        buf.append(b"abc")
        assert buf.value() == b"abc" and not buf.dropped

    def test_fifty_megabytes_of_output_records_only_the_tail(self, tmp_path):
        code = (
            "import sys\n"
            "chunk = b'a' * (1024 * 1024)\n"
            "for _ in range(50):\n"
            "    sys.stdout.buffer.write(chunk)\n"
            "    sys.stderr.buffer.write(chunk)\n"
            "sys.stdout.buffer.write(b'\\nEND-OUT\\n')\n"
            "sys.stderr.buffer.write(b'\\nEND-ERR\\n')\n"
        )
        entry = VerifyEntry("flood", (PY, "-c", code), 120)
        (result,) = run_verifications((entry,), tmp_path)
        assert result.passed
        assert len(result.stdout_tail) < 2100 and len(result.stderr_tail) < 2100
        assert result.stdout_tail.startswith("...[truncated]")
        assert result.stdout_tail.endswith("END-OUT")
        assert result.stderr_tail.endswith("END-ERR")

    def test_flood_then_timeout_still_kills_and_keeps_tail(self, tmp_path):
        code = (
            "import sys, time\n"
            "sys.stdout.write('a' * 5000000 + '\\nLAST\\n'); sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        entry = VerifyEntry("hang", (PY, "-c", code), 1.5)
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        assert info.value.failed.timed_out
        assert info.value.failed.stdout_tail.endswith("LAST")


class TestRunner:
    def test_pass_records_exit_and_output(self, tmp_path):
        entry = VerifyEntry("ok", (PY, "-c", "print('hello')"), 30)
        (result,) = run_verifications((entry,), tmp_path)
        assert result.passed and result.exit_code == 0
        section = render_verification_section((result,))
        assert "ok" in section and "PASS" in section and "hello" in section

    def test_failure_raises_with_named_check_and_tail(self, tmp_path):
        entry = VerifyEntry(
            "lint", (PY, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"), 30
        )
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        assert info.value.failed.exit_code == 3
        assert "lint" in str(info.value) and "boom" in str(info.value)

    def test_timeout_is_a_failure(self, tmp_path):
        entry = VerifyEntry("slow", (PY, "-c", "import time; time.sleep(30)"), 0.5)
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        assert info.value.failed.timed_out
        assert "TIMEOUT" in str(info.value)

    def test_timeout_says_so_when_the_process_tree_could_not_be_ended(self, tmp_path, monkeypatch):
        from clagentic_loadout.push import verify_run

        real = verify_run.end_process_tree

        def refused(pid):
            real(pid)
            return False

        monkeypatch.setattr(verify_run, "end_process_tree", refused)
        entry = VerifyEntry("slow", (PY, "-c", "import time; time.sleep(30)"), 0.5)
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        assert "process tree could not be ended" in info.value.failed.stderr_tail

    def test_timeout_ends_a_child_that_started_its_own_session(self, tmp_path):
        # The test verb starts its test runner this way; a group kill misses it.
        pidfile = tmp_path / "child.pid"
        code = own_session_child_program(pidfile)
        entry = VerifyEntry("tree", (PY, "-c", code), 3)
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        assert info.value.failed.timed_out
        assert pid_is_gone(int(wait_for_file(pidfile)))

    def test_the_test_verbs_run_line_reaches_stderr_while_the_check_runs(self, tmp_path, monkeypatch):
        line = _describe_start(
            "20260101T000000Z-7", {"repo": {"name": "r", "path": "/r"}, "head_sha": "a" * 40, "dirty": False}, "started"
        )
        assert FORWARDED_LINE_RE.match(line.encode())
        seen = tmp_path / "seen"

        class Sink:
            text = ""

            def write(self, data):
                self.text += data
                if "run 20260101T000000Z-7 started" in self.text:
                    seen.write_text("1")
                return len(data)

            def flush(self):
                pass

        sink = Sink()
        monkeypatch.setattr(sys, "stderr", sink)
        # The check ends 0 only once the push's stderr has shown the line, so a
        # line held back until the check ended would fail it.
        code = (
            "import os, sys, time\n"
            f"sys.stderr.write('other output\\n{line}\\n'); sys.stderr.flush()\n"
            "for _ in range(1000):\n"
            f"    if os.path.exists({str(seen)!r}): sys.exit(0)\n"
            "    time.sleep(0.02)\n"
            "sys.exit(5)\n"
        )
        (result,) = run_verifications((VerifyEntry("verb", (PY, "-c", code), 30),), tmp_path)
        assert result.passed
        assert "run 20260101T000000Z-7 started" in sink.text
        assert "other output" not in sink.text
        assert "other output" in result.stderr_tail and "started" in result.stderr_tail

    def test_missing_executable_is_a_failure(self, tmp_path):
        entry = VerifyEntry("ghost", ("definitely-not-a-real-binary-xyz",), 5)
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        assert "COULD NOT START" in str(info.value)

    def test_stops_at_first_failure(self, tmp_path):
        marker = tmp_path / "ran-second"
        entries = (
            VerifyEntry("first", (PY, "-c", "raise SystemExit(1)"), 30),
            VerifyEntry("second", (PY, "-c", f"open({str(marker)!r}, 'w')"), 30),
        )
        with pytest.raises(VerificationFailedError):
            run_verifications(entries, tmp_path)
        assert not marker.exists()

    def test_output_is_bounded_and_fence_safe(self, tmp_path):
        entry = VerifyEntry(
            "noisy", (PY, "-c", "print('x' * 10000 + '```')"), 30
        )
        (result,) = run_verifications((entry,), tmp_path)
        assert len(result.stdout_tail) < 2100
        # An unbroken start-cut line is withheld whole, so only the marker remains.
        assert result.stdout_tail.strip() == TRUNCATION_MARKER.strip()
        assert _fenced_bodies_are_safe(render_verification_section((result,)))

    def test_line_broken_output_keeps_tail_and_escalates_fence(self, tmp_path):
        entry = VerifyEntry(
            "noisy", (PY, "-c", "print('x' * 10000 + '\\n' + 'tail ```')"), 30
        )
        (result,) = run_verifications((entry,), tmp_path)
        assert len(result.stdout_tail) < 2100
        section = render_verification_section((result,))
        assert "````text" in section
        assert _fenced_bodies_are_safe(section)

    def test_runs_in_given_cwd_without_a_shell(self, tmp_path):
        entry = VerifyEntry(
            "cwd", (PY, "-c", "import os; print(os.getcwd()); print('$HOME;echo hi')"), 30
        )
        (result,) = run_verifications((entry,), tmp_path)
        assert str(tmp_path.resolve()) in result.stdout_tail
        assert "$HOME;echo hi" in result.stdout_tail


class TestVerbCreatePath:
    def test_absent_config_body_is_unchanged(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert sent[0]["body"] == "some body"

    def test_pass_appends_verification_section_to_body(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        _write_verify(repo, [_py("unit", "print('all green')")])
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        body = sent[0]["body"]
        assert body.startswith("some body")
        assert "## Verification" in body and "unit" in body and "all green" in body

    def test_failure_refuses_before_push_and_pr(self, repo_with_remote, monkeypatch, capsys):
        repo, remote = repo_with_remote
        _write_verify(repo, [_py("unit", "import sys; print('red'); sys.exit(2)")])
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_FAILED
        err = capsys.readouterr().err
        assert "unit" in err and "red" in err
        assert not _remote_has_branch(remote)
        assert sent == []

    def test_timeout_refuses(self, repo_with_remote, monkeypatch):
        repo, remote = repo_with_remote
        _write_verify(repo, [_py("slow", "import time; time.sleep(30)", timeout=0.5)])
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_FAILED
        assert not _remote_has_branch(remote)
        assert sent == []

    def test_skip_verify_is_logged_and_recorded_in_body(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, remote = repo_with_remote
        marker = repo.parent / "should-not-exist"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        sent: list = []
        code = _run_main(
            _create_argv(repo, "--skip-verify"),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert not marker.exists()
        assert "BYPASSED via --skip-verify" in capsys.readouterr().err
        assert "SKIPPED" in sent[0]["body"] and "unit" in sent[0]["body"]

    def test_skip_verify_without_config_leaves_body_unchanged(
        self, repo_with_remote, monkeypatch
    ):
        repo, _remote = repo_with_remote
        sent: list = []
        code = _run_main(
            _create_argv(repo, "--skip-verify"),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert sent[0]["body"] == "some body"

    def test_malformed_config_exits_config_invalid(self, repo_with_remote, monkeypatch):
        repo, remote = repo_with_remote
        _write_verify(repo, "not-a-list")
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_CONFIG_INVALID
        assert not _remote_has_branch(remote)
        assert sent == []

    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_non_finite_timeout_exits_config_invalid(self, repo_with_remote, monkeypatch, bad):
        repo, remote = repo_with_remote
        _write_verify(repo, [_py("unit", "pass", timeout=bad)])
        sent: list = []
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_CONFIG_INVALID
        assert not _remote_has_branch(remote)
        assert sent == []

    def test_dry_run_does_not_run_verification(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        marker = repo.parent / "dry-run-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        code = _run_main(
            _create_argv(repo, "--dry-run"),
            token_provider=_RecordingTokenProvider(),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert not marker.exists()


class TestVerbUpdatePath:
    def _update_opener(
        self, captured: list, head_sha: str | None = None, requests: list | None = None
    ):
        def opener(req, timeout=15):
            if requests is not None:
                requests.append((req.get_method(), req.full_url))
            if req.get_method() == "GET":
                payload = {"body": "existing body"}
                if head_sha is not None:
                    payload["head"] = {"sha": head_sha}
                return _json_resp(200, payload)
            if req.get_method() == "PATCH":
                captured.append(json.loads(req.data.decode("utf-8")))
                return _json_resp(200, {})
            raise AssertionError(f"unexpected: {req.get_method()} {req.full_url}")

        return opener

    @staticmethod
    def _assert_only_head_read(requests: list, sent: list) -> None:
        """A refused update made exactly one host request, the PR-head GET,
        and no write."""
        assert len(requests) == 1
        method, url = requests[0]
        assert method == "GET" and url.endswith("/pulls/42")
        assert sent == []

    def test_body_update_runs_verification_and_records_it(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        _write_verify(repo, [_py("unit", "print('fine')")])
        sent: list = []
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--body-stdin", "--replace-body",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=self._update_opener(sent, _head(repo)),
            stdin_text=json.dumps({"body": "new body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert "## Verification" in sent[0]["body"]

    def test_body_update_failure_refuses_and_updates_nothing(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        _write_verify(repo, [_py("unit", "raise SystemExit(1)")])
        sent: list = []
        requests: list = []
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--body-stdin", "--replace-body",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=self._update_opener(sent, _head(repo), requests),
            stdin_text=json.dumps({"body": "new body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_FAILED
        self._assert_only_head_read(requests, sent)

    def _title_update(self, repo, monkeypatch, sent=None):
        return _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--title", "feat: new title",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=self._update_opener([] if sent is None else sent, _head(repo)),
            monkeypatch=monkeypatch,
        )

    def test_metadata_only_update_without_new_commits_skips_and_says_so(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        _track_upstream_at_head(repo)
        marker = repo.parent / "update-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        sent: list = []
        code = self._title_update(repo, monkeypatch, sent)
        assert code == verb.EXIT_OK
        assert not marker.exists()
        assert "SKIPPED" in capsys.readouterr().err
        assert len(sent) == 1 and sent[0]["title"] == "feat: new title"

    def test_title_only_update_with_new_commits_runs_verification(
        self, repo_with_remote, monkeypatch
    ):
        repo, _remote = repo_with_remote
        _commit_ahead(repo)
        marker = repo.parent / "update-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        assert self._title_update(repo, monkeypatch) == verb.EXIT_OK
        assert marker.exists()

    def test_title_only_update_with_new_commits_and_failing_check_refuses(
        self, repo_with_remote, monkeypatch
    ):
        repo, _remote = repo_with_remote
        _commit_ahead(repo)
        _write_verify(repo, [_py("unit", "raise SystemExit(1)")])
        sent: list = []
        requests: list = []
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--title", "feat: new title",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=self._update_opener(sent, _head(repo), requests),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_FAILED
        self._assert_only_head_read(requests, sent)

    def test_no_body_pass_appends_record_to_existing_body(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        _commit_ahead(repo)
        _write_verify(repo, [_py("unit", "print('fine')")])
        sent: list = []
        assert self._title_update(repo, monkeypatch, sent) == verb.EXIT_OK
        body = sent[0]["body"]
        assert body.startswith("existing body")
        assert "## Verification" in body and "unit" in body and "PASS" in body

    def test_no_body_fail_refuses_and_updates_nothing(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        _commit_ahead(repo)
        _write_verify(repo, [_py("unit", "raise SystemExit(1)")])
        sent: list = []
        requests: list = []
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--title", "feat: new title",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=self._update_opener(sent, _head(repo), requests),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_FAILED
        self._assert_only_head_read(requests, sent)

    def test_no_body_skip_verify_records_skip_in_body(self, repo_with_remote, monkeypatch):
        repo, _remote = repo_with_remote
        _commit_ahead(repo)
        marker = repo.parent / "skip-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        sent: list = []
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--title", "feat: new title", "--skip-verify",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=self._update_opener(sent, _head(repo)),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert not marker.exists()
        assert sent[0]["body"].startswith("existing body")
        assert "SKIPPED" in sent[0]["body"] and "unit" in sent[0]["body"]

    def test_title_only_update_with_unknown_upstream_runs_verification(
        self, repo_with_remote, monkeypatch
    ):
        repo, _remote = repo_with_remote
        marker = repo.parent / "update-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        assert self._title_update(repo, monkeypatch) == verb.EXIT_OK
        assert marker.exists()


class TestUpdateVerifiesOnlyThePrHead:
    _OTHER_SHA = "b" * 40

    def _opener(self, sent: list, head_payload):
        def opener(req, timeout=15):
            if req.get_method() == "GET":
                payload = {"body": "existing body"}
                if head_payload is not None:
                    payload["head"] = head_payload
                return _json_resp(200, payload)
            sent.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(200, {})

        return opener

    def _update(self, repo, monkeypatch, opener):
        return _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--body-stdin", "--replace-body",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=opener,
            stdin_text=json.dumps({"body": "new body"}),
            monkeypatch=monkeypatch,
        )

    def _result(self, capsys) -> dict:
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    def test_checkout_not_at_pr_head_runs_nothing_and_names_both_shas(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        marker = repo.parent / "not-head-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        sent: list = []
        code = self._update(
            repo, monkeypatch, self._opener(sent, {"sha": self._OTHER_SHA})
        )
        assert code == verb.EXIT_OK
        assert not marker.exists()
        assert sent[0]["body"] == "new body"
        captured = capsys.readouterr()
        assert _head(repo) in captured.err and self._OTHER_SHA in captured.err
        assert "not the PR head" in captured.err
        result = json.loads(captured.out.strip().splitlines()[-1])
        assert result["verification"] == "skipped_not_pr_head"
        assert "verification_sha" not in result
        assert result["pushed"] is False

    def test_checkout_at_pr_head_runs_and_stamps_the_commit(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        _write_verify(repo, [_py("unit", "print('fine')")])
        sent: list = []
        code = self._update(repo, monkeypatch, self._opener(sent, {"sha": _head(repo)}))
        assert code == verb.EXIT_OK
        assert f"Tested commit: {_head(repo)}" in sent[0]["body"]
        result = self._result(capsys)
        assert result["verification"] == "ran"
        assert result["verification_sha"] == _head(repo)

    @pytest.mark.parametrize("head_payload", [None, {}, {"sha": None}])
    def test_unreadable_pr_head_fails_closed(
        self, repo_with_remote, monkeypatch, capsys, head_payload
    ):
        repo, _remote = repo_with_remote
        marker = repo.parent / "unreadable-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        sent: list = []
        code = self._update(repo, monkeypatch, self._opener(sent, head_payload))
        assert code == verb.EXIT_OK
        assert not marker.exists()
        assert "## Verification" not in sent[0]["body"]
        captured = capsys.readouterr()
        assert "PR head unreadable" in captured.err
        assert json.loads(captured.out.strip().splitlines()[-1])["verification"] == (
            "skipped_not_pr_head"
        )

    def test_pr_read_http_error_fails_closed(self, repo_with_remote, monkeypatch, capsys):
        repo, _remote = repo_with_remote
        marker = repo.parent / "http-error-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        sent: list = []

        def opener(req, timeout=15):
            if req.get_method() == "GET":
                return _json_resp(500, {})
            sent.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(200, {})

        assert self._update(repo, monkeypatch, opener) == verb.EXIT_OK
        assert not marker.exists()
        assert "## Verification" not in sent[0]["body"]

    def test_skip_flag_and_no_new_commits_and_unconfigured_are_reported(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        sent: list = []
        opener = self._opener(sent, {"sha": _head(repo)})
        assert self._update(repo, monkeypatch, opener) == verb.EXIT_OK
        assert self._result(capsys)["verification"] == "none"

        _write_verify(repo, [_py("unit", "pass")])
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo", "--update-pr",
                "--pr", "42", "--body-stdin", "--replace-body", "--skip-verify",
            ],
            token_provider=_RecordingTokenProvider(), opener=opener,
            stdin_text=json.dumps({"body": "b"}), monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert self._result(capsys)["verification"] == "skipped_flag"

        _track_upstream_at_head(repo)
        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo", "--update-pr",
                "--pr", "42", "--title", "feat: new title",
            ],
            token_provider=_RecordingTokenProvider(), opener=opener, monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        assert self._result(capsys)["verification"] == "skipped_no_new_commits"


class TestDirtyTreeAndShaFormats:
    def _update(self, repo, monkeypatch, head: str):
        sent: list = []

        def opener(req, timeout=15):
            if req.get_method() == "GET":
                return _json_resp(200, {"body": "existing body", "head": {"sha": head}})
            sent.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(200, {})

        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--body-stdin", "--replace-body",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=opener,
            stdin_text=json.dumps({"body": "new body"}),
            monkeypatch=monkeypatch,
        )
        return code, sent

    def _result(self, capsys) -> dict:
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    @pytest.mark.parametrize("dirtying", ["tracked", "untracked"])
    def test_update_with_dirty_tree_runs_nothing(
        self, repo_with_remote, monkeypatch, capsys, dirtying
    ):
        repo, _remote = repo_with_remote
        marker = repo.parent / "dirty-marker"
        _write_verify(repo, [_py("unit", f"open({str(marker)!r}, 'w')")])
        if dirtying == "tracked":
            (repo / "feature.txt").write_text("edited\n")
        else:
            (repo / "scratch.txt").write_text("new\n")
        code, sent = self._update(repo, monkeypatch, _head(repo))
        assert code == verb.EXIT_OK
        assert not marker.exists()
        assert sent[0]["body"] == "new body"
        captured = capsys.readouterr()
        assert "uncommitted changes in 1 path(s)" in captured.err
        result = json.loads(captured.out.strip().splitlines()[-1])
        assert result["verification"] == "skipped_dirty_tree"
        assert "verification_sha" not in result

    def test_update_untracked_directory_reports_one_entry(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        _write_verify(repo, [_py("unit", "print('fine')")])
        scratch = repo / "scratch_dir"
        scratch.mkdir()
        for i in range(20):
            (scratch / f"f{i}.txt").write_text("x\n")
        code, _sent = self._update(repo, monkeypatch, _head(repo))
        assert code == verb.EXIT_OK
        captured = capsys.readouterr()
        assert (
            "uncommitted changes in 1 path(s) (untracked-only): ?? scratch_dir/;"
            in captured.err
        )
        assert "20" not in captured.err
        result = json.loads(captured.out.strip().splitlines()[-1])
        assert result["verification"] == "skipped_dirty_tree"

    # (setup, expected entries, expected untracked_only)
    @pytest.mark.parametrize(
        "setup,entries,untracked_only",
        [
            ("clean", (), False),
            ("untracked_dir", ("?? scratch_dir/",), True),
            ("tracked_and_untracked", (" M feature.txt", "?? new.txt"), False),
        ],
    )
    def test_dirty_tree_probe(self, repo_with_remote, setup, entries, untracked_only):
        repo, _remote = repo_with_remote
        if setup == "untracked_dir":
            (repo / "scratch_dir").mkdir()
            for i in range(20):
                (repo / "scratch_dir" / f"f{i}.txt").write_text("x\n")
        elif setup == "tracked_and_untracked":
            (repo / "feature.txt").write_text("edited\n")
            (repo / "new.txt").write_text("new\n")
        tree = verb._dirty_tree(repo)
        assert tree is not None
        assert tree.entries == entries
        assert tree.count == len(entries)
        assert tree.untracked_only is untracked_only

    def test_dirty_tree_message_lists_paths_for_mixed_tree(self):
        tree = verb.DirtyTree(entries=(" M feature.txt", "?? new.txt"), untracked_only=False)
        message = verb._dirty_skip_message(tree)
        assert "2 path(s): " in message
        assert "untracked-only" not in message
        assert " M feature.txt" in message and "?? new.txt" in message

    def test_dirty_tree_message_truncates_with_remainder(self):
        total = verb.DIRTY_ENTRIES_SHOWN + 3
        entries = tuple(f"?? f{i}.txt" for i in range(total))
        message = verb._dirty_skip_message(verb.DirtyTree(entries=entries, untracked_only=True))
        assert f"{total} path(s) (untracked-only)" in message
        assert "?? f0.txt" in message
        assert f"?? f{verb.DIRTY_ENTRIES_SHOWN}.txt" not in message
        assert "and 3 more" in message

    def test_dirty_tree_unreadable_state(self, tmp_path, monkeypatch):
        class _Probe:
            returncode = 128
            stdout = ""

        monkeypatch.setattr("subprocess.run", lambda *a, **k: _Probe())
        assert verb._dirty_tree(tmp_path) is None
        assert "an unreadable number of path(s)" in verb._dirty_skip_message(None)

    def test_update_ignored_file_does_not_make_tree_dirty(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        _write_verify(repo, [_py("unit", "print('fine')")])
        (repo / ".gitignore").write_text("*.log\n")
        subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "chore: ignore logs"],
            cwd=repo, check=True, capture_output=True,
        )
        (repo / "noise.log").write_text("x\n")
        code, _sent = self._update(repo, monkeypatch, _head(repo))
        assert code == verb.EXIT_OK
        assert self._result(capsys)["verification"] == "ran"

    def test_create_with_dirty_tree_and_failing_check_still_blocks(
        self, repo_with_remote, monkeypatch
    ):
        repo, remote = repo_with_remote
        _write_verify(repo, [_py("unit", "raise SystemExit(1)")])
        (repo / "scratch.txt").write_text("new\n")
        code = _run_main(
            _create_argv(repo),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener([]),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_VERIFY_FAILED
        assert not _remote_has_branch(remote)

    def test_sha256_length_head_is_accepted(self, tmp_path, monkeypatch):
        sha64 = "c" * 64

        class _Probe:
            returncode = 0
            stdout = sha64 + "\n"

        monkeypatch.setattr("subprocess.run", lambda *a, **k: _Probe())
        assert verb._checkout_head_sha(tmp_path) == sha64

    @pytest.mark.parametrize("bad", ["abc123", "c" * 41, "C" * 40, ""])
    def test_malformed_head_is_unreadable(self, tmp_path, monkeypatch, bad):
        class _Probe:
            returncode = 0
            stdout = bad + "\n"

        monkeypatch.setattr("subprocess.run", lambda *a, **k: _Probe())
        assert verb._checkout_head_sha(tmp_path) is None


class TestRunVerificationWithoutBody:
    def test_pass_returns_section_alone(self, tmp_path):
        _write_verify(tmp_path, [_py("unit", "print('ok')")])
        out = verb._run_verification(tmp_path, body=None, skip=False)
        assert out is not None and out.startswith("## Verification") and "PASS" in out

    def test_skip_returns_skip_notice(self, tmp_path):
        _write_verify(tmp_path, [_py("unit", "pass")])
        out = verb._run_verification(tmp_path, body=None, skip=True)
        assert out is not None and "SKIPPED" in out

    def test_fail_raises(self, tmp_path):
        _write_verify(tmp_path, [_py("unit", "raise SystemExit(1)")])
        with pytest.raises(VerificationFailedError):
            verb._run_verification(tmp_path, body=None, skip=False)

    def test_absent_config_stays_none(self, tmp_path):
        assert verb._run_verification(tmp_path, body=None, skip=False) is None


class TestChildEnvironment:
    def test_allowlist_keeps_basics_and_drops_credentials(self):
        source = {
            "PATH": "/bin", "HOME": "/h", "LANG": "C", "LC_ALL": "C", "TMPDIR": "/t",
            "FORGEJO_TOKEN": "secret", "AWS_SECRET_ACCESS_KEY": "secret", "GH_TOKEN": "secret",
        }
        assert build_child_env(source) == {
            "PATH": "/bin", "HOME": "/h", "LANG": "C", "LC_ALL": "C", "TMPDIR": "/t",
        }

    def test_passthrough_adds_only_the_named_variables(self):
        source = {"PATH": "/bin", "NPM_CONFIG_REGISTRY": "r", "OTHER_TOKEN": "secret"}
        env = build_child_env(source, ["NPM_CONFIG_REGISTRY"])
        assert env == {"PATH": "/bin", "NPM_CONFIG_REGISTRY": "r"}

    def test_child_does_not_inherit_credential_shaped_variables(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LOADOUT_TEST_SECRET_TOKEN", "hunter2")
        monkeypatch.setenv("LOADOUT_TEST_PASSED", "visible")
        code = (
            "import os; print(os.environ.get('LOADOUT_TEST_SECRET_TOKEN', 'absent'));"
            "print(os.environ.get('LOADOUT_TEST_PASSED', 'absent'))"
        )
        entry = VerifyEntry("env", (PY, "-c", code), 30, env_passthrough=("LOADOUT_TEST_PASSED",))
        (result,) = run_verifications((entry,), tmp_path)
        assert result.stdout_tail.splitlines() == ["absent", "visible"]

    def test_passthrough_config_is_loaded(self, tmp_path):
        _write_verify(
            tmp_path,
            [{"name": "x", "argv": ["a"], "env_passthrough": ["FOO", "BAR_1"]}],
        )
        (entry,) = load_verify_entries(tmp_path)
        assert entry.env_passthrough == ("FOO", "BAR_1")

    @pytest.mark.parametrize("bad", ["FOO", ["not a name"], ["1BAD"], [3], ["A=B"]])
    def test_malformed_passthrough_raises(self, tmp_path, bad):
        _write_verify(tmp_path, [{"name": "x", "argv": ["a"], "env_passthrough": bad}])
        with pytest.raises(InvalidVerifyConfigError):
            load_verify_entries(tmp_path)

    def test_cache_env_is_loaded(self, tmp_path):
        _write_verify(tmp_path, [{"name": "x", "argv": ["a"], "cache_env": ["GOCACHE"]}])
        (entry,) = load_verify_entries(tmp_path)
        assert entry.cache_env == ("GOCACHE",)

    @pytest.mark.parametrize(
        ("bad", "shown"),
        [
            ("GOCACHE", "'GOCACHE'"),
            (["/p/go"], "'/p/go'"),
            (["gocache"], "'gocache'"),
            (["A=B"], "'A=B'"),
            (["TMPDIR"], "'TMPDIR'"),
            (["PATH"], "'PATH'"),
            (["HOME"], "'HOME'"),
            (["LD_PRELOAD"], "'LD_PRELOAD'"),
        ],
    )
    def test_malformed_cache_env_names_the_key_and_value(self, tmp_path, bad, shown):
        _write_verify(tmp_path, [{"name": "x", "argv": ["a"], "cache_env": bad}])
        with pytest.raises(InvalidVerifyConfigError, match=r"push\.verify\[0\]\.cache_env") as caught:
            load_verify_entries(tmp_path)
        assert shown in str(caught.value)

    @pytest.mark.parametrize("bad", [["A=B"], ["PATH"]])
    def test_a_check_block_refuses_the_same_cache_env_values(self, bad):
        with pytest.raises(ChecksBlockError, match=r"lint\.x\.cache_env"):
            parse_checks_block({"x": {"argv": ["a"], "cache_env": bad}}, "lint")


class TestArgvRedaction:
    def test_failure_message_shows_executable_not_arguments(self, tmp_path):
        entry = VerifyEntry(
            "deploy", (PY, "-c", "import sys; sys.exit(1)  # --token=hunter2"), 30
        )
        with pytest.raises(VerificationFailedError) as info:
            run_verifications((entry,), tmp_path)
        message = str(info.value)
        assert "hunter2" not in message
        assert PY in message and "argument(s) not shown" in message

    def test_describe_command_handles_bare_executable_and_empty(self):
        assert describe_command(("make",)) == "'make'"
        assert describe_command(()) == "''"
        assert describe_command(("make", "a", "b")) == "'make' (+2 argument(s) not shown)"


class TestSectionReplacedInPlace:
    def _section(self, name, ok=True):
        code = "print('ok')" if ok else "raise SystemExit(1)"
        entry = VerifyEntry(name, (PY, "-c", code), 30)
        try:
            return render_verification_section(run_verifications((entry,), Path(".")))
        except VerificationFailedError as exc:
            return render_verification_section(exc.results)

    def test_append_section_replaces_an_existing_block(self):
        first = self._section("first")
        second = self._section("second")
        body = append_section("intro\n", first)
        updated = append_section(body, second)
        assert updated.count("## Verification") == 1
        assert "second" in updated and "first" not in updated
        assert updated.startswith("intro\n")

    def test_text_after_the_block_is_preserved(self):
        body = append_section("intro\n", self._section("first")) + "\nTask: x\n"
        updated = append_section(body, self._section("second"))
        assert updated.endswith("\nTask: x\n") and updated.count("## Verification") == 1

    def test_append_to_existing_replaces_the_old_block(self):
        current = append_section("existing body\n", self._section("old"))
        merged = append_to_existing(current, self._section("new"), separator="\n\n")
        assert merged.count("## Verification") == 1
        assert "new" in merged and "old" not in merged
        assert merged.startswith("existing body")

    def test_append_to_existing_without_a_block_just_appends(self):
        assert append_to_existing("a", "b", separator="\n\n") == "a\n\nb"
        assert append_to_existing("", "b", separator="\n\n") == "b"

    def test_append_to_existing_keeps_other_added_text(self):
        current = append_section("existing\n", self._section("old"))
        addition = "follow-up note\n\n" + self._section("new")
        merged = append_to_existing(current, addition, separator="\n\n")
        assert merged.count("## Verification") == 1
        assert "follow-up note" in merged and "new" in merged and "old" not in merged

    def test_captured_output_cannot_forge_the_end_marker(self):
        code = f"print({SECTION_END_MARKER!r})"
        entry = VerifyEntry("forge", (PY, "-c", code), 30)
        section = render_verification_section(run_verifications((entry,), Path(".")))
        assert section.count(SECTION_END_MARKER) == 1
        assert append_section("x\n", section).count("## Verification") == 1

    @pytest.mark.parametrize("marker", [SECTION_BEGIN_MARKER, SECTION_END_MARKER])
    def test_check_name_containing_a_marker_renders_inertly(self, marker):
        result = VerifyResult(
            name=f"evil {marker}\n## Verification\nx", argv=("a",), exit_code=0,
            timed_out=False, timeout_seconds=1, stdout_tail="", stderr_tail="",
        )
        section = render_verification_section((result,))
        assert section.count(SECTION_BEGIN_MARKER) == 1
        assert section.count(SECTION_END_MARKER) == 1
        heading_lines = [ln for ln in section.splitlines() if ln.startswith("## Verification")]
        assert len(heading_lines) == 1
        body = append_section("intro\n", section)
        again = append_section(body, render_verification_section((result,)))
        assert again.count(SECTION_BEGIN_MARKER) == 1 and again.count(SECTION_END_MARKER) == 1

    @pytest.mark.parametrize("marker", [SECTION_BEGIN_MARKER, SECTION_END_MARKER])
    def test_marker_in_status_and_skipped_names_renders_inertly(self, marker):
        failed = VerifyResult(
            name="n", argv=("a",), exit_code=None, timed_out=False, timeout_seconds=1,
            stdout_tail="", stderr_tail="", start_error=f"boom {marker}",
        )
        skipped = render_skipped_section((VerifyEntry(f"s {marker}", ("a",), 1),))
        for section in (render_verification_section((failed,)), skipped):
            assert section.count(SECTION_BEGIN_MARKER) == 1
            assert section.count(SECTION_END_MARKER) == 1

    def test_reassembled_marker_in_output_stays_inert(self):
        nested = "<!-- clagentic-loadout:verification:<!-- x -->end -->"
        result = VerifyResult(
            name="n", argv=("a",), exit_code=1, timed_out=False, timeout_seconds=1,
            stdout_tail=nested, stderr_tail="",
        )
        section = render_verification_section((result,))
        assert section.count(SECTION_END_MARKER) == 1

    def test_two_updates_leave_exactly_one_block(self):
        evil = VerifyResult(
            name=f"x {SECTION_END_MARKER}", argv=("a",), exit_code=0, timed_out=False,
            timeout_seconds=1, stdout_tail=SECTION_BEGIN_MARKER, stderr_tail="",
        )
        body = "intro\n"
        for _ in range(2):
            body = append_section(body, render_verification_section((evil,)))
        assert body.count(SECTION_BEGIN_MARKER) == 1
        assert body.count(SECTION_END_MARKER) == 1
        assert body.startswith("intro\n")

    def test_second_update_pr_replaces_the_recorded_verification(
        self, repo_with_remote, monkeypatch
    ):
        repo, _remote = repo_with_remote
        _commit_ahead(repo)
        _write_verify(repo, [_py("unit", "print('fine')")])
        prior = append_section("existing body\n", self._section("stale-check", ok=False))
        sent: list = []

        def opener(req, timeout=15):
            if req.get_method() == "GET":
                return _json_resp(200, {"body": prior, "head": {"sha": _head(repo)}})
            sent.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(200, {})

        code = _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--title", "feat: new title",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=opener,
            monkeypatch=monkeypatch,
        )
        assert code == verb.EXIT_OK
        body = sent[0]["body"]
        assert body.count("## Verification") == 1
        assert "stale-check" not in body and "unit" in body and "PASS" in body
        assert body.startswith("existing body")


_REUSE_REPO = "some-owner/some-repo"
_REUSE_NAMES = ("unit", "lint")

#: What a stored record may differ in from the one a run would write. `ok`
#: matches every declared check; every other row must make the checks run.
_RECORD_SHAPES = {
    "ok": {},
    "failed": {"exit": 1},
    "other_repo": {"repo": "other-owner/other-repo"},
    "other_head": {"head": "b" * 40},
    "wrong_tree": {"tree": "c" * 40},
    "missing_entry": {"names": ("unit",)},
}


def _git_out(repo, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _counting_entries(marker) -> list:
    return [
        _py(name, f"open({str(marker)!r}, 'a').write('x')") for name in _REUSE_NAMES
    ]


def _runs(marker) -> int:
    return len(marker.read_text()) if marker.exists() else 0


def _emit_shape(repo, shape: str) -> None:
    """Leave records through the real emit path, shaped by `_RECORD_SHAPES`."""
    spec = _RECORD_SHAPES[shape]
    head = _head(repo)
    for name in spec.get("names", _REUSE_NAMES):
        emit_record(
            gate=gate_name(KIND_PUSH_VERIFY, name),
            head_sha=spec.get("head", head),
            tool="loadout-push",
            exit=spec.get("exit", 0),
            started=utc_timestamp(),
            finished=utc_timestamp(),
            tree_sha=spec.get("tree", _git_out(repo, "rev-parse", f"{head}^{{tree}}")),
            repo=spec.get("repo", _REUSE_REPO),
        )


def _push_branch(repo, remote) -> None:
    subprocess.run(
        ["git", "push", str(remote), "feature:feature"],
        cwd=repo, check=True, capture_output=True,
    )


def _dirty(repo, remote) -> None:
    (repo / "scratch.txt").write_text("new\n")


def _commit_after_push(repo, remote) -> None:
    (repo / "later.txt").write_text("later\n")
    subprocess.run(["git", "add", "later.txt"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: later work"], cwd=repo, check=True, capture_output=True
    )


def _pushed_then_dirty(repo, remote) -> None:
    _push_branch(repo, remote)
    _dirty(repo, remote)


def _pushed_then_committed(repo, remote) -> None:
    _push_branch(repo, remote)
    _commit_after_push(repo, remote)


def _tracked_then_dirty(repo, remote) -> None:
    _track_upstream_at_head(repo)
    _dirty(repo, remote)


def _tracked_then_hidden_submodule_change(repo, remote) -> None:
    _add_submodule(repo, repo.parent / "inner")
    _track_upstream_at_head(repo)
    _edit_submodule("submodule.sub.ignore")(repo)


def _tracked_then_committed(repo, remote) -> None:
    _commit_ahead(repo)


def _nothing(repo, remote) -> None:
    return None


def _tracked(repo, remote) -> None:
    _track_upstream_at_head(repo)


class TestReuseOfPassedRecords:
    """A passed record for every declared check at the exact head, in the same
    repository, stands in for a new run on the create path (the branch is
    already on the remote) and on a body-only `--update-pr`. Anything less runs
    the checks as before."""

    @pytest.fixture(autouse=True)
    def _readback_from_the_bare_remote(self, repo_with_remote, monkeypatch):
        _repo, remote = repo_with_remote

        def read(remote_name, branch, project_root, token=None, **_ignored):
            listed = subprocess.run(
                ["git", "ls-remote", str(remote), f"refs/heads/{branch}"],
                capture_output=True, text=True, check=True,
            ).stdout.split()
            if not listed:
                from clagentic_loadout.push.remote_readback import RemoteReadbackError

                raise RemoteReadbackError("the branch is not on the remote")
            return RemoteReadback(
                remote_head_sha=listed[0], remote=remote_name, ref=f"refs/heads/{branch}"
            )

        monkeypatch.setattr(verb, "read_remote_head", read)

    @staticmethod
    def _create(repo, monkeypatch, sent, *extra):
        return _run_main(
            _create_argv(repo, *extra),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener(sent),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )

    @staticmethod
    def _update(repo, monkeypatch, sent, *extra):
        head = _head(repo)

        def opener(req, timeout=15):
            if req.get_method() == "GET":
                return _json_resp(200, {"body": "existing body", "head": {"sha": head}})
            sent.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(200, {})

        return _run_main(
            [
                "--repo-path", str(repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--body-stdin", "--replace-body", *extra,
            ],
            token_provider=_RecordingTokenProvider(),
            opener=opener,
            stdin_text=json.dumps({"body": "new body"}),
            monkeypatch=monkeypatch,
        )

    @staticmethod
    def _result(capsys) -> dict:
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    @pytest.mark.parametrize(
        ("shape", "setup", "extra", "runs", "verification"),
        [
            ("ok", _push_branch, (), 0, "reused"),
            ("failed", _push_branch, (), 1, None),
            ("other_repo", _push_branch, (), 1, None),
            ("other_head", _push_branch, (), 1, None),
            ("wrong_tree", _push_branch, (), 1, None),
            ("missing_entry", _push_branch, (), 1, None),
            ("ok", _pushed_then_dirty, (), 1, None),
            ("ok", _nothing, (), 1, None),
            ("ok", _pushed_then_committed, (), 1, None),
            ("ok", _push_branch, ("--skip-verify",), 0, None),
        ],
        ids=[
            "reused", "failed-record", "other-repo", "other-head", "other-tree",
            "missing-entry", "dirty-tree", "not-pushed", "remote-behind", "skip-verify",
        ],
    )
    def test_create_path(
        self, repo_with_remote, monkeypatch, capsys, shape, setup, extra, runs, verification
    ):
        repo, remote = repo_with_remote
        marker = repo.parent / "reuse-runs"
        _write_verify(repo, _counting_entries(marker))
        setup(repo, remote)
        _emit_shape(repo, shape)
        stored_before = {
            r.id for r in records_at_head(records_root(), _head(repo)).records
        }
        sent: list = []

        assert self._create(repo, monkeypatch, sent, *extra) == verb.EXIT_OK

        assert _runs(marker) == runs * len(_REUSE_NAMES)
        envelope = self._result(capsys)
        assert envelope.get("verification") == verification
        if verification == "reused":
            assert sorted(envelope["reused_records"]) == sorted(stored_before)
            assert "verdict_records" not in envelope
            for record_id in stored_before:
                assert record_id in sent[0]["body"]
            assert {
                r.id for r in records_at_head(records_root(), _head(repo)).records
            } == stored_before
        else:
            assert "reused_records" not in envelope
        if "--skip-verify" in extra:
            assert "**SKIPPED** via --skip-verify" in sent[0]["body"]

    @pytest.mark.parametrize(
        ("shape", "setup", "extra", "runs", "verification"),
        [
            ("ok", _tracked, (), 0, "reused"),
            ("failed", _tracked, (), 1, "ran"),
            ("other_repo", _tracked, (), 1, "ran"),
            ("other_head", _tracked, (), 1, "ran"),
            ("wrong_tree", _tracked, (), 1, "ran"),
            ("missing_entry", _tracked, (), 1, "ran"),
            ("ok", _tracked_then_dirty, (), 0, "skipped_dirty_tree"),
            ("ok", _tracked_then_hidden_submodule_change, (), 0, "skipped_dirty_tree"),
            ("ok", _tracked_then_committed, (), 1, "ran"),
            ("ok", _nothing, (), 1, "ran"),
            ("ok", _tracked, ("--skip-verify",), 0, "skipped_flag"),
        ],
        ids=[
            "reused", "failed-record", "other-repo", "other-head", "other-tree",
            "missing-entry", "dirty-tree", "hidden-submodule-change", "commits-ahead", "no-upstream", "skip-verify",
        ],
    )
    def test_update_pr_path(
        self, repo_with_remote, monkeypatch, capsys, shape, setup, extra, runs, verification
    ):
        repo, remote = repo_with_remote
        marker = repo.parent / "reuse-runs"
        _write_verify(repo, _counting_entries(marker))
        setup(repo, remote)
        _emit_shape(repo, shape)
        stored_before = {
            r.id for r in records_at_head(records_root(), _head(repo)).records
        }
        sent: list = []

        assert self._update(repo, monkeypatch, sent, *extra) == verb.EXIT_OK

        assert _runs(marker) == runs * len(_REUSE_NAMES)
        result = self._result(capsys)
        assert result["verification"] == verification
        if verification == "reused":
            assert sorted(result["reused_records"]) == sorted(stored_before)
            assert result["verification_sha"] == _head(repo)
            assert "verdict_records" not in result
            assert f"Tested commit: {_head(repo)}" in sent[0]["body"]
            for record_id in stored_before:
                assert record_id in sent[0]["body"]
        else:
            assert "reused_records" not in result

    def test_records_a_real_push_wrote_are_the_ones_reused(
        self, repo_with_remote, monkeypatch, capsys
    ):
        repo, _remote = repo_with_remote
        marker = repo.parent / "reuse-runs"
        _write_verify(repo, _counting_entries(marker))
        sent: list = []

        assert self._create(repo, monkeypatch, sent) == verb.EXIT_OK
        written = sorted(self._result(capsys)["verdict_records"])
        assert _runs(marker) == len(_REUSE_NAMES)

        assert self._create(repo, monkeypatch, sent) == verb.EXIT_OK
        assert sorted(self._result(capsys)["reused_records"]) == written

        _track_upstream_at_head(repo)
        assert self._update(repo, monkeypatch, sent) == verb.EXIT_OK
        assert sorted(self._result(capsys)["reused_records"]) == written
        assert _runs(marker) == len(_REUSE_NAMES)


#: A `clagentic-loadout` that records the detached run a real one would: a run
#: directory in the test store with a live process, the run id printed as JSON, and
#: one line per start in a log beside the store. It refuses a start without the two
#: flags the push must add.
_STAND_IN_TEST_VERB = """#!{python}
import json, os, pathlib, subprocess, sys, time

root = pathlib.Path(os.environ["CLAGENTIC_LOADOUT_TEST_REPORTS_DIR"])
if "--detach" not in sys.argv or "--expect-head" not in sys.argv:
    print("stand-in: a detached start needs --detach and --expect-head", file=sys.stderr)
    sys.exit(1)
# One start only: record this process and never finish it.
hang = root.parent / "stand-in-hang"
if hang.exists():
    hang.unlink()
    (root.parent / "stand-in-hung").write_text(str(os.getpid()))
    time.sleep(60)
    sys.exit(1)
# Widens the start so concurrent callers overlap.
if (root.parent / "stand-in-delay").exists():
    time.sleep(1.5)
(root.parent / "stand-in-env.json").write_text(json.dumps({
    name: os.environ[name] for name in (
        "CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE", "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS", "LOADOUT_UNRELATED_VARIABLE",
    ) if name in os.environ
}))
run_pid = os.getppid()
# A run that outlives the push, keeping every descriptor it was handed.
if (root.parent / "stand-in-supervisor").exists():
    null = subprocess.DEVNULL
    run_pid = subprocess.Popen(
        ["sleep", "60"], close_fds=False, start_new_session=True,
        stdin=null, stdout=null, stderr=null,
    ).pid
log = root.parent / "stand-in-starts.log"
starts = log.read_text().splitlines() if log.exists() else []
with log.open("a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
run_id = "20260101T0000%02dZ-1" % len(starts)
run_dir = root / run_id
run_dir.mkdir(parents=True)
(run_dir / "provenance.json").write_text(json.dumps({
    "repo": {"path": str(pathlib.Path.cwd().resolve()), "name": "repo"},
    "head_sha": sys.argv[sys.argv.index("--expect-head") + 1],
    "dirty": False,
    "process": {"pid": run_pid},
}))
print(json.dumps({"run_id": run_id, "state": "running"}))
"""

#: One caller of the detached check in a process of its own: it prints the run id it
#: was told is pending.
_CALLER = """
import sys
from pathlib import Path
from clagentic_loadout.push import detached_verify
from clagentic_loadout.push.verify_config import load_verify_entries

repo, name, head, tree = sys.argv[1:]
(entry,) = load_verify_entries(Path(repo))
ctx = detached_verify.DetachedContext(
    project_root=Path(repo), repo=name, head_sha=head, tree_sha=tree, clean=True
)
try:
    detached_verify.resolve_entry(entry, ctx)
except detached_verify.DetachedVerifyPendingError as exc:
    print(exc.items[0]["run_id"])
"""

_PASSED_RUN = {
    "schema": 1,
    "state": "complete",
    "problem": "",
    "mode": "full",
    "tier": None,
    "command": ["pytest"],
    "counts": {"collected": 3, "passed": 3, "failed": 0, "skipped": 0},
    "command_exit_code": 0,
    # Far longer than the entry's timeout_seconds: queue time is not counted.
    "waited_seconds": 9999,
    "started_at": "2026-01-01T00:00:00+00:00",
    "finished_at": "2026-01-01T03:00:00+00:00",
}


def _end_run(reports, run_id, **changes) -> None:
    (reports / run_id / "result.json").write_text(
        json.dumps({**_PASSED_RUN, "run_id": run_id, **changes})
    )


def _amend_provenance(reports, run_id, **changes) -> None:
    path = reports / run_id / "provenance.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def _end(**changes):
    return lambda reports, run_id, test: _end_run(reports, run_id, **changes)


def _ended_with_provenance(**changes):
    def change(reports, run_id, test):
        _end_run(reports, run_id)
        _amend_provenance(reports, run_id, **changes)

    return change


def _died(reports, run_id, test) -> None:
    _amend_provenance(reports, run_id, process={"pid": 2**31 - 2})


def _ended_then_committed(reports, run_id, test) -> None:
    _end_run(reports, run_id)
    _commit_after_push(test.repo, test.remote)


def _ended_then_another_entry(reports, run_id, test) -> None:
    _end_run(reports, run_id)
    test._declare(argv=["clagentic-loadout", "test", "run", "tier", "other"])


_F, _P, _OK = verb.EXIT_VERIFY_FAILED, verb.EXIT_VERIFY_PENDING, verb.EXIT_OK

#: How the recorded run stands (or what changed) when the second call reads it:
#: (how it is changed, exit of the call, text the result carries, whether the pointer
#: is kept, the exits of the verdict records a call leaves at the head, number of runs
#: started in all, the exit of a third call or None). A measured failure leaves its
#: failing record on the update path only, as an in-call failure does; a run that
#: measured nothing leaves none.
_SECOND_CALL = {
    "passed": (_end(), _OK, "", True, [0], 1, None),
    "queued-or-running": (lambda reports, run_id, test: None, _P, "queued or running", True, [], 1, None),
    "failed": (_end(counts={"failed": 2}), _F, "2 test(s) failed", False, [70], 1, None),
    "command-failed": (_end(command_exit_code=70), _F, "command exited 70", False, [70], 1, None),
    "stopped": (_end(state="stopped", problem="stopped by request"), _F, "is stopped", False, [], 1, None),
    "interrupted": (_died, _F, "is interrupted", False, [], 1, None),
    "timed-out": (_end(state="timed_out"), _F, "is timed_out", False, [], 1, None),
    "not-started": (_end(state="not_started"), _F, "is not_started", False, [], 1, None),
    "unrunnable": (_end(state="unrunnable"), _F, "is unrunnable", False, [], 1, None),
    "other-head": (_ended_with_provenance(head_sha="d" * 40), _F, "recorded at head", False, [], 1, None),
    "dirty-tree": (_ended_with_provenance(dirty=True), _F, "not taken on a clean tree", False, [], 1, None),
    "other-checkout": (_ended_with_provenance(repo={"path": "/elsewhere"}), _F, "not this checkout", False, [], 1, None),
    "other-mode": (_end(mode="impacted"), _F, "recorded mode is 'impacted'", False, [], 1, None),
    "retired-then-fresh": (_end(state="stopped"), _F, "is stopped", False, [], 2, _P),
    "changed-head": (_ended_then_committed, _P, "started", True, [], 2, None),
    "changed-entry": (_ended_then_another_entry, _P, "started", True, [], 2, None),
}

#: `detached_recorded` is valid only on a `clagentic-loadout test run`, with neither
#: flag the push adds named in it; each refused value names the entry.
_DETACHED_CONFIG = {
    "valid": ({"argv": ["clagentic-loadout", "test", "run", "full"], "detached_recorded": True}, None),
    "valid-path-form": ({"argv": ["/opt/bin/clagentic-loadout", "test", "run", "full"], "detached_recorded": True}, None),
    "false-is-default": ({"argv": ["make", "test"], "detached_recorded": False}, None),
    "not-a-test-run": ({"argv": ["make", "test"], "detached_recorded": True}, "only valid for an entry"),
    "other-test-verb": ({"argv": ["clagentic-loadout", "test", "report", "latest"], "detached_recorded": True}, "only valid for an entry"),
    "not-a-bool": ({"argv": ["clagentic-loadout", "test", "run", "full"], "detached_recorded": "yes"}, "must be true or false"),
    "names-detach": ({"argv": ["clagentic-loadout", "test", "run", "full", "--detach"], "detached_recorded": True}, "must not name --detach"),
    "names-expect-head": ({"argv": ["clagentic-loadout", "test", "run", "full", "--expect-head=abc1234"], "detached_recorded": True}, "must not name --expect-head"),
}


@pytest.mark.parametrize("name", list(_DETACHED_CONFIG))
def test_detached_recorded_config(tmp_path, name):
    fields, refusal = _DETACHED_CONFIG[name]
    _write_verify(tmp_path, [{"name": "full", **fields}])
    if refusal is None:
        (entry,) = load_verify_entries(tmp_path)
        assert entry.detached_recorded is bool(fields["detached_recorded"])
    else:
        with pytest.raises(InvalidVerifyConfigError, match="full") as raised:
            load_verify_entries(tmp_path)
        assert refusal in str(raised.value)


def _dirty_checkout(test, monkeypatch) -> None:
    (test.repo / "scratch.txt").write_text("new\n")


def _reports_in_checkout(test, monkeypatch) -> None:
    monkeypatch.setenv(test_store.REPORTS_DIR_ENV_VAR, str(test.repo / "reports"))


def _lock_held_elsewhere(test, monkeypatch) -> None:
    lock = test._lock_file()
    lock.parent.mkdir(parents=True)
    # Kept on the test so the lock lasts through the call: a second open file
    # description conflicts even inside one process.
    test.held = lock.open("w")
    fcntl.flock(test.held, fcntl.LOCK_EX)
    monkeypatch.setattr(detached_verify, "LOCK_WAIT_SECONDS", 0.3)


def _lock_is_a_symlink(test, monkeypatch) -> None:
    lock = test._lock_file()
    lock.parent.mkdir(parents=True)
    lock.symlink_to(test.repo.parent / "elsewhere")


#: What the pushing process has set of the variables that place a detached run.
_PLACEMENT_ENV = {
    "all-set": {
        "CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE": "true",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
    },
    "none-set": {},
}


#: What makes a first call start no run: (the setup, text the refusal carries).
_REFUSED_FIRST_CALL = {
    "dirty-checkout": (_dirty_checkout, "uncommitted changes"),
    "reports-root-in-checkout": (_reports_in_checkout, "test reports"),
    "lock-held": (_lock_held_elsewhere, "waited 0.3 seconds for the lock"),
    "lock-is-a-symlink": (_lock_is_a_symlink, "cannot open the lock file"),
}


class TestDetachedRecorded:
    """An entry declared `detached_recorded` starts a recorded test run on the first
    call and ends pending, then reads the run on a later call, through the real
    `loadout-push` entry on both the create and the `--update-pr` path."""

    @pytest.fixture(autouse=True)
    def _setup(self, repo_with_remote, monkeypatch, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "clagentic-loadout"
        stand_in.write_text(_STAND_IN_TEST_VERB.replace("{python}", sys.executable))
        stand_in.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        self.reports = tmp_path / "test-reports"
        monkeypatch.setenv(test_store.REPORTS_DIR_ENV_VAR, str(self.reports))
        self.repo, remote = repo_with_remote

        def read(remote_name, branch, project_root, token=None, **_ignored):
            listed = subprocess.run(
                ["git", "ls-remote", str(remote), f"refs/heads/{branch}"],
                capture_output=True, text=True, check=True,
            ).stdout.split()
            return RemoteReadback(
                remote_head_sha=listed[0], remote=remote_name, ref=f"refs/heads/{branch}"
            )

        monkeypatch.setattr(verb, "read_remote_head", read)
        self.remote = remote

    def _declare(self, *extra_entries, argv=None) -> None:
        _write_verify(
            self.repo,
            [
                {
                    "name": "full",
                    "argv": argv or ["clagentic-loadout", "test", "run", "full"],
                    "timeout_seconds": 1,
                    "detached_recorded": True,
                    "env_passthrough": [test_store.REPORTS_DIR_ENV_VAR],
                },
                *extra_entries,
            ],
        )

    def _call(self, kind, monkeypatch, sent):
        if kind == "create":
            return _run_main(
                _create_argv(self.repo),
                token_provider=_RecordingTokenProvider(),
                opener=_capturing_create_opener(sent),
                stdin_text=json.dumps({"body": "some body"}),
                monkeypatch=monkeypatch,
            )
        head = _head(self.repo)

        def opener(req, timeout=15):
            if req.get_method() == "GET":
                return _json_resp(200, {"body": "existing body", "head": {"sha": head}})
            sent.append(json.loads(req.data.decode("utf-8")))
            return _json_resp(200, {})

        _track_upstream_at_head(self.repo)
        return _run_main(
            [
                "--repo-path", str(self.repo), "--platform", "forgejo",
                "--update-pr", "--pr", "42", "--body-stdin", "--replace-body",
            ],
            token_provider=_RecordingTokenProvider(),
            opener=opener,
            stdin_text=json.dumps({"body": "new body"}),
            monkeypatch=monkeypatch,
        )

    def _starts(self) -> list[list[str]]:
        log = self.reports.parent / "stand-in-starts.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def _pointers(self) -> list[Path]:
        head_dir = detached_verify.pointer_root() / _head(self.repo)
        return sorted(head_dir.glob("*.json")) if head_dir.is_dir() else []

    @staticmethod
    def _envelope(capsys) -> tuple[dict, str]:
        err = capsys.readouterr().err
        lines = [line for line in err.splitlines() if line.startswith("{")]
        return json.loads(lines[-1]), err

    @pytest.mark.parametrize("kind", ["create", "update"])
    def test_first_call_starts_one_run_and_pushes_nothing(self, monkeypatch, capsys, kind):
        self._declare()
        sent: list = []

        assert self._call(kind, monkeypatch, sent) == verb.EXIT_VERIFY_PENDING == 40

        (argv,) = self._starts()
        assert argv == ["test", "run", "full", "--detach", "--expect-head", _head(self.repo)]
        envelope, err = self._envelope(capsys)
        assert envelope["result"] == "pending" and envelope["head_sha"] == _head(self.repo)
        (check,) = envelope["checks"]
        assert check["entry"] == "full" and check["run_id"] in err
        assert sent == [] and not _remote_has_branch(self.remote)
        (pointer,) = self._pointers()
        assert json.loads(pointer.read_text())["run_id"] == check["run_id"]
        assert self.repo not in pointer.parents

    @pytest.mark.parametrize("kind", ["create", "update"])
    @pytest.mark.parametrize("scenario", list(_SECOND_CALL))
    def test_second_call_reads_the_recorded_run(self, monkeypatch, capsys, kind, scenario):
        change, code, text, keeps_pointer, exits, starts, then = _SECOND_CALL[scenario]
        self._declare()
        assert self._call(kind, monkeypatch, []) == verb.EXIT_VERIFY_PENDING
        (run_dir,) = self.reports.iterdir()
        change(self.reports, run_dir.name, self)
        capsys.readouterr()
        sent: list = []

        assert self._call(kind, monkeypatch, sent) == code

        err = capsys.readouterr().err
        assert text in err
        if then is not None:
            assert self._call(kind, monkeypatch, []) == then
        assert len(self._starts()) == starts
        assert bool(self._pointers()) is keeps_pointer or then is not None
        records = records_at_head(records_root(), _head(self.repo)).records
        written = exits if (kind == "update" or code == _OK) else []
        assert [(r.gate, r.exit) for r in records] == [("push.verify:full", e) for e in written]
        if code == _OK:
            assert f"recorded run {run_dir.name} (detached) passed" in sent[0]["body"]
        else:
            assert sent == []
            if starts == 1:
                assert run_dir.name in err
        if code == _F:
            assert "Nothing was pushed" in err or "failed" in err
            if kind == "create":
                assert not _remote_has_branch(self.remote)

    def test_each_checkout_has_its_own_pointer(self, monkeypatch, tmp_path):
        self._declare()
        assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING
        other = tmp_path / "other-checkout"
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", "other", str(other)],
            cwd=self.repo, check=True, capture_output=True,
        )
        shutil.copytree(self.repo / ".clagentic", other / ".clagentic")
        exclude = Path(_git_out(other, "rev-parse", "--git-path", "info/exclude"))
        exclude = exclude if exclude.is_absolute() else other / exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(".clagentic/\n")

        code = _run_main(
            _create_argv(other),
            token_provider=_RecordingTokenProvider(),
            opener=_capturing_create_opener([]),
            stdin_text=json.dumps({"body": "some body"}),
            monkeypatch=monkeypatch,
        )

        assert code == verb.EXIT_VERIFY_PENDING
        assert len(self._starts()) == 2 and len(self._pointers()) == 2

    def _lock_file(self) -> Path:
        (entry,) = load_verify_entries(self.repo)
        ctx = detached_verify.DetachedContext(
            project_root=self.repo, repo=_REUSE_REPO, head_sha=_head(self.repo),
            tree_sha=_git_out(self.repo, "rev-parse", "HEAD^{tree}"), clean=True,
        )
        return detached_verify.pointer_file(entry, ctx).with_suffix(".lock")

    def _caller(self, monkeypatch) -> subprocess.Popen:
        """A process of its own resolving the declared entry."""
        monkeypatch.setenv(detached_verify.ROOT_ENV_VAR, str(self.reports.parent / "pointers"))
        monkeypatch.setenv("PYTHONPATH", str(Path(detached_verify.__file__).parents[2]))
        tree = _git_out(self.repo, "rev-parse", "HEAD^{tree}")
        return subprocess.Popen(
            [sys.executable, "-c", _CALLER, str(self.repo), _REUSE_REPO, _head(self.repo), tree],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def test_concurrent_first_calls_start_one_run(self, monkeypatch):
        self._declare()
        (self.reports.parent / "stand-in-delay").touch()
        # The run's process is its own, so it stays alive whichever caller exits first.
        (self.reports.parent / "stand-in-supervisor").touch()

        try:
            callers = [self._caller(monkeypatch) for _ in range(2)]
            outputs = [caller.communicate(timeout=60) for caller in callers]

            assert len(self._starts()) == 1, outputs
            (run_dir,) = self.reports.iterdir()
            assert [out.strip() for out, _err in outputs] == [run_dir.name] * 2, outputs
        finally:
            for record in self.reports.glob("*/provenance.json"):
                os.kill(json.loads(record.read_text())["process"]["pid"], signal.SIGKILL)

    @pytest.mark.parametrize("name", list(_PLACEMENT_ENV))
    def test_a_started_run_gets_the_placement_variables_that_are_set(self, monkeypatch, name):
        for variable in _PLACEMENT_ENV["all-set"]:
            monkeypatch.delenv(variable, raising=False)
        for variable, value in _PLACEMENT_ENV[name].items():
            monkeypatch.setenv(variable, value)
        monkeypatch.setenv("LOADOUT_UNRELATED_VARIABLE", "kept-out")
        self._declare()

        assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING

        started = json.loads((self.reports.parent / "stand-in-env.json").read_text())
        assert started == _PLACEMENT_ENV[name]

    def test_a_holder_killed_before_its_pointer_does_not_block(self, monkeypatch):
        self._declare()
        (self.reports.parent / "stand-in-hang").touch()
        holder = self._caller(monkeypatch)
        hung = int(wait_for_file(self.reports.parent / "stand-in-hung"))
        try:
            # The start it made stays alive: only the holder dies.
            holder.kill()
            holder.wait(timeout=20)
            monkeypatch.setattr(detached_verify, "LOCK_WAIT_SECONDS", 5)

            assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING
            assert len(self._starts()) == 1 and len(self._pointers()) == 1
        finally:
            os.kill(hung, signal.SIGKILL)
            holder.communicate(timeout=20)

    def test_the_lock_is_free_while_the_run_goes_on(self, monkeypatch):
        self._declare()
        (self.reports.parent / "stand-in-supervisor").touch()

        assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING

        (run_dir,) = self.reports.iterdir()
        pid = json.loads((run_dir / "provenance.json").read_text())["process"]["pid"]
        try:
            with self._lock_file().open() as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not pid_is_gone(pid)
        finally:
            os.kill(pid, signal.SIGKILL)

    @pytest.mark.parametrize("name", list(_REFUSED_FIRST_CALL))
    def test_a_refused_first_call_starts_no_run(self, monkeypatch, capsys, name):
        setup, text = _REFUSED_FIRST_CALL[name]
        self._declare()
        setup(self, monkeypatch)

        assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_FAILED

        assert text in capsys.readouterr().err and self._starts() == []

    def test_a_passed_record_at_the_head_is_consulted_first(self, monkeypatch, capsys):
        self._declare()
        _track_upstream_at_head(self.repo)
        emit_record(
            gate=gate_name(KIND_PUSH_VERIFY, "full"), head_sha=_head(self.repo), tool="loadout-push",
            exit=0, started=utc_timestamp(), finished=utc_timestamp(),
            tree_sha=_git_out(self.repo, "rev-parse", "HEAD^{tree}"), repo=_REUSE_REPO,
        )

        assert self._call("update", monkeypatch, []) == verb.EXIT_OK
        assert self._starts() == []
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["verification"] == "reused"

    def test_a_mixed_list_starts_detached_first_and_runs_the_rest_once_it_passed(self, monkeypatch):
        marker = self.repo.parent / "in-call-runs"
        self._declare(_py("unit", f"open({str(marker)!r}, 'a').write('x')"))

        assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING
        assert _runs(marker) == 0
        _end_run(self.reports, "20260101T000000Z-1")
        sent: list = []

        assert self._call("create", monkeypatch, sent) == verb.EXIT_OK
        assert _runs(marker) == 1 and len(self._starts()) == 1
        assert "recorded run 20260101T000000Z-1" in sent[0]["body"]


#: A `clagentic-loadout` that is the real test verb.
_REAL_TEST_VERB = """#!{python}
import os, sys
os.execv(sys.executable, [sys.executable, "-m", "clagentic_loadout.repo_test.verb", *sys.argv[2:]])
"""

#: The test command of the real runs: says it started, waits to be released, passes.
#: Both markers are beside it, outside the checkout.
_HELD_RUNNER = """
import pathlib, sys, time
here = pathlib.Path(__file__).parent
(here / "started").write_text("1")
end = time.monotonic() + 60
while not (here / "release").exists() and time.monotonic() < end:
    time.sleep(0.05)
pathlib.Path(sys.argv[1]).write_text('<testsuite><testcase classname="a" name="t"/></testsuite>')
"""


def _edit_tracked(repo) -> None:
    (repo / "feature.txt").write_text("edited\n")


def _restore_tracked(repo) -> None:
    (repo / "feature.txt").write_text("work\n")


def _add_hidden_untracked(repo) -> None:
    _git_out(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "added.txt").write_text("new\n")


def _remove_hidden_untracked(repo) -> None:
    (repo / "added.txt").unlink()
    _git_out(repo, "config", "--unset", "status.showUntrackedFiles")


def _add_submodule(repo, origin) -> None:
    """Commit a submodule `sub` of a new repository at *origin* into *repo*."""
    origin.mkdir()
    _git_out(origin, "init", "-q")
    (origin / "inner.txt").write_text("inner\n")
    _git_out(origin, "add", "inner.txt")
    _git_out(origin, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "chore: inner")
    # Git refuses a local clone for a submodule unless asked, here for this one call.
    _git_out(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), "sub")
    _git_out(repo, "commit", "-q", "-m", "chore: add a submodule")


def _edit_submodule(setting):
    def change(repo) -> None:
        _git_out(repo, "config", setting, "all")
        (repo / "sub" / "inner.txt").write_text("edited\n")

    return change


def _restore_submodule(setting):
    def undo(repo) -> None:
        (repo / "sub" / "inner.txt").write_text("inner\n")
        _git_out(repo, "config", "--unset", setting)

    return undo


#: What changes in the checkout under a real recorded run, and is put back before the
#: second call: (when, the change, the undo, what the run's problem says or None for a
#: run that stays clean).
_CHANGED_UNDER_RUN = {
    "unchanged": ("queued", lambda repo: None, lambda repo: None, None),
    "tracked-edit-while-queued": (
        "queued", _edit_tracked, _restore_tracked,
        "uncommitted changes, seen after the locks were taken",
    ),
    "tracked-edit-while-running": (
        "running", _edit_tracked, _restore_tracked,
        "uncommitted changes, seen after the command ended",
    ),
    "untracked-file-added": (
        "running",
        lambda repo: (repo / "added.txt").write_text("new\n"),
        lambda repo: (repo / "added.txt").unlink(),
        "uncommitted changes, seen after the command ended",
    ),
    "untracked-file-hidden-by-the-repo-config": (
        "running", _add_hidden_untracked, _remove_hidden_untracked,
        "uncommitted changes, seen after the command ended",
    ),
    "submodule-edit-while-queued-ignored-by-the-submodule-setting": (
        "queued", _edit_submodule("submodule.sub.ignore"), _restore_submodule("submodule.sub.ignore"),
        "uncommitted changes, seen after the locks were taken",
    ),
    "submodule-edit-while-running-ignored-by-the-diff-setting": (
        "running", _edit_submodule("diff.ignoreSubmodules"), _restore_submodule("diff.ignoreSubmodules"),
        "uncommitted changes, seen after the command ended",
    ),
    "head-moved-by-a-commit": (
        "running",
        lambda repo: _git_out(repo, "commit", "-q", "--allow-empty", "-m", "chore: move"),
        lambda repo: _git_out(repo, "reset", "-q", "--soft", "HEAD~1"),
        "HEAD moved",
    ),
}


def _until_run(reports, run_id, condition) -> test_store.RunRecord:
    deadline = time.monotonic() + 60
    while True:
        run = test_store.load_run(reports, run_id, persist_interrupted=False)
        if condition(run):
            return run
        assert time.monotonic() < deadline, f"run {run_id} stayed at {run.result}"
        time.sleep(0.05)


@pytest.mark.usefixtures("processes_ended")
class TestDetachedRunOfAChangedCheckout(TestDetachedRecorded):
    """The same push entry over the real test verb: a checkout that changed while its
    run waited or ran is not accepted, even once it is put back."""

    # The inherited rows drive the stand-in and are run by the class above.
    test_first_call_starts_one_run_and_pushes_nothing = None
    test_second_call_reads_the_recorded_run = None
    test_each_checkout_has_its_own_pointer = None
    test_concurrent_first_calls_start_one_run = None
    test_a_started_run_gets_the_placement_variables_that_are_set = None
    test_a_holder_killed_before_its_pointer_does_not_block = None
    test_the_lock_is_free_while_the_run_goes_on = None
    test_a_refused_first_call_starts_no_run = None
    test_a_passed_record_at_the_head_is_consulted_first = None
    test_a_mixed_list_starts_detached_first_and_runs_the_rest_once_it_passed = None

    @pytest.mark.parametrize("name", list(_CHANGED_UNDER_RUN))
    def test_a_checkout_changed_under_its_run_is_not_accepted(
        self, monkeypatch, capsys, tmp_path, name
    ):
        when, change, undo, problem = _CHANGED_UNDER_RUN[name]
        if name.startswith("submodule-"):
            _add_submodule(self.repo, tmp_path / "inner")
        (tmp_path / "bin" / "clagentic-loadout").write_text(
            _REAL_TEST_VERB.replace("{python}", sys.executable)
        )
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "runner.py").write_text(_HELD_RUNNER)
        _write_verify(
            self.repo,
            [
                {
                    "name": "full",
                    "argv": ["clagentic-loadout", "test", "run", "full"],
                    "detached_recorded": True,
                    "env_passthrough": [
                        test_store.REPORTS_DIR_ENV_VAR, "PYTHONPATH", "LOADOUT_TEST_SANDBOX_CONFIG_ROOT",
                    ],
                }
            ],
        )
        (self.repo / ".clagentic" / "loadout" / "profile.yaml").write_text(
            profile_text(full=[sys.executable, str(outside / "runner.py"), "{junit}"])
        )
        monkeypatch.setenv(
            "PYTHONPATH",
            os.pathsep.join([os.environ["PYTHONPATH"], str(Path(detached_verify.__file__).parents[2])]),
        )
        held = test_locks.Held()
        if when == "queued":
            (outside / "release").write_text("1")
            test_locks.acquire_checkout(held, self.reports, self.repo.resolve(), None)
        try:
            assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING
            (run_dir,) = self.reports.iterdir()
            if when == "queued":
                _until_run(
                    self.reports, run_dir.name,
                    lambda run: run.result.get("phase") == test_store.PHASE_QUEUED,
                )
            else:
                wait_for_file(outside / "started")
            change(self.repo)
        finally:
            held.release()
            (outside / "release").write_text("1")
        run = _until_run(
            self.reports, run_dir.name, lambda run: run.state != test_store.STATE_RUNNING
        )
        undo(self.repo)
        capsys.readouterr()
        sent: list = []

        code = self._call("create", monkeypatch, sent)

        err = capsys.readouterr().err
        assert run.state == test_store.STATE_COMPLETE, run.result
        if problem is None:
            assert (run.dirty, run.result["problem"], code) == (False, None, verb.EXIT_OK), err
            assert sent and _remote_has_branch(self.remote)
            return
        assert code == verb.EXIT_VERIFY_FAILED, err
        assert "not taken on a clean tree" in err
        assert sent == [] and not _remote_has_branch(self.remote)
        assert run.dirty is True and problem in run.result["problem"]


#: A `files` entry against the run recorded for it: (the entry's arguments after
#: `files`, the files of the recorded command, exit of the second call).
_FILES_ENTRIES = {
    "dash-named-after-dashes-other-file": (["--", "-x.py"], ["other.py"], verb.EXIT_VERIFY_FAILED),
    "dash-named-after-dashes": (["--", "-x.py"], ["-x.py"], verb.EXIT_OK),
    "no-file": ([], ["other.py"], verb.EXIT_VERIFY_FAILED),
    "dot-slash-path": (["./tests/a.py"], ["tests/a.py"], verb.EXIT_OK),
    "env-value-is-not-a-file": (["tests/a.py", "--env", "EXAMPLE_ONE=x"], ["tests/a.py"], verb.EXIT_OK),
}


class TestDetachedFilesEntry(TestDetachedRunOfAChangedCheckout):
    test_a_checkout_changed_under_its_run_is_not_accepted = None

    @pytest.mark.parametrize("name", list(_FILES_ENTRIES))
    def test_the_entry_files_are_compared_with_the_recorded_command(self, monkeypatch, capsys, name):
        named, recorded, code = _FILES_ENTRIES[name]
        self._declare(argv=["clagentic-loadout", "test", "run", "files", *named])
        assert self._call("create", monkeypatch, []) == verb.EXIT_VERIFY_PENDING
        (argv,) = self._starts()
        # The flags the push adds must stay options, so they go ahead of any `--`.
        if "--" in argv:
            assert argv.index("--detach") < argv.index("--")
        (run_dir,) = self.reports.iterdir()
        _end_run(self.reports, run_dir.name, mode="files", command=["pytest", *recorded])
        capsys.readouterr()

        assert self._call("create", monkeypatch, []) == code, capsys.readouterr().err


def test_help_documents_skip_verify(monkeypatch, capsys):
    code = _run_main(["--help"], token_provider=_RefusingTokenProvider(), monkeypatch=monkeypatch)
    assert code == verb.EXIT_OK
    assert "--skip-verify" in " ".join(capsys.readouterr().out.split())
