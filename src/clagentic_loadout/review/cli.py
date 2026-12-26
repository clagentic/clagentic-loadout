"""review.cli — `loadout-review`: run a review end to end, then post it.

Two main subcommands, so a reviewer role types one command to produce findings and
one to post its judgement, and nothing else:

  run   acquire the PR's base..head diff from the host API (never a local
        checkout), chunk it, run the configured carrier per chunk with bounded
        retry and fallback, validate the findings contract, and merge. Exit 0
        complete, 10 resume (run the identical command again; finished chunks
        are cached), 20 blocked with the stage named. With --prior-findings /
        --prior-head-sha it reviews only the delta since the caller's own last
        verdict (see review.delta), falling back to the full diff otherwise.
  post  stage and post the findings through the existing review-post path with
        the tool-constructed verdict fence, and verify the landed comment.
        The comment carries structured findings only; there is deliberately
        no free-form body input. The verdict posted is the one the evaluator
        computes (review.evaluation), never a status the caller asserts. The
        result also carries a ``churn`` object (review.churn_report): advisory
        output that never refuses a post.
  churn read-only: the same churn object, computed from the reviewer's own
        posted fences, for a caller that did not run the post.
  open  read-only: the findings the reviewer's own posted fences hold open at the
        current head, each with the id `post --clear` takes.
  stage, teardown, check-drops
        a read-at-head source for a reviewer (review.head_stage) and a report-only
        check of each dropped candidate against it (review.drop_check). `teardown`
        and `check-drops` are offline and bind no caller.
  procedure
        binds the caller like `stage`, stages the head, and prints the review steps
        as command lines that run as written (review.procedure).
  apply-drops
        offline, no caller: the reviewer's drop records become the files `post`
        reads (review.apply_drops).
  keep-evidence
        offline, but binds the caller like `post`: the review's files are kept by the
        id of one of that caller's own review records (review.keep_evidence_verb).
  stage-evidence
        offline, binds the caller like `post`: the review's files are staged in a
        computed directory, and `post` keeps them under the comment it verifies
        (review.stage_evidence_verb).
  stage-inputs
        offline, binds the caller like `post`: the files `post` is built from are
        staged under fixed names in a computed directory, with a sha256 manifest.
        `post` reads them only from there and takes no path for any of them
        (review.staged_inputs).
  queue
        offline, no caller: who holds and who waits in the host queue of review runs;
        `queue run -- COMMAND` runs any command in that queue (review.review_queue).
        `run` takes its own place when the queue is on.

Both bind --caller to the attested invoking identity before any I/O, exactly
like every other verb. Profiles come from deployment config
(review.profiles.<name>, see review.profile_config); this module learns no
agent name and no model name.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.acquire.contract import AcquiredPr, PolicyFileBackend
from clagentic_loadout.acquire.errors import AcquireFetchError, PlatformMismatchError
from clagentic_loadout.acquire.verb import AcquireVerbError, build_backend
from clagentic_loadout.platform_detect import (
    PLATFORM_FORGEJO,
    PLATFORM_GITHUB,
    PlatformResolutionError,
    resolve_platform,
)
from clagentic_loadout.merge.fence_state import (
    EVIDENCE_KEYS,
    KEY_CLEARED_CLAIMS,
    KEY_DOCS_ONLY,
    KEY_DROPPED,
    KEY_WITHHELD,
    KEY_ENGINES,
    KEY_EVALUATED_FINDINGS,
    KEY_REVIEWER_ADDED,
    KEY_FAILURE_SEQUENCES,
    KEY_FINDINGS_OPEN,
    KEY_OUTSIDE_RANGE,
    KEY_PASSES_SEEN,
    KEY_PASSES_TOTAL,
    KEY_RESOLVED,
    KEY_SCANNERS_RUN,
    KEY_SPEC_COVERAGE,
    KEY_SPEC_HASH,
    KEY_SPEC_TAG,
    KEY_SPEC_TAGS,
    KEY_SEEN_IN_SOME_PASSES,
    KEY_STABILITY,
    KEY_VERDICT_OUTCOME,
    KEY_VERDICT_REASONS,
    COVERAGE_UNMET,
    SPEC_TAGS,
    failure_sequences_of,
    normalize_findings_state,
)
from clagentic_loadout.merge.guidance_section import (
    KEY_CLASSES,
    KEY_COMMENT_GUIDANCE,
    KEY_GUIDANCE,
    KEY_TESTS,
)
from clagentic_loadout.merge.reviewer_login import (
    ReviewerLoginNotConfiguredError,
    resolve_declared_role,
)
from clagentic_loadout.merge.scanner_coverage import scanner_coverage
from clagentic_loadout.review import (
    changeset_paths,
    changeset_ratio_source,
    churn_report,
    class_guidance,
    spec_review,
)
from clagentic_loadout.review import (
    apply_drops,
    head_stage,
    keep_evidence_verb,
    procedure,
    review_queue,
    stage_evidence_verb,
    stage_verbs,
    staged_inputs,
)
from clagentic_loadout.review import verb as review_post_verb
from clagentic_loadout.review.churn_ledger import ChurnLedgerError
from clagentic_loadout.review.churn_verb import churn_after_post, churn_on_demand
from clagentic_loadout.review.clearance_verb import (
    ClearanceError,
    clearance_claims,
    read_open_findings,
    read_open_withheld,
    render_open,
)
from clagentic_loadout.review.delta import resolve_delta
from clagentic_loadout.review.docs_only_review import (
    ADVISORY_NOTE,
    ChangesetInput,
    DocsOnlyDecision,
    DocsOnlyError,
    check_reason,
    classify_with_policy,
    decide,
    earlier_verdicts_reader,
    split_findings,
)
from clagentic_loadout.review.changed_lines import DiffUnreadableError
from clagentic_loadout.review.drop_check import annotate_dropped
from clagentic_loadout.review.atomic_io import create_private_dir
from clagentic_loadout.review import reviewer_added
from clagentic_loadout.review.dropped_overlap import drop_overlapping
from clagentic_loadout.review.withheld import (
    WithheldError,
    check_settlements,
    parse_withheld,
)
from clagentic_loadout.verdict_record.companion import withheld_candidate, write_companion
from clagentic_loadout.review.evaluate import OUTCOME_CLEAN, Verdict
from clagentic_loadout.review.evaluate_render import finding_notes
from clagentic_loadout.review.evaluate_verb import (
    EvaluateError,
    add_evaluate_parser,
    run_evaluate,
)
from clagentic_loadout.review.evaluation import (
    annotate_findings,
    context_from_config,
    evaluate_findings,
    evaluated_findings_for_fence,
    fence_evaluation_fields,
    findings_open_from_verdict,
    is_unsafe_status,
    read_context_policy,
    with_repo_gate_scanners,
)
from clagentic_loadout.review.findings_contract import (
    KEY_FAILURE_SEQUENCE,
    InvalidReplyError,
    validate_finding,
)
from clagentic_loadout.review.policy_reader import GitPolicyReader, HostPolicyReader, PolicyReader
from clagentic_loadout.review.post_record import (
    REASON_UNVERIFIED,
    record_posted_review,
    unrecorded,
)
from clagentic_loadout.review.pr_record import write_pr_record
from clagentic_loadout.review.profile_settings import load_profile_settings
from clagentic_loadout.review.repo_profile import ProfileFormatError
from clagentic_loadout.review.resolutions import (
    BY_CALLER,
    Resolution,
    ResolutionsError,
    load_resolutions,
    read_resolutions,
    resolved_entry,
    split_resolved,
)
from clagentic_loadout.review.ruling_provider import RulingScope
from clagentic_loadout.review.run_evidence import evidence_from_document
from clagentic_loadout.review.policy_source import PolicySource
from clagentic_loadout.review.scanner_findings import Ingestion, ingest, merge_into
from clagentic_loadout.review.scanner_input import (
    ScannerInput,
    ScannerInputError,
    read_scanner_input,
)
from clagentic_loadout.review.profile_config import (
    ReviewProfile,
    ReviewProfileError,
    load_class_settings,
    load_churn_count,
    load_escalation_round,
    load_review_profile,
    load_run_root_override,
)
from clagentic_loadout.review.run_pipeline import (
    EXIT_BLOCKED,
    RESULT_BLOCKED,
    RESULT_RESUME,
    RunOutcome,
    bind_run_dir,
    default_run_dir,
    run_review,
    unusable_acquire_outcome,
)
from clagentic_loadout.repo_config import TRACKED_GATE_RELATIVE_PATH
from clagentic_loadout.repo_test.locks import Held
from clagentic_loadout.sha import FULL_SHA_RE
from clagentic_loadout.spec import removal_ledger, removals
from clagentic_loadout.spec.model import is_spec_hash
from clagentic_loadout.verdict_record.review_evidence import review_evidence_root
from clagentic_loadout.transport.attestation import (
    AttestationError,
    Identity,
    resolve_bound_identity as _resolve_identity,
)
from clagentic_loadout.transport.body_env import BodyEnvError, stage_caller_body
from clagentic_loadout.transport.caller_binding import (
    CallerBindingError,
    bind_caller,
    describe_omitted_caller_behavior as _describe_omitted_caller,
    resolve_for_binding as _resolve_for_binding,
)
from clagentic_loadout.identity.delivery import add_identity_dir_argument, folded_identity_env
from clagentic_loadout.identity.errors import IdentityError
from clagentic_loadout.transport.credential_provider import DEFAULT_ROLE, TokenProvider
from clagentic_loadout.transport.git_host_api import (
    DEFAULT_GIT_HOST_BASE_URL,
    GIT_HOST_BASE_URL_ENV_VAR,
    resolve_git_host_base,
)
from clagentic_loadout.transport.provider_config import (
    DEFAULT_USER_CONFIG_ROOT,
    resolve_platform_provider,
)
from clagentic_loadout.transport.seam_binding import (
    configured_actor as _configured_actor,
    staging_kwargs,
    staging_temp_parent,
)

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_TOKEN_FETCH_FAILED = 2
EXIT_PROFILE_INVALID = 3
EXIT_WRONG_PLATFORM = 4
EXIT_ACQUIRE_FAILED = 5
EXIT_CALLER_INVOKER_MISMATCH = 7
#: The Forgejo address is not the configured git host; refused before any token
#: is minted. The acquisition step raises it with this same number.
EXIT_HOST_DENIED = 8
#: `run` finished part of the work; run the identical command again.
EXIT_RESUME = 10
#: `run` is blocked, with the stage and reason named on stdout/stderr.
EXIT_RUN_BLOCKED = EXIT_BLOCKED
#: `post`: the findings were not posted or the posted comment did not verify.
EXIT_POST_FAILED = 30
#: `post`: the findings were produced for a head that is no longer the PR head,
#: either caught before posting (nothing posted) or found on the landed
#: comment afterwards (posted, result "posted_head_moved").
EXIT_STALE_HEAD = 31
#: `post`: the findings file or --status is internally inconsistent.
EXIT_FINDINGS_INVALID = 32
#: `post`: the spec named by --spec-hash is not in the specs store, does not
#: verify against its hash, or the store cannot be used.
EXIT_SPEC_UNAVAILABLE = 33
#: `post`: an input staged by `stage-inputs` is missing or fails its manifest check;
#: nothing was posted.
EXIT_INPUT_NOT_STAGED = 34
#: `stage`, `teardown`, `check-drops`, `apply-drops` and `keep-evidence`: an input
#: is unusable (unreadable, malformed or naming nothing), and nothing was written.
EXIT_REFUSED = 64
#: `queue run` only, beside the command's own exit codes: the command was not
#: started because this call's turn had not come; it exited with a code of this
#: range, 120 to 124; it could not be started. 123 and 124 are reserved.
EXIT_QUEUE_NOT_STARTED = 120
EXIT_QUEUE_COMMAND_CODE = 121
EXIT_QUEUE_COMMAND_UNSTARTABLE = 122
_QUEUE_RESERVED_CODES = range(EXIT_QUEUE_NOT_STARTED, 125)

_GIT_PROBE_TIMEOUT_SECONDS = 10
RUN_ROOT_ENV_VAR = "CLAGENTIC_LOADOUT_REVIEW_RUN_ROOT"
_STATUSES = ("clean", "blocking")
_RESOLVED_HELP = (
    "JSON file listing findings the caller has ruled resolved or refuted: an "
    "array whose entries are a finding id string, or an object with exactly "
    "one of 'id' (file:line:rule_id, or a fingerprint) and 'fingerprint', plus "
    "an optional one-line 'reason'. Matching findings are neither carried nor "
    "re-posted; the posted body lists them under 'Resolved by caller' with the "
    "reason. An entry that matches no finding is warned about and ignored."
)
_FINDING_KEYS = ("file", "line", "rule_id", "message")
#: Carried to the posted body only when the finding has them.
_OPTIONAL_FINDING_KEYS = (KEY_FAILURE_SEQUENCE,)
#: Printed under a finding the reviewer added to what the run raised.
ADDED_NOTE = "added by the reviewer"


class ReviewCliError(Exception):
    """A failure that terminates the process with a specific exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _fail(message: str, code: int) -> None:
    raise ReviewCliError(message, code)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loadout-review",
        description=(
            "loadout-review -- run a PR review end to end, then post it. "
            "`run` acquires the PR's base..head diff from the host API "
            "(never a local checkout), chunks it, runs the configured "
            "carrier per chunk with bounded retry and fallback, validates "
            "the findings contract, and merges. `post` posts the findings "
            "with the tool-constructed verdict fence and verifies the "
            "landed comment."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  loadout-review run --caller reviewer --repo some-owner/some-repo --pr 42\n"
            "  loadout-review stage-inputs --caller reviewer --repo some-owner/some-repo \\\n"
            "    --pr 42 --findings /path/to/findings.json\n"
            "  loadout-review post --caller reviewer --repo some-owner/some-repo \\\n"
            "    --pr 42 --status clean\n"
            "\n"
            "`run` exit codes: 0 complete, 10 resume (run the identical command "
            "again), 20 blocked.\n"
            "\n"
            "`queue` shows the host queue of review runs; `queue run -- COMMAND` runs a "
            "command in it (its own exit codes: `loadout-review queue run --help`).\n"
            "\n"
            "`evaluate` computes a verdict from a findings file offline; see "
            "`loadout-review evaluate --help`.\n"
            "`churn` reports how many rounds this role's posted reviews have blocked a pull "
            "request (or blocked on the same rule and file, per the churn_count setting); see `loadout-review churn --help`."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"loadout-review {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    # --caller is accepted both before and after the subcommand. The
    # subcommand copies default to SUPPRESS so a value given before the
    # subcommand is never overwritten by the subparser's own default.
    caller_help = (
        "Role whose token is resolved via the credential provider and whose "
        "attested identity must match, or the call is refused before any I/O. "
        f"{_describe_omitted_caller()}"
    )
    parser.add_argument("--caller", default=None, help=caller_help)
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common(sub: argparse.ArgumentParser, *, repo_path: bool = True) -> None:
        sub.add_argument("--caller", default=argparse.SUPPRESS, help=caller_help)
        sub.add_argument("--repo", required=True, help="owner/repo of the target PR.")
        sub.add_argument("--pr", required=True, type=int, help="PR number.")
        sub.add_argument(
            "--platform",
            default=None,
            choices=(PLATFORM_GITHUB, PLATFORM_FORGEJO),
            help="Target platform. When omitted, detected from the origin remote "
            + ("of --repo-path" if repo_path else "of the current directory")
            + "; the call fails if neither is available.",
        )
        if repo_path:
            sub.add_argument(
                "--repo-path",
                default=None,
                help="Local repository used to find repo-level config and the origin "
                "remote for platform detection (default: the current directory). When "
                "given, it is also where policy (dispositions, stakes) is read from the "
                "PR's base revision, which must be present in it; when omitted, policy "
                "is read from the host API at the base revision and no checkout is "
                "needed. The diff is never read from it.",
            )
        else:
            # Declared only so it is refused with the reason, not as unknown.
            sub.add_argument("--repo-path", default=None, help=argparse.SUPPRESS)
        sub.add_argument(
            "--git-host-base-url",
            default=None,
            help=f"Forgejo API base URL (default: ${GIT_HOST_BASE_URL_ENV_VAR}, or "
            f"{DEFAULT_GIT_HOST_BASE_URL!r}). Ignored for GitHub.",
        )

    run = subparsers.add_parser(
        "run",
        help="Acquire, chunk, review each chunk, and merge findings.",
        description="Run a review end to end and write a merged findings file.",
    )
    add_common(run)
    run.add_argument(
        "--profile",
        default=None,
        help="Review profile name under review.profiles in the loadout config "
        "(default: the --caller role).",
    )
    run.add_argument(
        "--out",
        default=None,
        help="Run directory. When given it wins. Otherwise the directory is "
        "keyed on (repo, pr, head sha) under review.run_root (or "
        f"${RUN_ROOT_ENV_VAR}) so a re-dispatched run resumes its finished chunks.",
    )
    run.add_argument(
        "--prior-findings",
        default=None,
        help="Delta mode: the findings file of this role's own last posted "
        "verdict on this PR (a previous `run` output, or a JSON array of its "
        "findings with --prior-head-sha). Reviews only the changes since that "
        "verdict's head and answers for its open findings. Falls back to a "
        "full-diff review, naming the reason, when the current head is not a "
        "fast-forward of that head.",
    )
    run.add_argument(
        "--prior-head-sha",
        type=str.strip,
        default=None,
        help="Delta mode: the head SHA the last posted verdict was stamped "
        "for. Required when --prior-findings is a bare array; may be given "
        "alone to review a delta with no open findings to answer for.",
    )
    run.add_argument("--resolved-findings", default=None, help=_RESOLVED_HELP)
    run.add_argument(
        "--spec-hash",
        default=None,
        help="The sealed spec (its sha256, as printed by `loadout-spec seal`) the review is "
        "against. When the change is documentation only by the base revision's docs allowlist, "
        "the lighter review is open to it, and the spec carries a docs-only justification, that "
        "justification is quoted verbatim into every chunk prompt for the reviewer to judge. "
        "Nothing else changes: without this flag, or for any other change, the prompts carry "
        "no justification.",
    )

    post =subparsers.add_parser(
        "post",
        help="Post findings with the tool-constructed verdict fence and verify.",
        description="Stage and post findings; the comment body is built from "
        "structured findings only. The review's input files (findings, dropped, "
        "scanner_input, spec_coverage, reject_justification, state, resolved_findings, "
        "withheld) are "
        "read only from the set `loadout-review stage-inputs` staged for this caller, "
        "repository and pull request, and a path for any of them is refused (exit 1). "
        "A staged input that is missing or does not match its manifest is refused before "
        f"anything is posted (exit {EXIT_INPUT_NOT_STAGED}). Policy is read through the "
        "host API at the PR's base revision; post takes no local repository.",
    )
    add_common(post, repo_path=False)
    add_identity_dir_argument(post)
    # The input-file flags are declared only so a path given for one is
    # refused with the staging step named (see review.staged_inputs).
    for staged_input in staged_inputs.INPUTS:
        post.add_argument(staged_input.flag, default=None, help=argparse.SUPPRESS)
    post.add_argument(
        "--status",
        default=None,
        choices=_STATUSES,
        help="Accepted for compatibility; the verdict posted is computed from the "
        "findings' facts, the stakes and the policy at the base revision, never taken "
        "from this flag. 'clean' is refused when the computed outcome is not CLEAN. "
        "'blocking' is always honoured, since it can only make the verdict stricter.",
    )
    post.add_argument(
        "--base-sha",
        type=str.strip,
        default=None,
        help="Accepted for compatibility; it is not a policy source. Policy is read at "
        "the PR's live base revision, as the host reports it. A value that differs "
        "from the live base is named on stderr and not used.",
    )
    post.add_argument(
        "--head-sha",
        type=str.strip,
        default=None,
        help="Head SHA the findings were produced for. Required only when "
        "the staged findings are a bare array.",
    )
    post.add_argument(
        "--settle-withheld",
        action="append",
        nargs=2,
        default=[],
        metavar=("WITHHELD_ID", "REASON"),
        help="Settle a candidate this reviewer's own earlier verdict at this head withholds as "
        "open: WITHHELD_ID as listed by `loadout-review open`, REASON why it no longer stands. "
        "Repeatable. Not on a reviewer's own judgement: only after the caller's ruling, and "
        "the reason names where that ruling is recorded. It is a command argument that other "
        "local users can read and a shell may keep, so write no text of the candidate there. "
        "The comment and fence carry the id "
        "alone; the reason and the candidate go to the result and the local record.",
    )
    post.add_argument(
        "--clear",
        action="append",
        nargs=2,
        default=[],
        metavar=("FINDING_ID", "REASON"),
        help="Clear a finding this reviewer's own earlier fence holds open at this head: "
        "FINDING_ID as listed by `loadout-review open`, REASON the one-line evidence that "
        "answers it. Repeatable. The id must be an open finding of this reviewer at this "
        "head, and this review must not hold it open itself. The clearance is recorded in "
        "the fence (cleared_claims) and shown in the comment. It clears nothing of another "
        "reviewer's, nothing at another head, and is not a ruling that a finding is by "
        "design; whether the merge gate accepts it for a finding is decided by the "
        "repository's base-branch policy.",
    )
    post.add_argument(
        "--spec-hash",
        default=None,
        help="Review against this sealed spec (its sha256, as printed by `loadout-spec seal`). "
        "Every finding in the findings file must then carry a 'spec_tag' of exactly one of "
        f"{', '.join(SPEC_TAGS)}, and a staged spec_coverage is required. The tags and the coverage "
        "ride in the verdict fence, and the coverage pass is recorded as a verdict record "
        "for the gate spec-coverage. Without this flag, 'spec_tag' keys are ignored and the "
        "post is exactly as it was.",
    )
    post.add_argument(
        "--reject-justification",
        default=None,
        metavar="REASON",
        help="Reject the docs-only justification in the --spec-hash spec, stating why in one "
        "line. The post is then a full-review verdict for this head, the rejection is recorded "
        "in the fence and the verdict record, and every later review of this pull request is a "
        "full review whatever the spec says. Without this flag, a change that is documentation "
        "only (by the base revision's docs allowlist) whose spec carries a docs-only "
        "justification is posted on the lighter path: its findings are advisory, except any "
        "that is or may be a secret, and the scanners the deployment requires are still "
        "required. Requires a --spec-hash spec that carries a justification.",
    )
    post.add_argument(
        "--profile",
        default=None,
        help="Review profile name under review.profiles in the loadout config, read for "
        "escalation_round (default: the --caller role).",
    )

    open_findings = subparsers.add_parser(
        "open",
        help="List the findings this role's own posted fences hold open at the current head.",
        description="Read-only. Prints the findings the reviewer's own posted verdict fences "
        "on a pull request leave open at its current head, each with the id that "
        "`loadout-review post --clear` takes, and the ids of candidates they withhold as open "
        "(for `post --settle-withheld`), each with the candidate from the private local record "
        "when this user can read it.",
    )
    add_common(open_findings)

    churn = subparsers.add_parser(
        "churn",
        help="Report the churn of this role's posted reviews on a pull request.",
        description="Read-only. Counts the review rounds this role's own posted verdicts have blocked, "
        "per pull request or per rule and file as the churn_count setting says, and prints "
        "the churn object: the level (none, brief or stop), the net delta since the chain "
        "began, the per-round fix deltas and, at the brief and stop levels, the builder brief. Advisory output; it never refuses anything.",
    )
    add_common(churn)
    churn.add_argument(
        "--profile",
        default=None,
        help="Review profile name under review.profiles in the loadout config, read for "
        "escalation_round (default: the --caller role).",
    )
    churn.add_argument(
        "--spec-hash",
        default=None,
        help="The sealed spec (its sha256, as printed by `loadout-spec seal`) the review is "
        "against. When given, step 1 of the brief quotes the spec's goal and scope.",
    )

    stage_verbs.add_stage_parsers(subparsers, add_common)
    procedure.add_procedure_parser(subparsers, add_common)
    apply_drops.add_apply_drops_parser(subparsers)
    keep_evidence_verb.add_keep_evidence_parser(subparsers, caller_help=caller_help)
    stage_evidence_verb.add_stage_evidence_parser(subparsers, caller_help=caller_help)
    staged_inputs.add_stage_inputs_parser(
        subparsers, caller_help=caller_help, resolved_help=_RESOLVED_HELP
    )
    add_evaluate_parser(subparsers)
    review_queue.add_queue_parser(subparsers)
    return parser


def _parse_owner_repo(value: str) -> tuple[str, str]:
    parts = value.strip().split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        _fail(f"--repo must be in 'owner/repo' format, got: {value!r}", EXIT_USAGE)
    return parts[0], parts[1]


def _bind_caller(
    args: argparse.Namespace,
    identity_provider,
    identity_env: dict[str, str] | None = None,
) -> tuple[str, Identity]:
    resolve_identity_fn = identity_provider if identity_provider is not None else _resolve_identity
    seam_kwargs: dict[str, object] = {}
    if identity_env is not None:
        # --identity-dir was folded once in main; every identity read here sees
        # that mapping, not the process environment.
        if identity_provider is None:
            resolve_identity_fn = lambda: _resolve_identity(env=identity_env)  # noqa: E731
        seam_kwargs["seam_actor_fn"] = lambda: _configured_actor(env=identity_env)
    try:
        identity = _resolve_for_binding(
            caller_explicit=args.caller is not None,
            caller=args.caller or DEFAULT_ROLE,
            resolve_identity_fn=resolve_identity_fn,
            **seam_kwargs,
        )
    except AttestationError as exc:
        _fail(f"attested-identity resolution FAILED -- {exc}", EXIT_CALLER_INVOKER_MISMATCH)
    caller = args.caller if args.caller is not None else identity.subject
    bind_caller(caller, caller_explicit=True, identity=identity)
    return caller, identity


def _fold_and_bind(
    args: argparse.Namespace, identity_provider
) -> tuple[str, Identity, dict[str, str] | None]:
    """Fold --identity-dir once, before any resolution or mint (a conflict with the
    variable refuses here, naming both sources), then bind the caller."""
    try:
        identity_env = folded_identity_env(getattr(args, "identity_dir", None))
    except IdentityError as exc:
        _fail(f"attested-identity resolution FAILED -- {exc}", EXIT_CALLER_INVOKER_MISMATCH)
    caller, identity = _bind_caller(args, identity_provider, identity_env)
    return caller, identity, identity_env


def _origin_url(repo_path: Path) -> str:
    try:
        probe = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=_GIT_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        # A hung probe is treated as "no remote": platform detection then
        # asks for an explicit --platform instead of blocking forever.
        return ""
    return probe.stdout.strip() if probe.returncode == 0 else ""


def _resolve_platform(args: argparse.Namespace, repo_path: Path) -> str:
    try:
        return resolve_platform(args.platform, "" if args.platform else _origin_url(repo_path))
    except PlatformResolutionError as exc:
        _fail(f"{exc} Pass --platform github or --platform forgejo.", EXIT_USAGE)


def _build_acquire_backend(
    args: argparse.Namespace,
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    token_provider: TokenProvider | None,
    opener,
):
    try:
        return build_backend(
            platform,
            owner=owner,
            repo=repo,
            caller=caller,
            git_host_base=resolve_git_host_base(args.git_host_base_url),
            token_provider=token_provider,
            opener=opener,
        )
    except PlatformMismatchError as exc:
        _fail(str(exc), EXIT_WRONG_PLATFORM)
    except AcquireVerbError as exc:
        _fail(str(exc), exc.code)


def _acquire(
    args: argparse.Namespace,
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    token_provider: TokenProvider | None,
    opener,
) -> AcquiredPr:
    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    return _fetch_acquired(backend, args, owner=owner, repo=repo)


def _fetch_acquired(backend, args: argparse.Namespace, *, owner: str, repo: str) -> AcquiredPr:
    try:
        acquired = backend.fetch_pr_content(owner=owner, repo=repo, pr_number=args.pr)
    except AcquireFetchError as exc:
        _fail(str(exc), EXIT_ACQUIRE_FAILED)
    if (
        acquired.owner.lower() != owner.lower()
        or acquired.repo.lower() != repo.lower()
        or acquired.pr_number != args.pr
    ):
        _fail(
            f"acquired content is for {acquired.owner}/{acquired.repo}#{acquired.pr_number}, "
            f"but {owner}/{repo}#{args.pr} was requested",
            EXIT_ACQUIRE_FAILED,
        )
    return acquired


def _policy_reader(args: argparse.Namespace, backend, *, owner: str, repo: str) -> PolicyReader:
    """Where policy is read from: a local repository only when --repo-path
    names one, else the host API through the acquisition credential. The
    current directory is not a source: reviewer runs execute in scratch
    directories that are not repositories."""
    if args.repo_path:
        return GitPolicyReader(Path(args.repo_path))
    if backend is None:
        raise ValueError("a host policy reader needs an acquisition backend")
    return HostPolicyReader(backend, owner=owner, repo=repo)


def _ruling_scope(args: argparse.Namespace, *, owner: str, repo: str) -> RulingScope:
    """The one repository and PR this invocation's rulings are for. A registry
    inside --repo-path is refused: that checkout holds the PR's branch."""
    return RulingScope(
        f"{owner}/{repo}", args.pr, (Path(args.repo_path),) if args.repo_path else ()
    )


def resolve_run_root(run_root: Path | None, config_root: str | Path | None) -> Path:
    """The review run root: the explicit value, then the environment variable,
    then the user config key, then ``<user config root>/state/review-runs``."""
    if run_root is not None:
        return run_root
    from_env = os.environ.get(RUN_ROOT_ENV_VAR)
    if from_env:
        return Path(from_env).expanduser()
    from_config = load_run_root_override(config_root=config_root)
    if from_config is not None:
        return from_config
    base = Path(config_root) if config_root is not None else DEFAULT_USER_CONFIG_ROOT
    return base / "state" / "review-runs"


def _emit_stage(name: str, status: str, **fields: Any) -> None:
    rendered = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))
    print(
        f"loadout-review: stage={name} status={status}" + (f" {rendered}" if rendered else ""),
        file=sys.stderr,
    )


