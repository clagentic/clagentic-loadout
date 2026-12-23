"""The merge gate applies per-PR rulings from the ruling registry.

Every case runs the real verb, on both platforms, merging and under
--report-only, against a real git repository whose main tip is the PR base."""

from __future__ import annotations

import datetime as dt
import json
import os

import pytest

from clagentic_loadout.merge import verb
from clagentic_loadout.merge.gate_evaluation import GateEvaluation, evaluate_at_gate
from clagentic_loadout.merge.gate_config import EvaluatorGate
from clagentic_loadout.merge.verdict import read_reviewer_verdict
from clagentic_loadout.review import ruling_provider as rp
from clagentic_loadout.review.ruling_provider import RulingScope
from tests._ruling_host import PLATFORMS
from tests._ruling_support import (
    FLOOR,
    HEAD,
    NAME,
    OTHER_FP,
    REPO,
    TODAY,
    pin_gate_clock,
    ruling,
    write_registry,
)
from tests._ruling_support import evaluated_finding as _finding
from tests._ruling_support import fence as _fence
from tests._ruling_support import gate_repo as _repo
from tests._ruling_support import tip as _tip
from tests._support.merge_verb import AllowingAuthorityProvider, RecordingTokenProvider, base_args
from tests._ruling_support import LOGIN

_MODES = [pytest.param([], id="merge"), pytest.param(["--report-only"], id="report-only")]


def _comment(comment_id, body):
    return {
        "id": comment_id,
        "user": {"login": LOGIN},
        "body": body,
        "created_at": f"2026-01-01T00:00:{comment_id:02d}Z",
    }


class _Run:
    def __init__(self, code, out, err):
        self.code, self.out, self.err = code, out, err

    @property
    def text(self):
        return self.out + self.err


def _gate(platform, comments, repo, capsys, mode=()):
    info = {
        "head": {"sha": HEAD},
        "title": "feat: x",
        "base": {"ref": "main", "sha": _tip(repo), "repo": {"private": True, "visibility": "private"}},
    }
    opener = PLATFORMS[platform](pr_info=info, comments=comments)
    argv = base_args(
        **{
            "--platform": platform,
            "--required-reviewer": f"{NAME}:{LOGIN}",
            "--repo-path": str(repo),
        }
    )
    capsys.readouterr()
    code = verb.main(
        [*argv, *mode],
        token_provider=RecordingTokenProvider(),
        authority_provider=AllowingAuthorityProvider(),
        opener=opener,
    )
    captured = capsys.readouterr()
    return _Run(code, captured.out, captured.err)


@pytest.fixture(autouse=True)
def gate_clock(monkeypatch):
    pin_gate_clock(monkeypatch)


@pytest.fixture
def repo(tmp_path):
    return _repo(tmp_path)


@pytest.fixture
def use_registry(tmp_path, monkeypatch):
    def configure(rulings):
        path = write_registry(tmp_path, rulings)
        monkeypatch.setenv(rp.RULINGS_FILE_ENV_VAR, str(path))
        return path

    return configure


