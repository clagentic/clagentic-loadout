"""waits -- what an open pull request waits for before it can be merged.

Nothing is decided here. The required reviewers, the verdicts at the head and
the CI judgement come from the functions the merge verb uses, at the tip of the
base branch. No fetch is made: the gate is read from the checkout when it holds
that commit, else from the host. Those functions start git in the checkout, so a
pull request is judged under the protections of `git_read`.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial

from clagentic_loadout.acquire.contract import repository_visibility
from clagentic_loadout.acquire.forgejo_backend import ForgejoAcquireBackend
from clagentic_loadout.acquire.github_backend import GithubAcquireBackend
from clagentic_loadout.merge import ci_status, forgejo_backend, github_backend, verdict
from clagentic_loadout.merge.config_binding import config_binding_for
from clagentic_loadout.merge.errors import (
    CiStatusFailedError,
    VerdictBlockingError,
    VerdictDegradedError,
    VerdictGateDisagreementError,
    VerdictMalformedError,
    VerdictMissingError,
    VerdictNotEvaluatedError,
    VerdictPriorFindingsOpenError,
    VerdictRoleMismatchError,
    VerdictScannerFailedError,
    VerdictStaleError,
)
from clagentic_loadout.merge.fence_clearance import settle_withheld, supersede_at_gate
from clagentic_loadout.merge.fence_union import collect_head_fences
from clagentic_loadout.merge.gate_evaluation import evaluate_at_gate, recompute_at_gate
from clagentic_loadout.merge.live_base import resolve_live_base_tip
from clagentic_loadout.merge.model_attestation import assert_model_attested
from clagentic_loadout.merge.post_merge_config import (
    resolve_enforce_single_verdict_fence,
    resolve_model_attestation_denylist,
    resolve_require_model_attestation,
)
from clagentic_loadout.merge.repo_gate_runtime import (
    GATE_SOURCE_UNREADABLE,
    RepoGate,
    gate_from_tracked_text,
    load_repo_gate_at_base,
)
from clagentic_loadout.merge.required_reviewers import resolve_required_reviewers
from clagentic_loadout.merge.scanner_coverage import required_scanners_for
from clagentic_loadout.merge.scanner_supply import supply_at_gate
from clagentic_loadout.merge.tree_sync import resolve_base_branch
from clagentic_loadout.platform_detect import PLATFORM_GITHUB
from clagentic_loadout.push.private_repo import PARTIAL_CLONE_KEYS
from clagentic_loadout.repo_config import TRACKED_GATE_RELATIVE_PATH
from clagentic_loadout.review.evaluate_verb import load_evaluator_config
from clagentic_loadout.review.policy_reader import HostPolicyReader
from clagentic_loadout.review.ruling_provider import RulingScope
from clagentic_loadout.unshipped.git_read import Checkout, protected_reads
from clagentic_loadout.unshipped.origin import Origin
from clagentic_loadout.unshipped.report import Reason, reason_for

WAITS_DRAFT = "draft"
WAITS_REVIEWS = "reviews"
WAITS_CHECKS = "checks"
WAITS_MERGE = "merge"

#: The merge verb's refusals of a required reviewer's verdict: each means a
#: review is still owed. Any other failure means it could not be judged.
_REVIEW_REFUSALS = (
    VerdictMissingError,
    VerdictMalformedError,
    VerdictRoleMismatchError,
    VerdictStaleError,
    VerdictBlockingError,
    VerdictDegradedError,
    VerdictGateDisagreementError,
    VerdictNotEvaluatedError,
    VerdictPriorFindingsOpenError,
    VerdictScannerFailedError,
)

@dataclass(frozen=True)
class Waits:
    waits_for: list[str]
    #: ``{reviews|checks: why it could not be determined}``.
    unknown: dict[str, str]
    required_reviewers: list[str]


class PullRequestWaits:
    """Judges the open pull requests of one repository with one credential."""

    def __init__(
        self, origin: Origin, checkout: Checkout, *, token: str, forgejo_base: str, opener=None
    ) -> None:
        self._origin = origin
        self._checkout = checkout
        self._forgejo_base = forgejo_base
        self._gates: dict[str, tuple[str, RepoGate]] = {}
        if origin.platform == PLATFORM_GITHUB:
            self._host, lead = github_backend, ()
            files = GithubAcquireBackend(token, opener=opener)
        else:
            self._host, lead = forgejo_backend, (forgejo_base,)
            files = ForgejoAcquireBackend(token, git_host_base=forgejo_base, opener=opener)
        self._policy = HostPolicyReader(files, owner=origin.owner, repo=origin.name)
        keywords = {"token": token, "opener": opener}
        self._tip = partial(self._host.get_branch_tip_sha, *lead, origin.owner, origin.name, **keywords)
        self._comments = partial(self._host.fetch_comments, *lead, origin.owner, origin.name, **keywords)
        self._ci = partial(self._host.fetch_ci_status, *lead, origin.owner, origin.name, **keywords)

    def judge(self, pr: dict) -> Waits:
        with protected_reads():
            return self._judge(pr)

    def _judge(self, pr: dict) -> Waits:
        number = pr["number"]
        head = self._host.get_pr_head_sha(pr)
        waits = [WAITS_DRAFT] if pr.get("draft") else []
        unknown: dict[str, str] = {}
        reviewers: list[str] = []
        base_sha, gate = "", None
        see = (
            f"`loadout-merge --platform {self._origin.platform} --repo {self._origin.slug} "
            f"--pr {number} --report-only` shows it"
        )
        try:
            base_sha, gate = self._gate(pr)
        except Exception as exc:  # said as unknown with its reason, never dropped
            unknown[WAITS_REVIEWS] = reason_for("reading the repository's gate", exc, see)
            unknown[WAITS_CHECKS] = "the required checks are not known: the gate cannot be read"
        if gate is not None:
            try:
                reviewers, owed = self._reviews(pr, head, base_sha, gate)
                if owed:
                    waits.append(WAITS_REVIEWS)
            except Exception as exc:  # said as unknown with its reason, never dropped
                unknown[WAITS_REVIEWS] = reason_for("judging the reviews", exc, see)
        # Without the gate only a check that fails by itself can be named.
        judged_by = gate or RepoGate()
        try:
            ci_status.check_ci_status(
                self._ci(head),
                number,
                self._origin.owner,
                self._origin.name,
                head_sha=head,
                required_checks=judged_by.required_ci_checks,
                strict=judged_by.ci_strict,
            )
        except CiStatusFailedError:
            waits.append(WAITS_CHECKS)
        except Exception as exc:  # said as unknown with its reason, never dropped
            unknown[WAITS_CHECKS] = reason_for("judging the checks", exc, see)
        if not waits and not unknown:
            waits.append(WAITS_MERGE)
        return Waits(waits, unknown, reviewers)

    def _gate(self, pr: dict) -> tuple[str, RepoGate]:
        branch = resolve_base_branch(pr)
        if branch not in self._gates:
            sha = resolve_live_base_tip(self._tip, pr)
            gate = self._load_gate(sha, branch)
            if gate.source == GATE_SOURCE_UNREADABLE:
                raise Reason(f"the repository's gate cannot be read at the base branch tip {sha}")
            self._gates[branch] = (sha, gate)
        return self._gates[branch]

    def _load_gate(self, sha: str, branch: str) -> RepoGate:
        # A partial clone may lack the file's content even with the commit.
        partial_clone = self._checkout.status("config", "--get-regexp", PARTIAL_CLONE_KEYS) == 0
        if not partial_clone and self._checkout.present_commits([sha]):
            return load_repo_gate_at_base(
                str(self._checkout.path),
                base_sha=sha,
                base_branch=branch,
                config_binding=config_binding_for(
                    self._origin.platform, self._forgejo_base, self._origin.slug
                ),
            )
        if TRACKED_GATE_RELATIVE_PATH not in self._policy.list_paths(sha):
            raise Reason(
                f"the base branch tip {sha} cannot be read from the checkout and has no "
                f"{TRACKED_GATE_RELATIVE_PATH}; no fetch is made"
            )
        return gate_from_tracked_text(
            self._policy.read_text(sha, TRACKED_GATE_RELATIVE_PATH),
            source=f"{self._origin.slug}@{sha[:12]}:{TRACKED_GATE_RELATIVE_PATH}",
        )

    def _reviews(self, pr: dict, head: str, base_sha: str, gate: RepoGate) -> tuple[list[str], bool]:
        """The required reviewer roles, and whether one of them still owes a
        passing verdict at *head*."""
        resolved = resolve_required_reviewers(gate, self._origin.platform, {})
        resolved.require_reachable_scanners(overridable=False)
        if not resolved.reviewers:
            return [], False
        comments = self._comments(pr["number"])
        owed = False
        for name, login in resolved.reviewers.items():
            try:
                self._judge_role(name, login, pr, comments, head, base_sha, resolved.gate)
            except _REVIEW_REFUSALS:
                owed = True
        return sorted(resolved.reviewers), owed

    def _judge_role(
        self, name: str, login: str, pr: dict, comments: list, head: str, base_sha: str, gate: RepoGate
    ) -> None:
        """The merge verb's chain for one role's fences at the head; raises its
        refusal."""
        number, owner, repo = pr["number"], self._origin.owner, self._origin.name
        path = str(self._checkout.path)
        single = resolve_enforce_single_verdict_fence(path)
        user_scanners = tuple(load_evaluator_config(None)[1])
        shared = {
            "current_head_sha": head,
            "live_base_sha": base_sha,
            "policy_reader": self._policy,
            "visibility": repository_visibility(pr),
            "ruling_scope": RulingScope(self._origin.slug, number, (self._checkout.path,)),
            "repo_gate": gate,
        }
        evaluate = partial(evaluate_at_gate, reviewer_name=name, evaluator=gate.evaluator, **shared)

        def read(excluded):
            return verdict.read_reviewer_verdict(
                comments,
                expected_login=login,
                current_head_sha=head,
                pr_number=number,
                owner=owner,
                repo=repo,
                expected_reviewer_name=name,
                enforce_single_fence=single,
                exclude_comment_ids=excluded,
            )

        fences = collect_head_fences(
            read, lambda: verdict.fenced_comment_ids_newest_first(comments, login, number, owner, repo)
        )
        fences, _ = settle_withheld(fences)
        fences = supersede_at_gate(fences, name, **shared)[0]
        fences, answered, _ = supply_at_gate(
            fences,
            required=required_scanners_for(name, gate, user_scanners),
            current_head_sha=head,
            recompute=partial(recompute_at_gate, **shared),
            evaluate=evaluate,
        )
        for fence, answer in [(f, None) for f in fences] + [(a.verdict, a) for a in answered]:
            evaluation = answer.evaluation if answer else evaluate(fence)
            if evaluation.fence_outcome in (None, "CLEAN"):
                verdict.assert_clean_verdict(fence, name)
            verdict.assert_prior_findings_resolved(fence, name)
            verdict.check_required_scanners(
                answer.judged if answer else fence, name, gate, user_scanners
            )
            if resolve_require_model_attestation(path):
                assert_model_attested(fence, name, denylist=resolve_model_attestation_denylist(path))