def _spec_facts_of_flag(
    args: argparse.Namespace, config_root
) -> spec_review.SpecFacts | None:
    """The facts of the sealed spec named by --spec-hash, or None when the flag
    is absent. The spec must be in the specs store and verify against its hash;
    checked before any host call."""
    if args.spec_hash is None:
        return None
    if not is_spec_hash(args.spec_hash):
        _fail(
            f"--spec-hash must be 64 lowercase hex characters, got {args.spec_hash!r}", EXIT_USAGE
        )
    try:
        return spec_review.load_spec_facts(
            args.spec_hash,
            config_root=config_root,
            untrusted_roots=(Path(args.repo_path),) if args.repo_path else (),
        )
    except spec_review.SpecReviewError as exc:
        _fail(str(exc), EXIT_SPEC_UNAVAILABLE)


def _run_spec_inputs(
    args: argparse.Namespace, config_root
) -> tuple[str | None, str, removal_ledger.Ledger]:
    """What the sealed spec `run` was given adds to the review input: its
    docs-only justification (None when it was given no spec or the spec states
    none), the note quoting its undisposed call sites ("" when there are none) and
    its removal ledger (empty when it was given no spec or the spec has none)."""
    facts = _spec_facts_of_flag(args, config_root)
    if facts is None:
        return None, "", {}
    return (
        facts.docs_only_justification,
        spec_review.render_call_sites_note(facts.undisposed_call_sites),
        facts.removal_ledger,
    )