def _blocked(*findings):
    return [_comment(1, _fence("BLOCKED", findings=list(findings)))]


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("platform", sorted(PLATFORMS))
class TestRulingClearsAtTheGate:
    def test_a_ruling_at_this_pr_clears_a_kept_non_floor_blocking_finding(
        self, platform, mode, repo, use_registry, capsys
    ):
        use_registry([ruling(kind="false_positive")])

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_OK, run.err
        assert "ruling(s) recorded for this PR" in run.err
        for named in ("some-role", "some-caller", "design note 4", "src/a.py:10:R1"):
            assert named in run.err
        if not mode:
            result = json.loads(run.out.strip().splitlines()[-1])
            evaluation = result["verdict_evaluations"][0]
            assert evaluation["gate_outcome"] == "CLEAN" and evaluation["fence_outcome"] == "BLOCKED"
            assert "src/a.py:10:R1" in evaluation["applied_rulings"][0]
            assert evaluation["applied_dispositions"] == []
        else:
            assert "ruling applied:" in run.out

    def test_it_does_not_clear_another_pull_request(self, platform, mode, repo, use_registry, capsys):
        use_registry([ruling(pr=2)])

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "src/a.py:10:R1" in run.err

    def test_it_does_not_clear_another_repository(self, platform, mode, repo, use_registry, capsys):
        use_registry([ruling(repo="some-owner/other-repo")])

        assert _gate(platform, _blocked(_finding()), repo, capsys, mode).code == (
            verb.EXIT_GATE_RESULT_BLOCKED
        )

    def test_it_does_not_clear_another_fingerprint_and_names_the_ruling_it_did_not_apply(
        self, platform, mode, repo, use_registry, capsys
    ):
        use_registry([ruling(fingerprint=OTHER_FP)])

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "cleared nothing" in run.err and "matched no kept finding" in run.err

    def test_it_clears_only_the_finding_it_names(self, platform, mode, repo, use_registry, capsys):
        use_registry([ruling()])
        other = _finding(fingerprint=OTHER_FP, line=20, rule_id="R2")

        run = _gate(platform, _blocked(_finding(), other), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        # Only the unruled finding is still listed as blocking; the ruled one is gone.
        assert run.err.count("(computed severity") == 1
        assert "src/a.py:20:R2 (computed severity" in run.err
        assert "src/a.py:10:R1 (computed severity" not in run.err

    @pytest.mark.parametrize("kind", ["by_design", "false_positive", "accepted_risk", "mitigated"])
    def test_it_never_clears_a_security_floor_finding(
        self, platform, mode, kind, repo, use_registry, capsys
    ):
        use_registry([ruling(kind=kind)])

        run = _gate(platform, _blocked(_finding(FLOOR)), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "security-floor finding" in run.err
        assert "dispositions entry on the base branch" in run.err

    def test_a_fence_that_carries_no_fingerprint_cannot_be_ruled_on(
        self, platform, mode, repo, use_registry, capsys
    ):
        use_registry([ruling()])

        run = _gate(platform, _blocked(_finding(fingerprint=None)), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED

    def test_an_expired_ruling_no_longer_clears_and_is_named(
        self, platform, mode, repo, use_registry, capsys
    ):
        use_registry([ruling(kind="false_positive", at=dt.date(2026, 1, 1), expires=dt.date(2026, 2, 1))])

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "expired" in run.err and "src/a.py" in run.err and "R1" in run.err
        assert "2026-02-01" in run.err

    def test_a_registry_the_pull_request_could_write_applies_nothing_and_says_so(
        self, platform, mode, repo, tmp_path, monkeypatch, capsys
    ):
        inside = write_registry(repo, [ruling(kind="false_positive")])
        monkeypatch.setenv(rp.RULINGS_FILE_ENV_VAR, str(inside))

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "not a trusted source" in run.err

    def test_a_world_writable_registry_applies_nothing(
        self, platform, mode, repo, use_registry, capsys
    ):
        path = use_registry([ruling(kind="false_positive")])
        os.chmod(path, 0o666)

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "writable by every user" in run.err


@pytest.mark.parametrize("platform", sorted(PLATFORMS))
class TestWithoutARegistry:
    def test_a_blocked_fence_refuses_exactly_as_it_always_did(self, platform, repo, capsys, monkeypatch):
        monkeypatch.delenv(rp.RULINGS_FILE_ENV_VAR, raising=False)

        run = _gate(platform, _blocked(_finding()), repo, capsys)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "cleared nothing" not in run.err and "ruling registry" not in run.err

    def test_the_evaluation_record_has_no_ruling_keys(self, platform, repo, capsys, monkeypatch):
        monkeypatch.delenv(rp.RULINGS_FILE_ENV_VAR, raising=False)
        comments = [_comment(1, _fence("CLEAN", findings=[]))]

        run = _gate(platform, comments, repo, capsys)

        assert run.code == verb.EXIT_OK
        assert json.loads(run.out.strip().splitlines()[-1])["verdict_evaluations"] == [
            {
                "reviewer": NAME, "evaluated": True, "fence_outcome": "CLEAN",
                "gate_outcome": "CLEAN", "applied_dispositions": [], "degraded_allowed": False,
                "degraded_reasons": [],
            }
        ]

    def test_an_empty_registry_gives_the_same_record(self, platform, repo, use_registry, capsys):
        use_registry([])
        comments = [_comment(1, _fence("CLEAN", findings=[]))]

        run = _gate(platform, comments, repo, capsys)

        assert run.code == verb.EXIT_OK
        assert set(json.loads(run.out.strip().splitlines()[-1])["verdict_evaluations"][0]) == {
            "reviewer", "evaluated", "fence_outcome", "gate_outcome", "applied_dispositions",
            "degraded_allowed", "degraded_reasons",
        }


class TestCleanFenceAndRulingLifetime:
    def test_a_clean_fence_stays_clean_while_the_ruling_stands(self, repo, use_registry, capsys):
        use_registry([ruling(kind="false_positive")])
        comments = [_comment(1, _fence("CLEAN", findings=[_finding()]))]

        run = _gate("forgejo", comments, repo, capsys)

        assert run.code == verb.EXIT_OK, run.err
        assert "cleared finding(s)" in run.err and "src/a.py:10:R1" in run.err

    def test_a_clean_verdict_names_a_ruling_that_cleared_nothing(self, repo, use_registry, capsys):
        use_registry([ruling(fingerprint=OTHER_FP)])
        comments = [_comment(1, _fence("CLEAN", findings=[]))]

        run = _gate("forgejo", comments, repo, capsys)

        assert run.code == verb.EXIT_OK, run.err
        assert "cleared nothing" in run.err and "matched no kept finding" in run.err

    def test_a_group_writable_registry_refuses_a_clean_fence_and_says_why(
        self, repo, use_registry, capsys
    ):
        path = use_registry([ruling()])
        os.chmod(path, 0o664)
        comments = [_comment(1, _fence("CLEAN", findings=[]))]

        run = _gate("forgejo", comments, repo, capsys)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "rulings ignored" in run.err and "group" in run.err

    def test_a_clean_verdict_with_no_registry_says_nothing_about_rulings(
        self, repo, capsys, monkeypatch
    ):
        monkeypatch.delenv(rp.RULINGS_FILE_ENV_VAR, raising=False)
        comments = [_comment(1, _fence("CLEAN", findings=[]))]

        run = _gate("forgejo", comments, repo, capsys)

        assert run.code == verb.EXIT_OK
        assert "ruling" not in run.err

    def test_a_clean_fence_is_refused_once_the_ruling_that_cleared_it_is_gone(
        self, repo, use_registry, capsys
    ):
        use_registry([])
        comments = [_comment(1, _fence("CLEAN", findings=[_finding()]))]

        run = _gate("forgejo", comments, repo, capsys)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "records CLEAN" in run.err


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("platform", sorted(PLATFORMS))
class TestRulingAppliesInEverySameRoleFenceAtTheHead:
    """Under the fence union every fence a role posted at the head runs the
    full chain, so a ruling is applied in each fence that carries its finding."""

    def test_a_ruling_clears_its_finding_in_every_fence_that_carries_it(
        self, platform, mode, repo, use_registry, capsys
    ):
        use_registry([ruling(kind="false_positive")])
        comments = [
            _comment(1, _fence("BLOCKED", findings=[_finding()])),
            _comment(2, _fence("BLOCKED", findings=[_finding(), _finding()])),
        ]

        run = _gate(platform, comments, repo, capsys, mode)

        assert run.code == verb.EXIT_OK, run.err
        assert "every one must pass" in run.err
        assert "comment #1: " in run.err and "comment #2: " in run.err
        if not mode:
            evaluations = json.loads(run.out.strip().splitlines()[-1])["verdict_evaluations"]
            assert len(evaluations) == 2
            assert all(e["gate_outcome"] == "CLEAN" and e["applied_rulings"] for e in evaluations)

    @pytest.mark.parametrize("unruled_first", [True, False])
    def test_a_second_fence_keeping_an_unruled_finding_still_refuses(
        self, platform, mode, unruled_first, repo, use_registry, capsys
    ):
        use_registry([ruling(kind="false_positive")])
        ruled = _fence("BLOCKED", findings=[_finding()])
        unruled = _fence(
            "BLOCKED", findings=[_finding(fingerprint=OTHER_FP, line=20, rule_id="R2")]
        )
        bodies = [unruled, ruled] if unruled_first else [ruled, unruled]
        comments = [_comment(i + 1, body) for i, body in enumerate(bodies)]

        run = _gate(platform, comments, repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "src/a.py:20:R2 (computed severity" in run.err
        assert "src/a.py:10:R1 (computed severity" not in run.err


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("platform", sorted(PLATFORMS))
class TestRulingExpiryFollowsTheGateClock:
    def test_a_default_ruling_clears_inside_its_window(self, platform, mode, repo, use_registry, capsys):
        use_registry([ruling()])

        assert _gate(platform, _blocked(_finding()), repo, capsys, mode).code == verb.EXIT_OK

    def test_the_same_ruling_lapses_when_the_clock_is_far_in_the_future(
        self, platform, mode, repo, use_registry, capsys, monkeypatch
    ):
        use_registry([ruling()])
        pin_gate_clock(monkeypatch, dt.date(2999, 1, 1))

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "expired" in run.err

    def test_a_ruling_still_clears_on_the_last_day_of_its_window(
        self, platform, mode, repo, use_registry, capsys, monkeypatch
    ):
        use_registry([ruling()])
        pin_gate_clock(monkeypatch, TODAY + dt.timedelta(days=30))

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_OK, run.err
        assert "expired" not in run.err

    def test_a_ruling_lapses_the_day_after_its_window(
        self, platform, mode, repo, use_registry, capsys, monkeypatch
    ):
        use_registry([ruling()])
        pin_gate_clock(monkeypatch, TODAY + dt.timedelta(days=31))

        run = _gate(platform, _blocked(_finding()), repo, capsys, mode)

        assert run.code == verb.EXIT_GATE_RESULT_BLOCKED
        assert "expired" in run.err


class TestEveryFenceOfARole:
    """The gate evaluates each fence of a role on its own, with the registry
    read for that fence, so a ruling clears the finding in every fence."""

    def _evaluate(self, comments, repo, today=None):
        verdict = read_reviewer_verdict(
            comments, expected_login=LOGIN, current_head_sha=HEAD, pr_number=1,
            owner="some-owner", repo="some-repo", expected_reviewer_name=NAME,
        )
        from clagentic_loadout.review.policy_reader import GitPolicyReader

        return evaluate_at_gate(
            verdict, NAME, current_head_sha=HEAD, live_base_sha=_tip(repo),
            policy_reader=GitPolicyReader(repo), visibility="private",
            evaluator=EvaluatorGate(), ruling_scope=RulingScope(REPO, 1),
        )

    def test_a_ruling_clears_the_finding_in_each_of_several_fences(self, repo, use_registry):
        use_registry([ruling(kind="false_positive")])
        first = [_comment(1, _fence("BLOCKED", findings=[_finding()]))]
        second = [_comment(2, _fence("BLOCKED", findings=[_finding(), _finding(line=11, message="again")]))]

        results = [self._evaluate(first, repo), self._evaluate(second, repo)]

        assert all(isinstance(r, GateEvaluation) and r.gate_outcome == "CLEAN" for r in results)
        assert all(r.applied_rulings for r in results)

    def test_the_scope_is_part_of_the_question(self, repo, use_registry):
        from clagentic_loadout.merge.errors import VerdictBlockingError

        use_registry([ruling(kind="false_positive")])
        comments = [_comment(1, _fence("BLOCKED", findings=[_finding()]))]
        verdict = read_reviewer_verdict(
            comments, expected_login=LOGIN, current_head_sha=HEAD, pr_number=1,
            owner="some-owner", repo="some-repo", expected_reviewer_name=NAME,
        )
        from clagentic_loadout.review.policy_reader import GitPolicyReader

        with pytest.raises(VerdictBlockingError):
            evaluate_at_gate(
                verdict, NAME, current_head_sha=HEAD, live_base_sha=_tip(repo),
                policy_reader=GitPolicyReader(repo), visibility="private",
                evaluator=EvaluatorGate(), ruling_scope=None,
            )



def test_a_ruling_that_clears_every_listed_finding_does_not_clear_one_withheld_as_open(
    repo, use_registry, capsys
):
    use_registry([ruling(kind="false_positive")])
    withheld = {"dropped": 0, "open": 1, "open_ids": ["wh-0123456789ab"], "settled_ids": []}
    fence = _fence("BLOCKED", findings=[_finding()], withheld=withheld)

    run = _gate(sorted(PLATFORMS)[0], [_comment(1, fence)], repo, capsys)

    assert run.code == verb.EXIT_GATE_RESULT_BLOCKED, run.err
    assert "withholds 1 candidate(s) as open" in run.err