def _removed_behaviour(
    acquired: AcquiredPr, reader: PolicyReader, paths: Sequence[str], ledger: removal_ledger.Ledger
) -> tuple[dict[str, Any], str]:
    """The behaviour the whole pull request removes, between the policy base and
    the head through the run's policy reader, matched against the spec's ledger:
    the ``removed_behaviour`` result block and the prompt section ("" when nothing
    is removed). A computation that fails is a block that is not computed and says
    why; it never changes the run."""
    try:
        report = removals.report_for_paths(reader, acquired.policy_base_sha, acquired.head_sha, paths)
    except Exception as exc:  # report-only step: no failure here may change the review
        report = removals.not_computed_report(
            f"{type(exc).__name__}: {exc}", acquired.policy_base_sha, acquired.head_sha
        )
    block = removal_ledger.result_block(report, ledger)
    return block, spec_review.render_removed_note(block["items"])


def _emit_queue(status: str, text: str) -> None:
    print(f"loadout-review: stage=queue status={status} {text}", file=sys.stderr, flush=True)


def _queue_command(args: argparse.Namespace, *, config_root) -> int:
    """`queue` and `queue run`."""
    if args.queue_command is None:
        try:
            review_queue.print_queue(config_root=config_root)
        except review_queue.SettingError as exc:
            print(f"loadout-review: {exc}", file=sys.stderr)
            return EXIT_PROFILE_INVALID
        return EXIT_OK
    command = args.command_argv[1:] if args.command_argv[:1] == ["--"] else args.command_argv
    if not command:
        print("loadout-review: queue run needs a command after --", file=sys.stderr)
        return EXIT_USAGE
    try:
        code = review_queue.run_queued(
            command, label=args.label, key=args.key, say=_emit_queue, config_root=config_root
        )
    except review_queue.StillQueued as exc:
        print(f"loadout-review: {exc}; the command was not started", file=sys.stderr)
        return EXIT_QUEUE_NOT_STARTED
    except (*review_queue.SettingError, OSError) as exc:
        print(f"loadout-review: {command[0]!r} could not be started: {exc}", file=sys.stderr)
        return EXIT_QUEUE_COMMAND_UNSTARTABLE
    if code in _QUEUE_RESERVED_CODES:
        print(f"loadout-review: the command exited {code}", file=sys.stderr)
        return EXIT_QUEUE_COMMAND_CODE
    return code


def _queued_outcome(queued: review_queue.StillQueued) -> RunOutcome:
    return RunOutcome(
        EXIT_RESUME,
        RESULT_RESUME,
        {
            "result": RESULT_RESUME,
            "position": queued.position,
            "holders": queued.holders,
            "waited_seconds": round(queued.waited, 1),
            "detail": str(queued),
            "action": "run the identical command again",
        },
        [],
    )


def _run_command(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    repo_path: Path,
    token_provider,
    opener,
    config_root,
    run_root,
    runner,
    identity: Identity | None = None,
    place: Held,
) -> int:
    try:
        temp_parent = staging_temp_parent(identity)
    except AttestationError as exc:
        _fail(f"attested-identity resolution FAILED -- {exc}", EXIT_CALLER_INVOKER_MISMATCH)
    profile_name = args.profile or caller
    try:
        profile: ReviewProfile = load_review_profile(
            profile_name, config_root=config_root, repo_root=repo_path
        )
    except ReviewProfileError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)

    since_head, prior_findings = _load_prior_review(args, owner=owner, repo=repo)
    resolutions = _load_resolutions(args.resolved_findings)
    justification, call_sites_note, ledger = _run_spec_inputs(args, config_root)
    # Read before any model is called, so a bad evaluator setting costs nothing.
    try:
        evaluation = context_from_config(config_root)
        # Only `run` states repo profile findings, so only `run` reads these
        # settings: a malformed one must never reach the merge gate's evaluator setup.
        evaluation = dataclasses.replace(
            evaluation, profile_settings=load_profile_settings(config_root)
        )
    except (EvaluateError, ProfileFormatError) as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)

    # Before the pull request is read, so that a long wait leaves neither a stale
    # head nor an expired token, and a call that ends queued asks the host nothing.
    out = args.out or resolve_run_root(run_root, config_root)
    try:
        review_queue.take_place(
            place,
            key=review_queue.place_key(
                "review", caller, profile_name, platform, f"{owner}/{repo}", str(args.pr),
                str(Path(out).resolve()), since_head,
            ),
            shown={"repo": f"{owner}/{repo}", "pull_request": str(args.pr)},
            say=_emit_queue,
            config_root=config_root,
        )
    except review_queue.SettingError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    except review_queue.StillQueued as queued:
        return _report_outcome(_queued_outcome(queued))

    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    acquired = _fetch_acquired(backend, args, owner=owner, repo=repo)

    # An unusable head SHA must never become a path segment, so it is refused
    # here, before any run directory is derived from it or touched.
    refused = unusable_acquire_outcome(acquired, emit=_emit_stage)
    if refused is not None:
        return _report_outcome(refused)
    # Policy is read at the revision the PR merges into. A delta review replaces
    # the acquired base with the last reviewed head, which is not that revision,
    # so the PR's own base and the host's repository record are taken here.
    evaluation = dataclasses.replace(
        evaluation,
        policy_base_sha=acquired.policy_base_sha,
        visibility=acquired.repo_visibility,
        policy_reader=_policy_reader(args, backend, owner=owner, repo=repo),
        ruling_scope=_ruling_scope(args, owner=owner, repo=repo),
    )

    # Taken before a delta narrows `acquired`: the classification is of the whole
    # pull request, never of the slice since the last reviewed head.
    changed_paths = changeset_paths.from_acquired(acquired)
    removed_behaviour, removed_note = _removed_behaviour(
        acquired, evaluation.policy_reader, [entry.path for entry in changed_paths], ledger
    )
    changeset = ChangesetInput(
        changed=tuple(changed_paths),
        earlier_rejection=earlier_verdicts_reader(
            backend, owner=owner, repo=repo, pr_number=args.pr
        ),
        justification=justification,
    )

    delta = None
    delta_stage = None
    unknown_resolutions = tuple(r.ref for r in resolutions)
    if since_head is not None:
        resolution = resolve_delta(backend, acquired, since_head, prior_findings, resolutions)
        acquired, delta = resolution.acquired, resolution.context
        delta_stage = resolution.stage_fields()
        unknown_resolutions = resolution.unknown_resolutions
        if delta is None:
            print(
                f"loadout-review: delta review not used ({resolution.reason}): "
                f"{resolution.detail}; reviewing the full diff",
                file=sys.stderr,
            )

    delta_since = delta.since_head if delta is not None else None
    run_dir = (
        Path(args.out)
        if args.out
        else default_run_dir(
            resolve_run_root(run_root, config_root), owner, repo, args.pr,
            acquired.head_sha, delta_since,
        )
    )
    try:
        create_private_dir(run_dir)
        bind_run_dir(run_dir, owner, repo, args.pr, acquired.head_sha, delta_since)
    except OSError as exc:
        _fail(f"cannot prepare the run directory {str(run_dir)!r}: {exc}", EXIT_RUN_BLOCKED)
    # Rewritten on every invocation (resumed and delta runs included) from the
    # fetch that fixed this run's head, so it can never describe an older head
    # than findings.json.
    try:
        write_pr_record(run_dir, acquired, platform)
    except OSError as exc:
        _fail(f"cannot write the PR record in {str(run_dir)!r}: {exc}", EXIT_RUN_BLOCKED)

    _warn_unknown_resolutions(unknown_resolutions)
    kwargs = {"runner": runner} if runner is not None else {}
    outcome = run_review(
        acquired, profile, run_dir, emit=_emit_stage, delta=delta, delta_stage=delta_stage,
        unknown_resolutions=unknown_resolutions if args.resolved_findings is not None else None,
        evaluation=evaluation,
        changeset=changeset,
        call_sites_note=call_sites_note,
        removed_note=removed_note,
        removed_behaviour=removed_behaviour,
        temp_parent=temp_parent,
        **kwargs,
    )
    return _report_outcome(outcome)


def _report_outcome(outcome: RunOutcome) -> int:
    payload = dict(outcome.payload)
    payload["stages"] = outcome.stages
    print(json.dumps(payload))
    if outcome.result == RESULT_BLOCKED:
        print(
            f"loadout-review: blocked at stage {payload.get('stage')!r}: "
            f"{payload.get('reason')}: {payload.get('detail')}",
            file=sys.stderr,
        )
    return outcome.exit_code


def _load_findings(
    path: str, **kwargs: Any
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """``_parse_findings`` of the file at *path*."""
    label = f"findings file {path!r}"
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        _fail(f"cannot read {label}: {exc}", EXIT_FINDINGS_INVALID)
    return _parse_findings(raw, label=label, **kwargs)


def _parse_findings(
    raw: bytes,
    *,
    label: str,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha_arg: str | None,
    head_flag: str,
    meta: dict[str, Any] | None = None,
    carry_spec_tag: bool = False,
    carry_class: bool = True,
    carry_added: bool = False,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Parse a findings document (a `run` output or a bare array) for this PR and
    return its head SHA, its findings, and the run evidence (commit range and
    engines) a `run` output records, validated by the shared findings
    contract. Severity is optional and matched ignoring case, since a person
    may have edited the file; messages are kept whole; each finding's facts are
    carried for the evaluator. A bare array has no run record, so its evidence
    is empty. When *meta* is given, the base revision the run read policy from
    (``policy_base_sha``) is stored in it when the file records a valid one, and
    so is the file's ``chunks`` array as read (None when it has none).
    With *carry_spec_tag* every finding must carry exactly one spec tag, which
    is kept. With *carry_class* a finding's defect_class and class_fix are kept;
    without it they are dropped, which is what a deployment that states no
    classes gets even from a findings file that carries them. With *carry_added*,
    which only `post` sets, the mark of a reviewer-added finding is kept."""
    evidence: dict[str, Any] = {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail(f"cannot read {label}: {exc}", EXIT_FINDINGS_INVALID)
    if isinstance(data, dict):
        head_sha = data.get("head_sha")
        findings = data.get("findings")
        owner_repo = f"{data.get('owner')}/{data.get('repo')}"
        # Compared against the parsed owner/repo, not the raw argument, so a
        # padded --repo value that acquire accepted is not rejected here.
        requested = f"{owner}/{repo}"
        if owner_repo.lower() != requested.lower() or data.get("pr_number") != pr_number:
            _fail(
                f"{label} is for {owner_repo}#{data.get('pr_number')}, "
                f"but {requested}#{pr_number} was requested",
                EXIT_FINDINGS_INVALID,
            )
        if head_sha_arg is not None and head_sha_arg != head_sha:
            _fail(
                f"{head_flag} {head_sha_arg} conflicts with the head SHA {head_sha} recorded "
                f"in the {label}; drop {head_flag} or regenerate the findings",
                EXIT_FINDINGS_INVALID,
            )
        evidence = evidence_from_document(data)
        recorded_base = data.get("policy_base_sha")
        if meta is not None and isinstance(recorded_base, str) and FULL_SHA_RE.match(recorded_base):
            meta["policy_base_sha"] = recorded_base
        if meta is not None:
            # Kept as read: the review record validates what it copies, and a
            # file from an earlier release has no spans in it.
            meta["chunks"] = data.get("chunks")
        resolved = data.get(KEY_RESOLVED)
        if resolved:
            evidence[KEY_RESOLVED] = resolved
    else:
        head_sha = head_sha_arg
        findings = data
    if not isinstance(head_sha, str) or not FULL_SHA_RE.match(head_sha):
        _fail(
            "the findings head SHA is missing or not 40 lowercase hex characters "
            f"(a bare findings array needs {head_flag})",
            EXIT_FINDINGS_INVALID,
        )
    if not isinstance(findings, list):
        _fail(f"findings in {label} must be a JSON array", EXIT_FINDINGS_INVALID)
    validated: list[dict[str, Any]] = []
    for position, item in enumerate(findings, start=1):
        try:
            validated.append(
                validate_finding(
                    item, position, lenient_severity=True, truncate_message=False,
                    carry_fingerprint=True, carry_facts=True, carry_spec_tag=carry_spec_tag,
                    carry_class=carry_class, carry_passes=True, carry_added=carry_added,
                )
            )
        except InvalidReplyError as exc:
            _fail(str(exc), EXIT_FINDINGS_INVALID)
    return head_sha, validated, evidence


def _parse_dropped(raw: bytes, *, label: str) -> list[dict[str, Any]]:
    """Parse the dropped document: an array of dropped candidates, or an object
    holding one under 'dropped'. Field validation (types, one-line fields, no
    fence syntax) is the fence state validator's, run with the rest of the
    evidence before any I/O; this only settles the document's shape."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail(f"cannot read {label}: {exc}", EXIT_FINDINGS_INVALID)
    if isinstance(data, dict):
        data = data.get(KEY_DROPPED)
    if not isinstance(data, list):
        _fail(
            f"{label} must be a JSON array of dropped candidates "
            "(or an object with a 'dropped' array)",
            EXIT_FINDINGS_INVALID,
        )
    return data


def _load_resolutions(path: str | None) -> list[Resolution]:
    if path is None:
        return []
    try:
        return load_resolutions(path)
    except ResolutionsError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)


def _parse_resolutions(raw: bytes | None, *, label: str) -> list[Resolution]:
    if raw is None:
        return []
    try:
        return read_resolutions(raw, label=label)
    except ResolutionsError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)


def _parse_state(
    raw: bytes, *, label: str, head_sha: str, review_status: str
) -> dict[str, Any]:
    """Parse the structured findings state the caller supplies, refusing a key the
    verb derives itself and anything the fence would not take."""
    try:
        state = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail(f"cannot read {label}: {exc}", EXIT_FINDINGS_INVALID)
    if not isinstance(state, dict):
        _fail(f"{label} must be a JSON object", EXIT_FINDINGS_INVALID)
    derived = sorted(set(state) & set(EVIDENCE_KEYS))
    if derived:
        _fail(
            f"{label} carries {derived}, which this verb derives from the findings, the run "
            "record and --dropped; remove them from the state file",
            EXIT_FINDINGS_INVALID,
        )
    # Validated here as well as when the fence is built, so a bad state file
    # fails before any I/O instead of after the head re-check.
    try:
        normalize_findings_state(state, head_sha=head_sha, review_status=review_status)
    except ValueError as exc:
        _fail(f"{label}: {exc}", EXIT_FINDINGS_INVALID)
    return state


def _apply_caller_resolutions(
    findings: list[dict[str, Any]],
    evidence: dict[str, Any],
    resolutions: list[Resolution],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Take the findings the caller ruled resolved out of what is posted and
    list them, with the caller's reason, beside the resolved entries the run
    already recorded. A ruling the run already applied is not unknown."""
    if not resolutions:
        return findings, evidence
    remaining, ruled, unknown = split_resolved(findings, resolutions)
    recorded = evidence.get(KEY_RESOLVED, [])
    if not isinstance(recorded, list):
        # Left as is: the evidence validation that follows refuses it.
        return findings, evidence
    if unknown:
        pending = [r for r in resolutions if r.ref in unknown]
        _, _, unknown = split_resolved([e for e in recorded if isinstance(e, dict)], pending)
    _warn_unknown_resolutions(unknown)
    entries = [resolved_entry(f, BY_CALLER, r.reason) for f, r in ruled]
    if entries:
        evidence = {**evidence, KEY_RESOLVED: [*recorded, *entries]}
    return remaining, evidence


def _warn_unknown_resolutions(refs) -> None:
    for ref in refs:
        print(
            f"loadout-review: warning: resolved-findings entry {ref!r} matches no prior "
            "finding; ignored",
            file=sys.stderr,
        )


def _load_prior_review(
    args: argparse.Namespace, *, owner: str, repo: str
) -> tuple[str | None, list[dict[str, Any]]]:
    """The caller's own last verdict for delta mode: its head and the findings
    it posted. (None, []) when the caller asked for a full review."""
    if args.prior_findings is None:
        if args.prior_head_sha is None:
            return None, []
        if not FULL_SHA_RE.match(args.prior_head_sha):
            _fail(
                "--prior-head-sha must be 40 lowercase hex characters, "
                f"got {args.prior_head_sha!r}",
                EXIT_USAGE,
            )
        return args.prior_head_sha, []
    head_sha, findings, _ = _load_findings(
        args.prior_findings, owner=owner, repo=repo, pr_number=args.pr,
        head_sha_arg=args.prior_head_sha, head_flag="--prior-head-sha",
    )
    for position, finding in enumerate(findings, start=1):
        if finding["severity"] is None:
            _fail(
                f"prior finding {position} has no severity; a delta review needs each "
                "open finding's severity to carry it forward",
                EXIT_FINDINGS_INVALID,
            )
    return head_sha, findings


def _check_base_sha_flag(args: argparse.Namespace) -> None:
    """--base-sha is accepted for compatibility; it is never a policy source,
    but a malformed value is still a usage error."""
    if args.base_sha is not None and not FULL_SHA_RE.match(args.base_sha):
        _fail(
            f"--base-sha must be 40 lowercase hex characters, got {args.base_sha!r}",
            EXIT_USAGE,
        )


def _policy_base_for_post(
    args: argparse.Namespace, recorded: str | None, live_base: str | None
) -> str | None:
    """The base revision policy is read from: the PR's live base as the host
    reports it, the rule the merge gate applies. The findings file and
    --base-sha are the caller's inputs and are never a policy source; one that
    differs from the live base is named on stderr and not used. None (the host
    gave no usable base) leaves the verdict DEGRADED."""
    if live_base is None or not FULL_SHA_RE.match(live_base):
        return None
    for label, supplied in (
        (f"the policy base recorded in the {staged_inputs.input_label('findings')}", recorded),
        ("--base-sha", args.base_sha),
    ):
        if supplied is not None and supplied != live_base:
            print(
                f"loadout-review: notice: {label} is {supplied}, but the live PR base is "
                f"{live_base}; policy is read at the live base (the base moved since the "
                "review ran, or the input is wrong)",
                file=sys.stderr,
            )
    return live_base


def _unsafe_status_message(status: str, verdict: Verdict, reasons: list[str]) -> str:
    listed = "; ".join(reasons[:3]) + ("; ..." if len(reasons) > 3 else "")
    return (
        f"--status {status} contradicts the computed verdict {verdict.outcome}"
        + (f" ({listed})" if listed else "")
        + ". The verdict is computed from the findings' facts, the stakes and the policy at "
        "the base revision; it cannot be posted as clean. Fix the findings, or rule on them "
        "in the base branch's dispositions, then run the review again. A finding you judge "
        "not to be a defect of this change is not cleared by its severity or rule_id label: "
        "state its facts completely (a low-risk category, reachable no, impact none), or "
        "list it in --dropped with its reason"
    )


def _spec_inputs(
    args: argparse.Namespace, config_root, coverage_raw: bytes | None
) -> tuple[dict[str, Any], spec_review.SpecFacts] | tuple[None, None]:
    """The spec hash and coverage a `post` carries, with the facts of the spec
    they name; ``(None, None)`` when it was given neither. They are given
    together; the spec must be in the specs store and verify against its hash,
    and the coverage must mark each of its acceptance criteria exactly once.
    Checked before any host call."""
    if args.spec_hash is None and coverage_raw is None:
        return None, None
    if args.spec_hash is None or coverage_raw is None:
        _fail("--spec-hash and --spec-coverage must be given together", EXIT_USAGE)
    if not is_spec_hash(args.spec_hash):
        _fail(
            f"--spec-hash must be 64 lowercase hex characters, got {args.spec_hash!r}", EXIT_USAGE
        )
    try:
        facts = spec_review.load_spec_facts(args.spec_hash, config_root=config_root)
    except spec_review.SpecReviewError as exc:
        _fail(str(exc), EXIT_SPEC_UNAVAILABLE)
    try:
        coverage = spec_review.parse_coverage(
            coverage_raw, facts.criterion_ids, label=staged_inputs.input_label("spec_coverage")
        )
    except spec_review.SpecReviewError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)
    return {KEY_SPEC_HASH: args.spec_hash, KEY_SPEC_COVERAGE: coverage}, facts


def _parse_reason(raw: bytes, *, label: str) -> str:
    """The reason text of *raw*, one trailing newline removed."""
    try:
        # Universal newlines, as a text-mode read of the file staged from would give.
        text = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8").read()
    except UnicodeDecodeError as exc:
        _fail(f"cannot read {label}: {exc}", EXIT_USAGE)
    return text.removesuffix("\n")


def _reject_reason(
    inline: str | None, staged: bytes | None, facts: spec_review.SpecFacts | None
) -> str | None:
    """The checked reason the reviewer rejects the docs-only justification, or
    None when it does not. A rejection needs a justification to reject."""
    flag, text = "--reject-justification", inline
    if staged is not None:
        if text is not None:
            _fail(
                "--reject-justification and --reject-justification-file cannot be combined",
                EXIT_USAGE,
            )
        label = staged_inputs.input_label("reject_justification")
        flag = f"--reject-justification-file ({label})"
        text = _parse_reason(staged, label=label)
    if text is None:
        return None
    try:
        reason = check_reason(text)
    except DocsOnlyError as exc:
        _fail(f"{flag}: {exc}", EXIT_USAGE)
    if facts is None or facts.docs_only_justification is None:
        _fail(
            f"{flag} needs a --spec-hash spec that carries a docs-only "
            "justification; this review has none to reject",
            EXIT_USAGE,
        )
    return reason


def _docs_only_decision(
    args: argparse.Namespace,
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    token_provider,
    opener,
    live_pr: AcquiredPr,
    policy,
    policy_base_sha: str | None,
    spec_fields: dict[str, Any] | None,
    facts: spec_review.SpecFacts | None,
    reject_reason: str | None,
) -> DocsOnlyDecision:
    """Whether this post takes the lighter docs-only path, from the one
    classification every review shares and the spec's justification."""
    classification = classify_with_policy(
        changeset_paths.from_acquired(live_pr), policy, policy_base_sha
    )
    justification = facts.docs_only_justification if facts is not None else None
    spec_hash = spec_fields[KEY_SPEC_HASH] if spec_fields is not None else None
    earlier = unreadable = None
    # Earlier verdicts matter only when the lighter path is otherwise open.
    if classification.is_docs_only and justification and reject_reason is None:
        reader = earlier_verdicts_reader(
            _build_acquire_backend(
                args, owner=owner, repo=repo, caller=caller, platform=platform,
                token_provider=token_provider, opener=opener,
            ),
            owner=owner, repo=repo, pr_number=args.pr,
        )
        try:
            earlier = reader()
        except DocsOnlyError as exc:
            unreadable = str(exc)
    try:
        return decide(
            classification,
            spec_hash=spec_hash,
            justification=justification,
            reject_reason=reject_reason,
            earlier_rejection=earlier,
            earlier_unreadable=unreadable,
        )
    except DocsOnlyError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)


def _spec_fence_fields(
    spec_fields: dict[str, Any] | None, findings: list[dict[str, Any]]
) -> dict[str, Any]:
    """The spec fields of the verdict fence for *findings*: the hash, the tag of
    each finding and the coverage. Empty when the review has no spec."""
    if spec_fields is None:
        return {}
    return {**spec_fields, KEY_SPEC_TAGS: spec_review.tags_for_fence(findings)}


def _post_churn(
    args: argparse.Namespace,
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    token_provider,
    opener,
    login: Any,
    head_sha: str,
    verdict: Verdict,
    escalation_round: int,
    churn_count: str,
    spec_facts: spec_review.SpecFacts | None,
    classes: dict[tuple[str, str], tuple[str, str | None]] | None = None,
) -> dict[str, Any]:
    """The churn object of a post that has landed. Advisory: whatever goes wrong
    reading the host is reported inside the object, never as a failed post."""
    try:
        backend = _build_acquire_backend(
            args, owner=owner, repo=repo, caller=caller, platform=platform,
            token_provider=token_provider, opener=opener,
        )
    except ReviewCliError as exc:
        return churn_report.unavailable(escalation_round, str(exc))
    return churn_after_post(
        backend,
        owner=owner, repo=repo, pr_number=args.pr,
        login=login if isinstance(login, str) else None,
        head_sha=head_sha,
        blocking={(item.rule_id, item.file) for item in verdict.blocking},
        escalation_round=escalation_round,
        spec=churn_report.spec_quote(spec_facts),
        classes=classes,
        churn_count=churn_count,
    )


def _post_ratio(
    args: argparse.Namespace,
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    token_provider,
    opener,
    profile,
    base_sha: str,
    head_sha: str,
) -> dict[str, Any]:
    """``{"ratio": <object>}`` for the ``guidance`` of a post that has landed, or
    ``{"ratio": None, "ratio_unavailable": <reason>}`` when the host compare
    cannot be read. Advisory: it never fails the post."""
    try:
        backend = _build_acquire_backend(
            args, owner=owner, repo=repo, caller=caller, platform=platform,
            token_provider=token_provider, opener=opener,
        )
    except ReviewCliError as exc:
        return {"ratio": None, "ratio_unavailable": str(exc)}
    ratio = changeset_ratio_source.from_host(
        backend, profile, owner=owner, repo=repo, base_sha=base_sha, head_sha=head_sha
    )
    if ratio["ratio"] == "unavailable":
        return {"ratio": None, "ratio_unavailable": ratio["reason"]}
    return {"ratio": ratio}


def _own_login(caller: str, platform: str) -> str:
    try:
        return resolve_declared_role(caller, platform).login
    except ReviewerLoginNotConfiguredError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)


def _open_command(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
    config_root,
) -> int:
    """`open`: the role's own open findings at the PR's current head, read-only."""
    login = _own_login(caller, platform)
    live = _acquire(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    try:
        found = read_open_findings(
            backend, owner=owner, repo=repo, pr_number=args.pr, login=login, head_sha=live.head_sha
        )
        withheld = read_open_withheld(
            backend, owner=owner, repo=repo, pr_number=args.pr, login=login, reviewer=caller,
            head_sha=live.head_sha,
        )
    except ClearanceError as exc:
        _fail(str(exc), EXIT_ACQUIRE_FAILED)
    held = [
        {
            "id": withheld_id,
            "comment_id": comment_id,
            **withheld_candidate(
                config_root=config_root, head_sha=live.head_sha, comment_id=comment_id,
                withheld_id=withheld_id,
            ),
        }
        for comment_id, withheld_id in withheld
    ]
    print(render_open(login, args.pr, live.head_sha, found, held))
    return EXIT_OK


def _clearance_state(
    args: argparse.Namespace,
    state: dict[str, Any],
    open_findings: list[dict[str, str]],
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    head_sha: str,
    token_provider,
    opener,
) -> dict[str, Any]:
    """*state* with the cleared_claims `--clear` asks for added, each validated
    against the role's own open findings at *head_sha* read from the host. With
    no `--clear` the same state is returned and the host is not read."""
    if not args.clear:
        return state
    login = _own_login(caller, platform)
    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    try:
        held = read_open_findings(
            backend, owner=owner, repo=repo, pr_number=args.pr, login=login, head_sha=head_sha
        )
        claims = clearance_claims(
            [(finding_id, reason) for finding_id, reason in args.clear],
            held,
            head_sha=head_sha,
            still_open_ids=[entry["id"] for entry in open_findings],
        )
    except ClearanceError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)
    merged = {**state, KEY_CLEARED_CLAIMS: [*state.get(KEY_CLEARED_CLAIMS, []), *claims]}
    try:
        normalize_findings_state(merged, head_sha=head_sha, review_status="blocking")
    except ValueError as exc:
        _fail(f"--clear: {exc}", EXIT_FINDINGS_INVALID)
    return merged


def _settled_withheld(
    args: argparse.Namespace,
    *,
    owner: str,
    repo: str,
    caller: str,
    platform: str,
    head_sha: str,
    token_provider,
    opener,
    config_root,
) -> list[dict[str, Any]]:
    """What `--settle-withheld` asks for, each checked against the ids the role's
    own fences at *head_sha* leave open, with the candidate from the local record
    when it can be read. With none asked for the host is not read."""
    if not args.settle_withheld:
        return []
    login = _own_login(caller, platform)
    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    try:
        held = {
            withheld_id: comment_id
            for comment_id, withheld_id in read_open_withheld(
                backend, owner=owner, repo=repo, pr_number=args.pr, login=login,
                reviewer=caller, head_sha=head_sha,
            )
        }
        requests = check_settlements(args.settle_withheld, list(held))
    except (ClearanceError, WithheldError) as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)
    return [
        {
            "id": withheld_id,
            "reason": reason,
            "comment_id": held[withheld_id],
            **withheld_candidate(
                config_root=config_root, head_sha=head_sha, comment_id=held[withheld_id],
                withheld_id=withheld_id,
            ),
        }
        for withheld_id, reason in requests
    ]


def _stage_command(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
) -> int:
    """`stage`: head copies of the PR's changed files under --out, with a manifest.
    The output path is judged before the host is read, so a refusal writes nothing."""
    try:
        directory = head_stage.check_out_dir(args.out)
    except head_stage.StageRefusedError as exc:
        _fail(str(exc), stage_verbs.EXIT_REFUSED)
    manifest_path, manifest = _pin_and_stage(
        args, caller, owner=owner, repo=repo, platform=platform,
        token_provider=token_provider, opener=opener, directory=directory,
    )
    payload: dict[str, Any] = {
        "result": "staged",
        "manifest": str(manifest_path),
        "head_sha": manifest["head_sha"],
        "staged": len(manifest["files"]),
        "deleted": len(manifest["deleted"]),
        "missing": len(manifest["missing"]),
    }
    if "staging_gap" in manifest:
        payload["staging_gap"] = manifest["staging_gap"]
    print(json.dumps(payload))
    return EXIT_OK


def _pin_and_stage(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
    directory: Path,
) -> tuple[Path, dict[str, Any]]:
    """Read the PR's head once from the host and write its head copies and manifest
    under *directory* (a path `head_stage.check_out_dir` accepted). A staging gap is
    named on stderr and never changes the outcome. Shared by `stage` and `procedure`."""
    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    if not isinstance(backend, PolicyFileBackend):
        _fail(
            f"the {platform} acquisition backend cannot read file contents at a revision",
            EXIT_ACQUIRE_FAILED,
        )
    acquired = _fetch_acquired(backend, args, owner=owner, repo=repo)
    try:
        manifest_path, manifest = head_stage.stage_head(
            backend, acquired, directory=directory, repo=args.repo.strip(), platform=platform
        )
    except head_stage.StageHeadError as exc:
        _fail(str(exc), EXIT_ACQUIRE_FAILED)
    except OSError as exc:
        _fail(f"cannot write the stage under {str(directory)!r}: {exc}", EXIT_ACQUIRE_FAILED)
    if "staging_gap" in manifest:
        print(
            f"loadout-review: staging gap: {manifest['staging_gap']['reason']}",
            file=sys.stderr,
        )
    return manifest_path, manifest


def _procedure_command(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
    config_root,
) -> int:
    """`procedure`: stage the PR's head and print the review steps as command lines.
    Every input is judged before the host is read, so a refusal writes nothing."""
    role, repo_arg = args.role.strip(), args.repo.strip()
    if not role:
        _fail("--role must not be empty", EXIT_USAGE)
    base_url = args.git_host_base_url
    try:
        procedure.check_printable(
            {
                "--role": role,
                "--repo": repo_arg,
                "--out": args.out,
                **({"--scanner-input": args.scanner_input} if args.scanner_input else {}),
                **({"--git-host-base-url": base_url} if base_url else {}),
            }
        )
        procedure.check_not_option(
            {
                "--role": role,
                "--repo": repo_arg,
                **({"--scanner-input": args.scanner_input} if args.scanner_input else {}),
                **({"--git-host-base-url": base_url} if base_url else {}),
            }
        )
        procedure.check_scanner_input(
            args.scanner_input, args.spec_hash, Path(args.out).expanduser().resolve()
        )
    except procedure.ProcedureInputError as exc:
        _fail(str(exc), EXIT_USAGE)
    _spec_facts_of_flag(args, config_root)
    try:
        out = head_stage.check_out_dir(args.out)
    except head_stage.StageRefusedError as exc:
        _fail(str(exc), stage_verbs.EXIT_REFUSED)
    stage_dir = out / procedure.STAGE_DIR_NAME
    manifest_path, manifest = _pin_and_stage(
        args, caller, owner=owner, repo=repo, platform=platform,
        token_provider=token_provider, opener=opener, directory=stage_dir,
    )
    inputs = procedure.ProcedureInputs(
        role=role,
        repo=repo_arg,
        pr=args.pr,
        platform=platform,
        head_sha=manifest["head_sha"],
        stage_dir=stage_dir,
        work_dir=out / procedure.WORK_DIR_NAME,
        spec_hash=args.spec_hash,
        scanner_input=args.scanner_input,
        git_host_base_url=base_url,
    )
    try:
        procedure.create_work_area(inputs)
    except OSError as exc:
        _fail(
            f"cannot create the work directory {str(inputs.work_dir)!r}: {exc}",
            EXIT_ACQUIRE_FAILED,
        )
    payload: dict[str, Any] = {
        "result": "procedure",
        "role": role,
        "repo": repo_arg,
        "pr": args.pr,
        "platform": platform,
        "head_sha": manifest["head_sha"],
        "manifest": str(manifest_path),
        "work_dir": str(inputs.work_dir),
        "spec_hash": args.spec_hash,
        "files": procedure.work_files(inputs),
        "records_input": procedure.records_input(),
        "lines": procedure.build_lines(inputs),
    }
    if "staging_gap" in manifest:
        payload["staging_gap"] = manifest["staging_gap"]
    print(json.dumps(payload))
    return EXIT_OK


def _churn_command(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
    config_root,
) -> int:
    """`churn`: the churn object from the role's own posted fences, read-only."""
    try:
        escalation_round = load_escalation_round(args.profile or caller, config_root=config_root)
        churn_count = load_churn_count(args.profile or caller, config_root=config_root)
    except ReviewProfileError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    try:
        class_settings = load_class_settings(args.profile or caller, config_root=config_root)
    except ReviewProfileError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    facts = _spec_facts_of_flag(args, config_root)
    try:
        login = resolve_declared_role(caller, platform).login
    except ReviewerLoginNotConfiguredError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    try:
        report, head, guidance = churn_on_demand(
            backend, owner=owner, repo=repo, pr_number=args.pr, login=login,
            escalation_round=escalation_round, spec=churn_report.spec_quote(facts),
            with_classes=class_settings.defect_class, churn_count=churn_count,
        )
    except ChurnLedgerError as exc:
        _fail(str(exc), EXIT_ACQUIRE_FAILED)
    print(
        json.dumps(
            {
                "result": "churn",
                "pr_number": args.pr,
                "reviewer_login": login,
                "head_sha": head,
                "churn": report,
                **({KEY_GUIDANCE: guidance} if guidance is not None else {}),
            }
        )
    )
    return EXIT_OK


def _parse_scanner_input_arg(raw: bytes | None, head_sha: str) -> ScannerInput | None:
    """The staged scanner input for the reviewed head, or None when none was
    staged. Refused before any host call when unreadable, malformed or stamped
    for another head."""
    if raw is None:
        return None
    try:
        return read_scanner_input(
            raw, reviewed_head=head_sha, label=staged_inputs.input_label("scanner_input")
        )
    except ScannerInputError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)


def _ingest_scanner_hits(
    scanner_input: ScannerInput,
    live_pr: AcquiredPr,
    findings: list[dict[str, Any]],
    policy: PolicySource,
) -> Ingestion:
    """Classify the hits against the diff the host serves for the live head,
    which post has just confirmed is the reviewed head. The category of a
    scanner's hits comes from *policy*, read at the base revision; a profile
    that is missing or unreadable names none, so every hit stays in the floor."""
    profile = policy.repo_profile
    categories = dict(profile.scanner_categories) if profile is not None else {}
    try:
        return ingest(scanner_input, live_pr.diff_text, findings, categories)
    except DiffUnreadableError as exc:
        _fail(
            f"cannot classify the scanner hits against the pull request's changed lines: {exc}",
            EXIT_ACQUIRE_FAILED,
        )


def _pin_to_diff(added: list[dict[str, Any]], live_pr: AcquiredPr) -> None:
    """Hold each reviewer-added finding to the diff the host serves for the head
    just confirmed, and give it the fingerprint of the line it points at. One on a
    line the diff does not show stops the post."""
    try:
        unshown = reviewer_added.pin_to_diff(added, live_pr.diff_text)
    except DiffUnreadableError as exc:
        _fail(
            f"cannot check the added findings against the pull request's diff: {exc}",
            EXIT_ACQUIRE_FAILED,
        )
    if unshown:
        _fail(
            "an added finding must be on a line the diff shows inside a hunk, added or "
            f"unchanged: {'; '.join(unshown)}",
            EXIT_FINDINGS_INVALID,
        )


def _post_command(
    args: argparse.Namespace,
    caller: str,
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
    identity_provider,
    config_root,
    identity: Identity | None = None,
) -> int:
    """`post`: its input files come only from the set `stage-inputs` staged for this
    caller, repository and pull request, checked against the manifest. The readers
    below parse those verified bytes; none of them opens a file for an input."""
    refusal = staged_inputs.named_path_refusal(args)
    if refusal is not None:
        _fail(refusal, EXIT_USAGE)
    stage_env = staging_kwargs(identity).get("env") if identity is not None else None
    try:
        inputs = staged_inputs.load_staged_inputs(caller, f"{owner}/{repo}", args.pr, env=stage_env)
    except staged_inputs.StagedInputError as exc:
        _fail(str(exc), EXIT_INPUT_NOT_STAGED)
    code = _post_staged(
        args, caller, inputs, owner=owner, repo=repo, platform=platform,
        token_provider=token_provider, opener=opener, identity_provider=identity_provider,
        config_root=config_root, identity=identity,
    )
    if code == EXIT_OK:
        # Consumed like the staged review body: a post that did not land keeps its set.
        staged_inputs.remove_staged_inputs(caller, f"{owner}/{repo}", args.pr, env=stage_env)
    return code


def _post_staged(
    args: argparse.Namespace,
    caller: str,
    inputs: Mapping[str, bytes],
    *,
    owner: str,
    repo: str,
    platform: str,
    token_provider,
    opener,
    identity_provider,
    config_root,
    identity: Identity | None = None,
) -> int:
    spec_fields, spec_facts = _spec_inputs(args, config_root, inputs.get("spec_coverage"))
    reject_reason = _reject_reason(
        args.reject_justification, inputs.get("reject_justification"), spec_facts
    )
    loaded_meta: dict[str, Any] = {}
    try:
        class_settings = load_class_settings(args.profile or caller, config_root=config_root)
    except ReviewProfileError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    head_sha, findings, evidence = _parse_findings(
        inputs["findings"], label=staged_inputs.input_label("findings"),
        owner=owner, repo=repo, pr_number=args.pr,
        head_sha_arg=args.head_sha, head_flag="--head-sha", meta=loaded_meta,
        carry_spec_tag=spec_fields is not None, carry_class=class_settings.defect_class,
        carry_added=True,
    )
    _check_base_sha_flag(args)
    # Read before anything is posted, so a bad setting costs nothing.
    try:
        escalation_round = load_escalation_round(args.profile or caller, config_root=config_root)
        churn_count = load_churn_count(args.profile or caller, config_root=config_root)
    except ReviewProfileError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    try:
        evaluation = context_from_config(config_root)
    except EvaluateError as exc:
        _fail(str(exc), EXIT_PROFILE_INVALID)
    # The review record keeps the entries as the reviewer gave them; only the
    # fence carries the read revision the tool computed.
    dropped_as_given: list[Any] | None = None
    if "dropped" in inputs:
        dropped_as_given = _parse_dropped(
            inputs["dropped"], label=staged_inputs.input_label("dropped")
        )
        dropped, unproven = annotate_dropped(dropped_as_given, head_sha)
        # Named, never refused: the drop is kept and the verdict is the one it
        # would be with every drop proven.
        for drop_id, read_at in unproven:
            print(
                f"loadout-review: notice: dropped {drop_id} is unproven "
                f"({f'read at {read_at}' if read_at else 'no read_at'}, not the reviewed head "
                f"{head_sha}); it is kept as a drop and the verdict is unchanged",
                file=sys.stderr,
            )
        if dropped:
            evidence = {**evidence, KEY_DROPPED: dropped}
    # Taken out of everything the comment is built from, before anything reads it.
    try:
        withheld = parse_withheld(
            inputs.get("withheld"), label=staged_inputs.input_label("withheld")
        )
    except WithheldError as exc:
        _fail(str(exc), EXIT_FINDINGS_INVALID)
    if not withheld.matches_findings(inputs["findings"], inputs.get("withheld")):
        _fail(
            f"the {staged_inputs.input_label('withheld')} is not the file the "
            f"{staged_inputs.input_label('findings')} states was written with it; run "
            f"{staged_inputs.STAGE_COMMAND} with the --findings and --withheld files that one "
            "`apply-drops` wrote",
            EXIT_INPUT_NOT_STAGED,
        )
    withheld = withheld.identified()
    findings = withheld.without(findings)
    # Taken before rulings and drops, so one a later step moves is checked too.
    added = [item for item in findings if item.get(KEY_REVIEWER_ADDED)]
    resolutions = _parse_resolutions(
        inputs.get("resolved_findings"), label=staged_inputs.input_label("resolved_findings")
    )
    findings, evidence = _apply_caller_resolutions(findings, evidence, resolutions)
    evidence = withheld.redact(evidence)
    # After the caller's rulings, so a finding ruled resolved is not reported as
    # overlapping, and before anything is evaluated or staged.
    findings = drop_overlapping(findings, evidence.get(KEY_DROPPED) or [])
    # The state and evidence below are checked as if the caller's status stood;
    # the computed status can only be stricter, and is checked again when the
    # fence is built.
    claimed_status = args.status or "blocking"

    state: dict[str, Any] = {}
    state_label = staged_inputs.input_label("state")
    if "state" in inputs:
        state = _parse_state(
            inputs["state"], label=state_label, head_sha=head_sha, review_status=claimed_status
        )
        if KEY_FINDINGS_OPEN in state:
            # Which findings are open is the computed blocking set, never a
            # list the caller types: a caller-held finding would hold a later
            # merge open that the evaluator says does not block, and a
            # finding left out would drop one that does.
            print(
                f"loadout-review: warning: {KEY_FINDINGS_OPEN} in the state file is ignored; "
                "the open findings are the ones the computed verdict blocks on",
                file=sys.stderr,
            )
            state = {k: v for k, v in state.items() if k != KEY_FINDINGS_OPEN}

    scanner_input = _parse_scanner_input_arg(inputs.get("scanner_input"), head_sha)
    unmatched = withheld.unmatched_hits(scanner_input)
    if unmatched:
        _fail(
            f"withheld candidate(s) {unmatched} of the {staged_inputs.input_label('withheld')} "
            "are scanner hits that the staged scanner input does not hold as they were "
            "withheld; run `apply-drops` again with the scanner input that is staged",
            EXIT_FINDINGS_INVALID,
        )
    if scanner_input is not None:
        if KEY_SCANNERS_RUN in state:
            _fail(
                f"{state_label} carries {KEY_SCANNERS_RUN!r}, which "
                "--scanner-input supplies; remove it from the state file",
                EXIT_FINDINGS_INVALID,
            )
        state = {**state, KEY_SCANNERS_RUN: scanner_input.scanners_run()}
        try:
            normalize_findings_state(state, head_sha=head_sha, review_status=claimed_status)
        except ValueError as exc:
            _fail(f"scanner input: {exc}", EXIT_FINDINGS_INVALID)

    # The evidence is validated for the same reason: a malformed dropped
    # candidate or a fence-shaped sequence fails here, before any I/O.
    sequences = failure_sequences_of(findings)
    try:
        normalize_findings_state(
            {
                **evidence,
                **({KEY_FAILURE_SEQUENCES: sequences} if sequences else {}),
                **_spec_fence_fields(spec_fields, findings),
            },
            head_sha=head_sha,
            review_status=claimed_status,
        )
    except ValueError as exc:
        _fail(f"findings evidence: {exc}", EXIT_FINDINGS_INVALID)

    def assert_head_unmoved() -> AcquiredPr:
        live = _acquire(
            args, owner=owner, repo=repo, caller=caller, platform=platform,
            token_provider=token_provider, opener=opener,
        )
        if live.head_sha != head_sha:
            _fail(
                f"the findings were produced for head {head_sha} but the PR head is now "
                f"{live.head_sha}; run the review again before posting",
                EXIT_STALE_HEAD,
            )
        return live

    live_pr = assert_head_unmoved()
    if added:
        _pin_to_diff(added, live_pr)
    policy_base = _policy_base_for_post(
        args, loaded_meta.get("policy_base_sha"), live_pr.policy_base_sha
    )

    # The verdict is computed here, from the facts in the findings file and the
    # host's and the base revision's own records, whatever an earlier `run`
    # wrote into that file: the file is the reviewer's, the policy is not.
    policy_backend = _build_acquire_backend(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener,
    )
    evaluation = dataclasses.replace(
        evaluation,
        policy_reader=HostPolicyReader(policy_backend, owner=owner, repo=repo),
        policy_base_sha=policy_base,
        visibility=live_pr.repo_visibility,
        ruling_scope=RulingScope(f"{owner}/{repo}", args.pr, ()),
    )
    # The required scanners are the user-level ones plus the repo gate's entry
    # for this role, read at the base revision: the set the merge gate uses.
    evaluation = with_repo_gate_scanners(evaluation, caller)
    if evaluation.gate_unread is not None:
        print(
            f"loadout-review: cannot read {TRACKED_GATE_RELATIVE_PATH} at the base revision "
            f"({evaluation.gate_unread}); its required scanners are unknown and only the "
            "user-level ones apply",
            file=sys.stderr,
        )
    scanners_run = state.get(KEY_SCANNERS_RUN)
    # Read once and shared: the docs allowlist and the evaluator's stakes come
    # from the same read of the base revision.
    policy = read_context_policy(evaluation)
    ingestion = Ingestion((), (), ())
    if scanner_input is not None:
        # Classified here, at the live head just confirmed equal to the reviewed
        # head, from the host's diff: the findings file, the dropped file and the
        # scanner file cannot set it, and an outside-range hit is not carried
        # into the findings the verdict is computed from. A scanner finding is
        # added before drops are applied, so --dropped removes it like any other.
        ingestion = withheld.without_hits(
            _ingest_scanner_hits(scanner_input, live_pr, findings, policy)
        )
        findings = drop_overlapping(
            merge_into(findings, ingestion), evidence.get(KEY_DROPPED) or []
        )
        if ingestion.outside_range:
            evidence = {**evidence, KEY_OUTSIDE_RANGE: list(ingestion.outside_range)}
            try:
                normalize_findings_state(
                    {KEY_OUTSIDE_RANGE: evidence[KEY_OUTSIDE_RANGE]},
                    head_sha=head_sha, review_status=claimed_status,
                )
            except ValueError as exc:
                _fail(f"scanner input: {exc}", EXIT_FINDINGS_INVALID)
    # Another candidate at the same place that was not withheld is the reviewer's
    # choice to post; the caller is told that the place shows.
    stability = evidence.get(KEY_STABILITY)
    for position, path, line in withheld.still_shown(
        findings,
        evidence.get(KEY_DROPPED) or [],
        evidence.get(KEY_RESOLVED) or [],
        evidence.get(KEY_OUTSIDE_RANGE) or [],
        stability.get(KEY_SEEN_IN_SOME_PASSES) or [] if isinstance(stability, Mapping) else [],
    ):
        print(
            f"loadout-review: notice: withheld candidate {position}: {path}:{line} is still "
            "shown in the comment, by another entry that is not withheld",
            file=sys.stderr,
        )
    docs_decision = _docs_only_decision(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener, live_pr=live_pr, policy=policy,
        policy_base_sha=evaluation.policy_base_sha, spec_fields=spec_fields, facts=spec_facts,
        reject_reason=reject_reason,
    )
    # On the lighter path only a finding that is or may be a secret is judged;
    # the rest are advisory and never reach the evaluator, so they can neither
    # block nor be held open. Every other post judges every finding.
    judged, advisory = (
        split_findings(findings) if docs_decision.lighter else (findings, [])
    )
    verdict = evaluate_findings(
        judged,
        head_sha,
        evaluation,
        expected_head=live_pr.head_sha,
        scanners_run=scanners_run if isinstance(scanners_run, list) else None,
        policy=policy,
    )
    verdict = withheld.judge(verdict)
    fence_fields = fence_evaluation_fields(verdict, evaluation)
    fence_fields[KEY_VERDICT_REASONS] = withheld.reasons(fence_fields[KEY_VERDICT_REASONS])
    if args.status is not None and is_unsafe_status(args.status, verdict):
        _fail(
            _unsafe_status_message(args.status, verdict, fence_fields[KEY_VERDICT_REASONS]),
            EXIT_FINDINGS_INVALID,
        )
    # A CLEAN outcome has no blocking finding, so nothing is held open and the
    # only thing that can still make the status blocking is the caller asking.
    status = "clean" if verdict.outcome == OUTCOME_CLEAN and args.status != "blocking" else "blocking"
    annotated = annotate_findings(judged, verdict)
    open_findings = findings_open_from_verdict(verdict, head_sha, judged)
    state = _clearance_state(
        args, state, open_findings, owner=owner, repo=repo, caller=caller, platform=platform,
        head_sha=head_sha, token_provider=token_provider, opener=opener,
    )
    settled = _settled_withheld(
        args, owner=owner, repo=repo, caller=caller, platform=platform, head_sha=head_sha,
        token_provider=token_provider, opener=opener, config_root=config_root,
    )
    holds_private = bool(withheld.entries or settled)
    fence_withheld = withheld.fence_object([item["id"] for item in settled])

    guidance = (
        class_guidance.build_guidance([*annotated, *advisory])
        if class_settings.defect_class
        else None
    )
    comment_guidance = (
        guidance
        if guidance is not None
        and (guidance[KEY_CLASSES] or guidance[KEY_TESTS])
        and class_settings.guidance_in_comment
        else None
    )

    def spec_note(item: dict[str, Any]) -> list[str]:
        # A scanner-made finding carries no spec tag and prints none.
        if spec_fields is None or KEY_SPEC_TAG not in item:
            return []
        return [f"spec tag: {item[KEY_SPEC_TAG]}"]

    def added_note(item: dict[str, Any]) -> list[str]:
        return [ADDED_NOTE] if item.get(KEY_REVIEWER_ADDED) else []

    def pass_note(item: dict[str, Any]) -> list[str]:
        if KEY_PASSES_SEEN not in item:
            return []
        return [f"raised by {item[KEY_PASSES_SEEN]} of {item[KEY_PASSES_TOTAL]} passes"]

    body = {
        "review_status": status,
        "findings": [
            {
                **{k: item[k] for k in (*_FINDING_KEYS, *_OPTIONAL_FINDING_KEYS) if k in item},
                "blocking": evaluated.blocking,
                "notes": [
                    *finding_notes(evaluated), *spec_note(item), *pass_note(item),
                    *added_note(item),
                ],
            }
            for item, evaluated in zip(annotated, verdict.findings)
        ]
        + [
            {
                **{k: item[k] for k in (*_FINDING_KEYS, *_OPTIONAL_FINDING_KEYS) if k in item},
                "blocking": False,
                "notes": [
                    ADVISORY_NOTE, *spec_note(item), *pass_note(item), *added_note(item),
                ],
            }
            for item in advisory
        ],
        **(
            {KEY_COMMENT_GUIDANCE: comment_guidance}
            if comment_guidance is not None
            else {}
        ),
        **state,
        # Stated, though empty, when only a withheld candidate is open: a reader
        # that does not know the counts must still see a fence that holds state.
        **(
            {KEY_FINDINGS_OPEN: open_findings} if open_findings or withheld.open_count else {}
        ),
        **evidence,
        **({KEY_WITHHELD: fence_withheld} if holds_private else {}),
        **fence_fields,
        **_spec_fence_fields(spec_fields, [*annotated, *advisory]),
        **({KEY_DOCS_ONLY: docs_decision.evidence} if docs_decision.evidence is not None else {}),
        # Every finding, as a full review lists them: on the lighter path the
        # advisory ones are carried too, and the gate applies the same split.
        KEY_EVALUATED_FINDINGS: evaluated_findings_for_fence(
            findings, with_fingerprint=evaluation.ruling_provider is not None
        ),
    }
    try:
        # Staged where the review-post verb will read it: under an assertion
        # identity provider that is the verified delivery directory, stamped
        # with the staging actor; otherwise the existing TMPDIR path.
        stage_kwargs = staging_kwargs(identity) if identity is not None else {}
        if stage_kwargs:
            stage_kwargs["stager_identity"] = {"actor": identity.actor, "jti": identity.jti}
        stage_caller_body(
            caller=caller,
            body_bytes=json.dumps(body).encode("utf-8"),
            target_pr=args.pr,
            head_sha=head_sha,
            **stage_kwargs,
        )
    except BodyEnvError as exc:
        _fail(f"cannot stage the review body: {exc}", EXIT_POST_FAILED)

    post_argv = [
        "--caller", caller,
        "--platform", platform,
        "--body-env",
        "--verdict-findings",
        "--verdict-head-sha", head_sha,
    ]
    if platform == PLATFORM_FORGEJO:
        post_argv += ["--pr-sha", head_sha]
    if args.git_host_base_url:
        post_argv += ["--git-host-base-url", args.git_host_base_url]
    if args.identity_dir is not None:
        # The inner verb binds its own caller; it must read the same directory.
        post_argv += ["--identity-dir", args.identity_dir]
    post_argv += [f"{owner}/{repo}", str(args.pr)]

    kwargs: dict[str, Any] = {"token_provider": token_provider, "opener": opener}
    if identity_provider is not None:
        kwargs["identity_provider"] = identity_provider
    captured = io.StringIO()
    # Re-read the live head as late as possible: Forgejo also pins it with
    # --pr-sha, but GitHub has no server-side pin, so this narrows the window
    # in which a push could land between the first read and the post.
    assert_head_unmoved()
    try:
        with contextlib.redirect_stdout(captured):
            code = review_post_verb.main(post_argv, **kwargs)
    except SystemExit as exc:
        # The inner verb may exit directly; map it to a code so the
        # post_failed report below is still printed.
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    if code != 0:
        print(
            json.dumps(
                {
                    "result": "post_failed",
                    "review_post_exit_code": code,
                    "record": unrecorded(REASON_UNVERIFIED),
                }
            )
        )
        print(
            f"loadout-review: posting failed: the review-post path exited {code}",
            file=sys.stderr,
        )
        # The inner path's own output carries the failure detail.
        inner_output = captured.getvalue().strip()
        if inner_output:
            print(f"loadout-review: review-post output: {inner_output}", file=sys.stderr)
        return EXIT_POST_FAILED

    try:
        posted = json.loads(captured.getvalue().strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        posted = None
    # Success means the landed comment was read back: a comment id and a
    # verified verdict block. Anything less is reported as a failure, never
    # as "posted".
    if (
        not isinstance(posted, dict)
        or posted.get("verdict_block_verified") is not True
        or posted.get("verified_id") is None
    ):
        print(
            json.dumps(
                {
                    "result": "post_failed",
                    "review_post_exit_code": code,
                    "record": unrecorded(REASON_UNVERIFIED),
                }
            )
        )
        observed = (
            "its output was not a JSON result object"
            if not isinstance(posted, dict)
            else f"verified_id={posted.get('verified_id')!r}, "
            f"verdict_block_verified={posted.get('verdict_block_verified')!r}"
        )
        print(
            "loadout-review: posting could not be confirmed: the review-post path exited 0 "
            f"but the landed comment was not verified ({observed})",
            file=sys.stderr,
        )
        return EXIT_POST_FAILED
    result = {
        "result": "posted",
        "status": status,
        KEY_VERDICT_OUTCOME: verdict.outcome,
        "head_sha": head_sha,
        "pr_number": args.pr,
        "finding_count": len(annotated) + len(advisory),
        "blocking_count": len(verdict.blocking),
        "open_finding_ids": [entry["id"] for entry in open_findings],
        "verified_id": posted.get("verified_id"),
        "verified_url": posted.get("verified_url"),
        "verified_by_login": posted.get("verified_by_login"),
        "verdict_block_verified": True,
        "scanner_coverage": scanner_coverage(scanners_run, evaluation.required_scanners),
    }
    if evaluation.gate_unread is not None:
        result["scanner_coverage"]["gate_scanners"] = "unread"
        result["scanner_coverage"]["gate_file"] = TRACKED_GATE_RELATIVE_PATH
    for key in ("comment", "reused_from_created_at", "provider", "self_declared"):
        if key in posted:
            result[key] = posted[key]
    # The comment is verified and cannot be taken back, so the record is written
    # whatever happens next (including a head that has since moved), and a failure
    # to write it is reported in the result without changing the exit code.
    # What the comment does not say is kept for the caller's user alone, and the
    # record, which every user can read, states only numbers and ids.
    public_withheld = None
    if holds_private:
        companion = write_companion(
            config_root=config_root,
            head_sha=head_sha,
            comment_id=posted["verified_id"],
            content={
                "repo": f"{owner}/{repo}",
                "pr": args.pr,
                "head_sha": head_sha,
                "role": caller,
                "withheld": list(withheld.entries),
                "settled": settled,
            },
        )
        result["companion"] = companion
        public_withheld = {
            **fence_withheld,
            "companion": {k: v for k, v in companion.items() if k != "path"},
        }
    result["record"] = record_posted_review(
        config_root=config_root,
        comment_id=posted["verified_id"],
        repo=f"{owner}/{repo}",
        pr=args.pr,
        head_sha=head_sha,
        role=caller,
        policy_base_sha=evaluation.policy_base_sha,
        spec_hash=spec_fields[KEY_SPEC_HASH] if spec_fields is not None else None,
        engines=evidence.get(KEY_ENGINES),
        stability=evidence.get(KEY_STABILITY),
        evaluated=body[KEY_EVALUATED_FINDINGS],
        open_findings=open_findings,
        advisory=[{k: item[k] for k in _FINDING_KEYS if k in item} for item in advisory],
        # A copy of a withheld candidate that was also dropped stays out too.
        dropped=withheld.without(dropped_as_given) if dropped_as_given else evidence.get(KEY_DROPPED),
        chunks=loaded_meta.get("chunks"),
        withheld=public_withheld,
    )
    # The comment is verified, so the evidence staged for this caller, repository, pull
    # request and head is kept under its id; whatever happens to it is reported and never
    # changes the exit code.
    result["evidence"] = stage_evidence_verb.keep_staged_evidence(
        stage_evidence_verb.staged_evidence_dir(
            caller, f"{owner}/{repo}", args.pr, head_sha, env=stage_kwargs.get("env")
        ),
        evidence_root=review_evidence_root(config_root=config_root),
        head_sha=head_sha,
        comment_id=str(posted["verified_id"]),
        private=holds_private,
    )
    if guidance is not None:
        result[KEY_GUIDANCE] = {
            **guidance,
            **_post_ratio(
                args, owner=owner, repo=repo, caller=caller, platform=platform,
                token_provider=token_provider, opener=opener, profile=policy.repo_profile,
                base_sha=live_pr.base_sha, head_sha=head_sha,
            ),
        }
    if scanner_input is not None:
        result["scanner_finding_count"] = len(ingestion.findings)
        result["outside_range_count"] = len(ingestion.outside_range)
    if KEY_DROPPED in evidence:
        result["dropped_count"] = len(evidence[KEY_DROPPED])
    result["withheld_counts"] = withheld.counts()
    result["withheld"] = list(withheld.entries)
    if settled:
        result["settled"] = settled
    if docs_decision.evidence is not None or (
        spec_facts is not None and spec_facts.docs_only_justification is not None
    ):
        result[KEY_DOCS_ONLY] = docs_decision.to_dict()
    if spec_fields is not None:
        result[KEY_SPEC_HASH] = spec_fields[KEY_SPEC_HASH]
        result["spec_unmet_count"] = sum(
            1 for entry in spec_fields[KEY_SPEC_COVERAGE] if entry["status"] == COVERAGE_UNMET
        )
        if "spec_coverage_record_id" in posted:
            result["spec_coverage_record_id"] = posted["spec_coverage_record_id"]
    result["churn"] = _post_churn(
        args, owner=owner, repo=repo, caller=caller, platform=platform,
        token_provider=token_provider, opener=opener, login=posted.get("verified_by_login"),
        head_sha=head_sha, verdict=verdict, escalation_round=escalation_round,
        churn_count=churn_count, spec_facts=spec_facts,
        classes=class_guidance.first_class_by_key(
            ((evaluated.rule_id, evaluated.file), item)
            for item, evaluated in zip(annotated, verdict.findings)
            if evaluated.blocking
        ),
    )

    # The late re-read above narrows the GitHub race but cannot close it: a
    # push can still land between that read and the post. The comment cannot
    # be taken back (a landed verdict is never deleted), so the closing check
    # runs on the landed comment and reports honestly when its head is gone.
    try:
        live_head = _acquire(
            args, owner=owner, repo=repo, caller=caller, platform=platform,
            token_provider=token_provider, opener=opener,
        ).head_sha
    except ReviewCliError as exc:
        print(
            f"loadout-review: the posted verdict could not be re-checked against the PR head: {exc}",
            file=sys.stderr,
        )
        # Success is only ever reported against a head confirmed current, so an
        # unreadable head is a failure exit even though the comment landed.
        result.update(result="posted_head_unconfirmed", head_recheck="unavailable")
        print(json.dumps(result))
        return EXIT_POST_FAILED
    if live_head != head_sha:
        result.update(result="posted_head_moved", head_recheck="moved", current_head_sha=live_head)
        print(json.dumps(result))
        print(
            f"loadout-review: the verdict landed for head {head_sha}, but the PR head is now "
            f"{live_head}; that verdict no longer covers the PR. Run the review again.",
            file=sys.stderr,
        )
        return EXIT_STALE_HEAD
    result["head_recheck"] = "current"
    print(json.dumps(result))
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    token_provider: TokenProvider | None = None,
    opener=None,
    identity_provider=None,
    config_root: str | Path | None = None,
    run_root: Path | None = None,
    runner=None,
) -> int:
    """CLI entrypoint. Returns the process exit code. The keyword arguments
    are injection points for tests and embedding callers."""
    if argv is None:
        argv = sys.argv[1:]

    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits 2 on a usage error, which this verb reserves for a
        # token-fetch failure; a usage error is EXIT_USAGE.
        if exc.code in (0, None):
            return EXIT_OK
        return EXIT_USAGE

    if args.command == "queue":
        # No host call and nothing posted, so no caller identity to bind.
        return _queue_command(args, config_root=config_root)
    if args.command == "evaluate":
        # Offline: no host call, no posting, so no caller identity to bind.
        return run_evaluate(args, config_root=config_root)
    if args.command == "teardown":
        return stage_verbs.run_teardown(args)
    if args.command == "check-drops":
        return stage_verbs.run_check_drops(args)
    if args.command == "apply-drops":
        return apply_drops.run_apply_drops(args)
    if args.command in ("keep-evidence", "stage-evidence", "stage-inputs"):
        # Bound before any file read or store access, like `post`.
        try:
            caller, identity, _ = _fold_and_bind(args, identity_provider)
            stage_env = staging_kwargs(identity).get("env")
        except ReviewCliError as exc:
            print(f"loadout-review: {exc}", file=sys.stderr)
            return exc.code
        except CallerBindingError as exc:
            print(f"loadout-review: {exc}", file=sys.stderr)
            return EXIT_CALLER_INVOKER_MISMATCH
        except AttestationError as exc:
            print(
                f"loadout-review: attested-identity resolution FAILED -- {exc}", file=sys.stderr
            )
            return EXIT_CALLER_INVOKER_MISMATCH
        if args.command == "stage-evidence":
            return stage_evidence_verb.run_stage_evidence(args, caller=caller, env=stage_env)
        if args.command == "stage-inputs":
            return staged_inputs.run_stage_inputs(args, caller=caller, env=stage_env)
        return keep_evidence_verb.run_keep_evidence(args, caller=caller, config_root=config_root)

    # Before any identity or host work: post reads policy through the host API.
    if args.command == "post" and args.repo_path is not None:
        print(
            "loadout-review: post does not take --repo-path: policy is read through the "
            "host API at the pull request's base revision. Drop the flag.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        owner, repo = _parse_owner_repo(args.repo)
        if args.pr <= 0:
            _fail(f"--pr must be a positive integer, got: {args.pr!r}", EXIT_USAGE)
        caller, identity, identity_env = _fold_and_bind(args, identity_provider)
        repo_path = Path(args.repo_path) if args.repo_path else Path.cwd()
        platform = _resolve_platform(args, repo_path)
        if identity_env is not None and token_provider is None:
            # One provider whose mint command sees the folded directory, shared
            # by every mint on this path.
            token_provider = resolve_platform_provider(platform, child_env=identity_env)
        print(
            f"loadout-review: {args.command} platform={platform!r} caller={caller!r} "
            f"target={owner}/{repo}#{args.pr}",
            file=sys.stderr,
        )
        if args.command == "run":
            place = Held()
            try:
                return _run_command(
                    args, caller, owner=owner, repo=repo, platform=platform,
                    repo_path=repo_path, token_provider=token_provider, opener=opener,
                    config_root=config_root, run_root=run_root, runner=runner,
                    identity=identity, place=place,
                )
            finally:
                place.release()
        if args.command == "open":
            return _open_command(
                args, caller, owner=owner, repo=repo, platform=platform,
                token_provider=token_provider, opener=opener, config_root=config_root,
            )
        if args.command == "stage":
            return _stage_command(
                args, caller, owner=owner, repo=repo, platform=platform,
                token_provider=token_provider, opener=opener,
            )
        if args.command == "procedure":
            return _procedure_command(
                args, caller, owner=owner, repo=repo, platform=platform,
                token_provider=token_provider, opener=opener, config_root=config_root,
            )
        if args.command == "churn":
            return _churn_command(
                args, caller, owner=owner, repo=repo, platform=platform,
                token_provider=token_provider, opener=opener, config_root=config_root,
            )
        return _post_command(
            args, caller, owner=owner, repo=repo, platform=platform,
            token_provider=token_provider, opener=opener, identity_provider=identity_provider,
            config_root=config_root, identity=identity,
        )
    except ReviewCliError as exc:
        print(f"loadout-review: {exc}", file=sys.stderr)
        return exc.code
    except CallerBindingError as exc:
        print(f"loadout-review: {exc}", file=sys.stderr)
        return EXIT_CALLER_INVOKER_MISMATCH


if __name__ == "__main__":
    sys.exit(main())
