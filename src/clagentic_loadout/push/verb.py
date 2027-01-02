"""push.verb — the push CLI: bot-attributed commit push, issue linking, PR
open (or update), on either Forgejo or GitHub, behind one dispatch shape.

Wave B slice 3 (lr-09ca, tome #688). Ported from the reference push verb;
the source module stays primary until its separate CUT OVER + RETIRE +
VERIFY-GONE task per the migration plan.

SCOPE (task lr-09ca): push a branch's commits (re-authored to a configured
bot identity), open or update a PR. NEVER merges, NEVER pushes to main —
merge authority is the merge verb's job (a later loadout slice). The
reference module's --merge / post_merge_steps path is not ported here for
that reason; this verb has no merge capability to gate.

IDENTITY / SEAM STRIP FROM THE SOURCE MODULE (see PR body for the full
inventory):
  1. The hardcoded allowed-owner literal (a single fixed brand-org string,
     enforced as a namespace-denied refusal) is now push.namespace_guard —
     a config-driven allowed-namespace set (an env var or an explicit
     caller-supplied set), empty/permissive by default.
  2. Credential mint (a broker self-fetch call plus a separate installation-
     token minting call) is now the SAME transport.credential_provider seam
     Wave B slices 1-2 already established — a TokenProvider resolves a
     token for a caller-supplied role, never a hardcoded broker client.
  3. An operator-specific API host and a broker config path under a
     private dotfile directory are gone; the Forgejo API base this verb
     actually calls (`api_base`) is derived from the git remote URL
     (push.git_coords.parse_forgejo_coords) on every push-path call — see
     "--GIT-HOST-BASE-URL IS CURRENTLY UNROUTED" below for why the flag of
     the same name does not feed into that value — and there is no
     built-in broker-config reader — bot identity is CLI input
     (--bot-name/--bot-email) or a caller-supplied resolver, not read from
     an operator-specific config path this module knows about.
  4. Bare acting-identity literals are gone — --caller is a role/name CLI
     input resolved through the credential provider, exactly like
     review.verb's --caller.
  5. A per-repo doc-body word-count pre-flight from the reference module is
     out of this package's task boundary (a different project's document
     format, not a loadout verb concern) and is not ported.

--GIT-HOST-BASE-URL IS CURRENTLY UNROUTED (lr-cd3113, investigation
finding, not a behavior change): this verb accepts --git-host-base-url and
previously carried its OWN local _resolve_git_host_base(explicit) copy (a
narrower 2-tier chain -- explicit flag, then
CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL, then the localhost placeholder -- vs.
transport.git_host_api's canonical 5-tier chain, which also consults a
compat-alias env var and the user-level config file, plus the forgejo:/
legacy git_host: config-section compat shim from PR #3, 41384e4). Traced
end to end: NEITHER copy's return value ever reached `api_base` in this
module -- api_base is derived exclusively from the git remote URL
(push.git_coords.parse_forgejo_coords) at every push-path call site. The
flag and both resolver copies were dead beyond this docstring and the
--help text describing them. Investigation found no comment, docstring, or
commit message anywhere arguing the narrower chain was a deliberate
push-path credential-safety posture (git history for this module is a
single squashed initial-release commit; the canonical transport copy
documents its own precedence in detail but never mentions this module's
copy at all) -- the divergence reads as copied-and-never-reconciled, not a
considered decision. FIX: the local copy is removed rather than reconciled
with transport.git_host_api's own _resolve_git_host_base (the import
pattern review.verb/merge.verb/merge.close_verb/merge.post_merge_verb/
acquire.verb use) -- a second, un-called implementation of the same-named
function is pure drift with nothing behind it to reconcile. --git-host-
base-url and the module-level GIT_HOST_BASE_URL_ENV_VAR/
DEFAULT_GIT_HOST_BASE_URL constants stay (removing the flag would be its
own behavior change -- an existing caller/test supplying it would newly
hit an argparse "unrecognized arguments" error for a flag that was
previously silently accepted) -- see the flag's own --help text, corrected
in this same fix to say so explicitly rather than describing a resolution
chain that never executes. Wiring a resolved value into an actual API call
is NOT part of this fix -- that would be a behavior change (a config-file-
sourced host would newly affect a push-path credentialed call) outside
this investigation's scope; see this task's own PR body for why that is
named rather than folded in silently.

PRESERVED (load-bearing, not identity):
  - Bot-attributed commit re-authoring + HEAD-author verification
    (push.identity), never silently skipped when the caller marks it
    required (--require-bot-identity).
  - Issue linking (push.issue_link): --issue asserts a matching
    'Closes #NN' trailer; fails closed before any push/PR call.
  - Issue lookup (issue_lookup, push.issue_link_step): OFF unless the user
    config names a lookup command; adds the closing link where it is missing
    and refuses nothing.
  - Task-id trailer (push.issue_link, lr-eb22f3): --task-id auto-injects a
    'Task: <task_id>' trailer into the PR body if absent (never fails
    closed -- there is no enforcement analog to --issue's fail-closed
    check, since a missing task_id is a legitimate ad-hoc-mode state).
    Together with --issue, this is the "both IDs on every applicable PR"
    contract: the opaque work-item ref AND the git-host issue number, each
    independently optional, each surfaced as its own PR-body trailer.
  - PR open, and the update-existing-PR path (--update-pr) — no re-
    authoring, no push, on that path.
  - Platform auto-detect via clagentic_loadout.platform_detect.
  - Never pushes to a protected branch (HEAD/main/master); never merges.
  - GIT_ASKPASS token-injection + HOME isolation (push.git_push); no-
    token-in-logs (every raised message here is built from static labels,
    HTTP status codes, and caller-supplied non-secret values only).

SANCTIONED DIAGNOSTIC AFFORDANCE -- --DRY-RUN / --VERBOSE (lr-68039e): a
caller with a failing push previously had NO sanctioned way to see the
full transcript beyond what this verb's own classified failure message
already surfaces -- no --dry-run, no discoverable verbose flag, only an
undiscoverable env var (CLAGENTIC_LOADOUT_PUSH_GIT_TRACE, never mentioned
in --help). Prohibition without affordance guarantees a caller reaches
around the minted-credential path entirely (raw git, an ambient
credential) to get what it needs. --dry-run runs a read-only `git push
--dry-run` through the SAME minted credential, SAME hermeticity
pre-flight, and SAME single git-push call site (push.git_push.
git_push_with_token, test-locked at
tests/test_push_shared_git_push_entrypoint.py) a real push uses --
skipping PR creation/update and the post-push remote readback, since
nothing was actually pushed. --verbose/--trace is the discoverable form of
that same env var: both enable the identical GIT_TRACE passthrough, plus
`git push -v`. Every byte either flag surfaces passes through the same
redaction choke point (push.push_redaction.redact_push_secrets) every
other push-failure field already uses -- one choke point, never a second
implementation.

POST-PUSH HEAD SHA (lr-e36dec; CREATE PATH ONLY as of lr-2500b7 -- see
below): the PR-open (create) success envelope carries "head_sha" -- the
project root's `git rev-parse HEAD` value AFTER any bot-identity
re-authoring has run, validated full-length via sha.validate_sha (reused,
not reimplemented). Bot-identity re-authoring rewrites every commit SHA in
base..HEAD including HEAD itself; this verb is the one caller that knows
the post-rewrite value, so it is the one caller that must report it -- a
SHA captured before push is stale by construction for any downstream
consumer (a dispatching session, a merge gate, a review stamp).

--UPDATE-PR CARRIES NO head_sha AT ALL (lr-2500b7, DEFECT 1 FIX): prior to
this fix, --update-pr's envelope ALSO carried "head_sha" -- a LOCAL `git
rev-parse HEAD` of the caller's own working tree, formatted identically to
the create path's genuinely-pushed value. --update-pr is a metadata-only
verb by construction (see "PR open, and the update-existing-PR path"
above): it never pushes, so that field was a local fact dressed as a
remote one -- a caller reading it reasonably believed a SHA was live on
the remote when this call never touched the remote's git state at all.
Observed against a Forgejo deployment: the PR metadata updated
successfully while an unrelated local commit sat unpushed, and the
envelope's own head_sha was indistinguishable from the create path's. THE
FIX: --update-pr's envelope now carries no sha field whatsoever (`
"pushed": false` instead) rather than performing a remote readback of a
value this call did not itself produce -- a readback here would still
imply this call caused that remote state, which it did not. A best-effort
stderr warning fires when the local branch is ahead of its own remote-
tracking ref (`_warn_if_ahead_of_remote_tracking`) -- the exact situation
a caller is most likely to misread as "the metadata call also pushed my
commits."

--UPDATE-PR BODY MODE IS NOW EXPLICIT, NEVER DEFAULTED (lr-2500b7, DEFECT
2 FIX, OPERATOR DIRECTIVE): --update-pr --body-stdin/--body-env previously
replaced the PR's ENTIRE existing body with no explicit mode -- the only
semantic the verb had. A caller who wanted to append a short follow-up
note had no way to do so short of first reading the existing body out of
band and hand-concatenating it into a new --body-stdin payload; the
observed incident on a downstream repo replaced a full measurement
writeup with a two-sentence note using exactly this (the only) code path.
Operator directive: destructive must be OPT-IN, and there is NO default
body mode -- supplying a body on --update-pr without ALSO supplying
exactly one of --replace-body/--append-body is a USAGE ERROR (fails fast,
before any token resolution or network call), never inferred. Omitting a
body entirely on --update-pr is UNCHANGED: the existing body is left
untouched, no mode flag is required (there is nothing to be ambiguous
about). --append-body performs a GET of the CURRENT body immediately
before the update PATCH (push.forgejo_backend.get_pr_body /
push.github_backend.get_pr_body) and concatenates with a blank-line
separator -- update_pr() itself on both backends is UNCHANGED, still a
single unambiguous whole-field PATCH; append is composed at this call
site, not threaded into either backend's update_pr() as a mode parameter.

PR-TITLE GATE (lr-6067): --title (on both PR-open and --update-pr) is
validated against the Conventional Commits grammar via merge.title_gate —
REUSED verbatim, not forked; title_gate.py stays the single source of
grammar truth for both this verb and merge.verb's own pre-merge check. A
non-conformant title is rejected here, at authoring time, instead of only
surfacing later at the merge gate. Opt out with --skip-title-check
(logged to stderr for audit, same semantics as merge.verb's own bypass).
A no-op when --title is not supplied (e.g. an --update-pr body-only edit).

BODY-INPUT ERGONOMICS (lr-df5a11, redesigned lr-e1e2fb): --body-stdin's
JSON-wrapped requirement ({"body": "..."}) is real friction for a caller
whose only tools produce plain text, not escaped JSON -- the observed
failure mode was agents improvising a scratch staging file at a WRONG
location (inside .git/, under /root, or left stray in the working tree)
instead of reaching for a sanctioned mechanism.

FIRST ATTEMPT AND WHY IT WAS REJECTED: a --body-file PATH flag (caller-
supplied path, validated against a scratch-boundary allowlist at read time)
shipped briefly, then was REJECTED after a security audit and an explicit
operator correction: a validated arbitrary path still ACCEPTS a location
parameter, and every containment check is one canonicalization edge case,
one symlink race, one future refactor away from a bypass -- it left the
door open by design rather than removing the location-parameter surface.
The operator's requirement: the caller supplies CONTENT, never a LOCATION.

THE ACTUAL FIX: --body-env (a bare, zero-argument switch, mirroring
transport.git_host_api's own --body-env contract exactly) reads a body a
caller's harness has ALREADY STAGED via `loadout-stage-body --create-branch
<branch>` -- the SAME identity-stamped mechanism (transport.body_env.
stage_caller_body / read_caller_body_bytes) every calling role uses for
the update/comment path, extended (lr-e1e2fb) to also cover PR CREATION.
`<branch>` is the git branch that will open the new PR; this verb resolves
its OWN current branch via `push.git_coords.current_branch` (git
rev-parse) BEFORE reading, and requires the staged stamp's create_branch to
match -- never a caller-typed value on this verb's own argv at all. There
is no filesystem path anywhere in this flow: loadout computes the staging
location, the caller supplies body CONTENT (via `loadout-stage-body`'s own
stdin), and this verb's --body-env is a constant-argv switch.

--body-stdin remains available for a caller that already has the body
JSON-wrapped and prefers a single invocation over the two-step stage/push
sequence. An --body-stdin invalid-JSON error (see _read_body_stdin) points
to --body-env (naming the loadout-stage-body --create-branch invocation
directly) as the sole recommended next step (lr-efbcc6: the raw
printf/echo-redirect staging fallback this pointer used to ALSO name is
retired now that loadout-stage-body is guard-admitted for every calling
role -- see docs/integration.md's "Retired: hand-writing the staged pair"
section).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from collections.abc import Callable, Sequence
from pathlib import Path

from clagentic_loadout._version import get_version
from clagentic_loadout.isolate import reexec_isolated
from clagentic_loadout.merge.commit_subjects import REAL_MERGE_METHOD
from clagentic_loadout.merge.errors import TitleInvalidError
from clagentic_loadout.merge.title_gate import check_pr_title
from clagentic_loadout.platform_detect import (
    DEFAULT_GITHUB_HOSTNAME,
    PLATFORM_FORGEJO,
    PLATFORM_GITHUB,
    PlatformResolutionError,
    resolve_platform,
)
from clagentic_loadout.push import git_coords, github_backend, identity
from clagentic_loadout.push.branch_commit_check import (
    CommitCheckUnavailableError,
    StrayMergeCommitError,
    check_branch_for_stray_merge_commits,
    fetch_branch_commit_subjects,
)
from clagentic_loadout.push.cleanliness_check import (
    CleanlinessCheckError,
    ScratchLitterFoundError,
    check_cleanliness,
)
from clagentic_loadout.push.cleanliness_config import load_scratch_patterns
from clagentic_loadout.push.contention_check import (
    WorkingTreeContentionError,
    check_working_tree_contention,
    own_branch_refs,
)
from clagentic_loadout.push.contention_config import load_contention_config
from clagentic_loadout.push.destination_guard import (
    DestinationDeniedError,
    check_push_destination,
)
from clagentic_loadout.push.errors import (
    AuthorMismatchError,
    BodyEmptyError,
    DirtyWorkTreeError,
    GitPushError,
    HostDeniedError,
    InvalidPushHostConfigError,
    MissingIssueLinkError,
    NamespaceDeniedError,
    PrOpenError,
    PushUsageError,
    RemoteResolutionError,
)
from clagentic_loadout.push.forgejo_backend import create_pr as forgejo_create_pr
from clagentic_loadout.push.forgejo_backend import find_open_prs as forgejo_find_open_prs
from clagentic_loadout.push.forgejo_backend import get_pr_body as forgejo_get_pr_body
from clagentic_loadout.push.forgejo_backend import get_pr_head_sha as forgejo_get_pr_head_sha
from clagentic_loadout.push.forgejo_backend import update_pr as forgejo_update_pr
from clagentic_loadout.push.agent_identity import (
    AgentBotIdentityNotResolvableError,
    is_recognized_agent_caller,
    resolve_agent_bot_identity,
)
from clagentic_loadout.push.git_hermeticity import (
    GitVersionTooOldError,
    RepoLocalConfigHazardError,
    check_repo_local_config_hazards,
)
from clagentic_loadout.push.git_push import (
    GitFetchError,
    git_fetch_with_token,
    git_push_with_token,
)
from clagentic_loadout.push.host_guard import (
    check_host_allowed,
    resolve_host_ceiling,
)
from clagentic_loadout.push.identity_config import (
    InvalidBuilderIdentityConfigError,
    load_builder_identity,
)
from clagentic_loadout.issue_lookup import repo_config_warnings
from clagentic_loadout.push.issue_link_step import IssueLinkStep
from clagentic_loadout.push.issue_link import (
    RepoRef,
    enforce_issue_link,
    normalize_closes_trailer,
    normalize_task_trailer,
    parse_issue_number,
)
from clagentic_loadout.push.namespace_guard import (
    check_namespace_allowed,
    resolve_allowed_namespaces,
)
from clagentic_loadout.push.remote_readback import (
    RemoteReadbackError,
    read_remote_head,
    verify_remote_authorship,
)
from clagentic_loadout.push import interface_report, profile_report, removed_report, uncalled_report
from clagentic_loadout.review.profile_posture import CompletenessItem
from clagentic_loadout.push.ratio_notice import notice_line, ratio_for_push
from clagentic_loadout.push.detached_verify import (
    DetachedContext,
    DetachedVerifyPendingError,
    DetachedVerifyRefusedError,
    resolve_entries as resolve_detached_entries,
)
from clagentic_loadout.push.verify_config import (
    InvalidVerifyConfigError,
    VerifyEntry,
    load_verify_entries,
)
from clagentic_loadout.verdict_record.emit import try_emit_record
from clagentic_loadout.verdict_record.reader import passed_records_at_head
from clagentic_loadout.verdict_record.record import (
    KIND_PUSH_VERIFY,
    VerdictRecord,
    gate_name,
    utc_timestamp,
)
from clagentic_loadout.verdict_record.store import records_root
from clagentic_loadout.push.verify_run import (
    VerificationFailedError,
    VerifyResult,
    append_section,
    append_to_existing,
    render_reused_section,
    render_skipped_section,
    render_verification_section,
    run_verifications,
)
from clagentic_loadout.transport.attestation import (
    AttestationError,
    resolve_bound_identity as _resolve_identity,
)
from clagentic_loadout.transport.body_env import (
    BODY_ENV_NOT_EPHEMERAL_NOTE,
    BodyEnvError,
    ClaimedBody,
    StagedPair,
    claim_caller_body,
    peek_caller_body,
)
from clagentic_loadout.transport.caller_binding import (
    CallerBindingError,
    bind_caller,
    describe_omitted_caller_behavior as _describe_omitted_caller,
    resolve_for_binding as _resolve_for_binding,
)
from clagentic_loadout.transport.seam_binding import (
    configured_actor as _configured_actor,
    provider_fields,
    staging_kwargs,
    staging_temp_parent,
    temp_parent_kwargs,
)
from clagentic_loadout.identity.delivery import (
    add_identity_dir_argument,
    env_with_identity_dir,
)
from clagentic_loadout.identity.errors import IdentityError
from clagentic_loadout.transport.credential_provider import (
    CredentialProviderError,
    DEFAULT_ROLE,
    TokenProvider,
    resolve_token_result as _resolve_token_result,
)
from clagentic_loadout.transport.git_host_api import (
    DEFAULT_GIT_HOST_BASE_URL,
    GIT_HOST_BASE_URL_ENV_VAR,
)
from clagentic_loadout.transport.destination_rule import (
    DestinationRefusedError,
    require_configured_git_host,
)
from clagentic_loadout.transport.provider_config import resolve_platform_provider
from clagentic_loadout.transport.readback_envelope import (
    READBACK_ENVELOPE_KEY,
    READBACK_SOURCE_GIT_LS_REMOTE,
    READBACK_SOURCE_READ_UNAVAILABLE,
    Readback,
)
from clagentic_loadout.task_id_guard import (
    TaskIdGuardViolation,
    check_task_id_guard,
    load_task_id_guard_config,
)

# ---------------------------------------------------------------------------
# Exit codes — one reserved range for the push verb.
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_TOKEN_FETCH_FAILED = 2
EXIT_PUSH_FAILED = 3
EXIT_PR_FAILED = 4
EXIT_REMOTE_ERROR = 7
EXIT_BODY_EMPTY = 10
EXIT_NAMESPACE_DENIED = 20
EXIT_AUTHOR_MISMATCH = 21
EXIT_MISSING_ISSUE_LINK = 24
EXIT_PR_TITLE_INVALID = 25
EXIT_SCRATCH_LITTER_FOUND = 26
#: RETIRED (lr-e1e2fb): previously "--body-file names a path that does not
#: resolve to a readable regular file." --body-file is removed -- no verb in
#: this package accepts a caller-supplied filesystem path for PR-body
#: content. Kept as a named constant (unused, never raised) so the exit-code
#: NUMBER 27 stays reserved rather than being silently repurposed.
EXIT_BODY_FILE_UNREADABLE = 27
#: --body-env was requested but no body is staged for this caller/branch, or
#: the staged body's identity stamp does not match this invocation's
#: resolved branch (transport.body_env.BodyEnvError, lr-e1e2fb). Distinct
#: from EXIT_BODY_EMPTY (the --body-stdin JSON-shape failure): this code is
#: specifically "the sanctioned staging mechanism has nothing valid for this
#: invocation," never a raw filesystem/path failure.
EXIT_BODY_ENV_UNAVAILABLE = 28
#: The branch being pushed carries a commit in <fetched base>..HEAD with a
#: non-Conventional-Commits subject (push.branch_commit_check,
#: StrayMergeCommitError) -- the shape a stray, not-yet-landed merge commit
#: from another PR always has. A push-time backstop for the SAME grammar
#: merge.commit_subjects already enforces at merge time (EXIT_COMMIT_SUBJECT
#: _INVALID=30 on the merge verb), fired here instead, minutes after the
#: offending commit was introduced rather than hours later after build,
#: review, and security audit have already run against it. See --merge-method
#: / --skip-branch-commit-check.
EXIT_STRAY_MERGE_COMMIT = 29
#: The Forgejo API host derived from the live git remote (push.git_coords.
#: parse_forgejo_coords) is not present in the caller-configured
#: allowed-host set (push.host_guard, lr-0e39f9). Fires BEFORE any
#: credential is resolved or git push is attempted -- see
#: push.host_guard.check_host_allowed's own docstring for the full
#: host-anchoring rationale (--allowed-host / CLAGENTIC_LOADOUT_PUSH_
#: ALLOWED_HOSTS; permissive default when unconfigured, mirroring
#: EXIT_NAMESPACE_DENIED's own posture for a different dimension of the
#: same push target).
EXIT_HOST_DENIED = 31
#: The resolved git version on this host is below push.git_hermeticity.
#: MIN_GIT_VERSION, or the config the checkout pulls in cannot be read or carries a
#: hermeticity hazard (a credential.* entry, an http.extraheader or
#: http.*.extraheader entry, an includeIf.* directive, or a url.*.insteadOf/
#: pushInsteadOf rule) that environment
#: isolation alone cannot neutralize (push.git_hermeticity.
#: GitVersionTooOldError / RepoLocalConfigHazardError, lr-a868d2). Fires
#: BEFORE any credentialed git subprocess spawns -- fail-closed, no
#: override flag; see push.git_hermeticity's own module docstring for why.
EXIT_HERMETICITY_FAILED = 32
#: An EXPLICIT --caller value does not match the ATTESTED invoking identity
#: this process's own attestation-provider chain resolved
#: (transport.caller_binding.bind_caller, lr-c75c9a -- the same fail-closed
#: binding transport.git_host_api's EXIT_CALLER_INVOKER_MISMATCH already
#: enforced; this verb now enforces it too). FAILS CLOSED BEFORE ANY I/O --
#: no token mint, no push, no PR call is ever attempted. An OMITTED --caller
#: is ALSO bound to the attested identity now (lr-620837 operator ruling):
#: this code also fires when NO attested identity can be resolved at all
#: for an omitted --caller (transport.attestation.AttestationError /
#: BoundAttestationError propagating through resolve_for_binding), not only
#: on an explicit mismatch -- see transport.caller_binding's own module
#: docstring for the full behavior change.
EXIT_CALLER_INVOKER_MISMATCH = 33
#: Another unit of work is judged to be in flight in the same checkout
#: (push.contention_check.WorkingTreeContentionError) -- ONLY reachable when
#: `push: contention_check: true` is configured (default off, byte-identical
#: behavior when unset) and no --override-contention-check was supplied. See
#: --override-contention-check's own --help for the operator escape hatch,
#: documented alongside the enable switch per lr-78a584 comment #1.
EXIT_WORKING_TREE_CONTENTION = 34
#: A PR title or a branch commit subject matched the configured
#: task_id_guard_pattern in mode="block" (task_id_guard.TaskIdGuardViolation,
#: lr-4005f5) -- ONLY reachable once a repo has configured
#: `push: task_id_guard_pattern:` (no configured pattern is a strict no-op;
#: default mode once a pattern IS set is "block" -- see task_id_guard's own
#: module docstring for the full no-op-by-default/block-by-default
#: reasoning). See docs/verbs.md's `loadout-push` section for the full
#: contract, including how to change the pattern or turn this check off.
EXIT_TASK_ID_GUARD_VIOLATION = 35
#: The working tree carries unstaged changes to one or more tracked files
#: (push.identity.check_clean_work_tree / DirtyWorkTreeError, lr-4cd7ac,
#: diagnosis lr-60781e; rationale updated lr-ac7bb0) -- this pre-flight
#: fires BEFORE re-authoring is attempted so the failure is reported as the
#: LOCAL, RECOVERABLE condition it actually is (commit or stash and retry),
#: distinct from EXIT_AUTHOR_MISMATCH's mis-attribution framing, which does
#: not apply to this cause. ONLY reachable when a bot identity was resolved
#: (name AND email) -- with no bot identity, no re-authoring is attempted
#: at all, so this check does not run.
EXIT_DIRTY_WORK_TREE = 36
#: The user-level config file's push_host_guard.allowed_hosts key
#: (push.host_guard.PUSH_HOST_CONFIG_SECTION/_KEY, lr-57573e) is PRESENT
#: but holds a value that is neither a comma-separated string nor a YAML
#: list of strings, or is explicitly null -- a hard config error, fired
#: BEFORE any credential is resolved or git operation attempted. ONLY
#: reachable once a deployment has opted into the config-file ceiling tier
#: (an absent key is a strict no-op, unchanged from before this task) --
#: see push.host_guard.check_host_allowed's own docstring for the full
#: config-ceiling rationale.
EXIT_HOST_CONFIG_INVALID = 37
#: A repo-declared verification command (`push.verify` in the repo config)
#: exited non-zero, timed out, or could not start. Fires before any push or
#: PR call on the path that ran it; --skip-verify is the explicit, recorded
#: override. See docs/verbs.md's `loadout-push` section.
EXIT_VERIFY_FAILED = 38
#: `push.verify` is present in the repo config but malformed.
EXIT_VERIFY_CONFIG_INVALID = 39
#: A `push.verify` entry declared `detached_recorded` has a recorded test run that is
#: started or still queued or running. Nothing was pushed; call again with the same
#: arguments once the run ends. A run that failed or ended without a result exits
#: EXIT_VERIFY_FAILED instead. See docs/verbs.md's `loadout-push` section.
EXIT_VERIFY_PENDING = 40


class PushVerbError(Exception):
    """Raised for any push failure that should terminate the process with a
    specific exit code. Carries the intended exit code as `.code`.

    *envelope* (lr-1fb18b): an OPTIONAL structured dict a caller that parses
    stdout/stderr as JSON can consume instead of (or alongside) the
    human-readable `str(exc)` text -- see `main`'s own `except PushVerbError`
    handling, which prints this as a JSON line to stderr when present. None
    for every failure class that has no structured data worth carrying
    beyond the message text itself (the default -- most `_fail(...)` call
    sites in this module never pass one)."""

    def __init__(self, message: str, code: int, *, envelope: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.envelope = envelope


def _fail(message: str, code: int, *, envelope: dict | None = None) -> None:
    raise PushVerbError(message, code, envelope=envelope)


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _issue_number(text: str) -> int:
    number = parse_issue_number(text)
    if number is None:
        raise argparse.ArgumentTypeError(f"{text!r} is not an issue number")
    return number


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="push",
        description=(
            "push -- bot-attributed commit push + PR open (or update) on "
            "either Forgejo or GitHub. Never merges, never pushes to main. "
            "Fold form: with no --title, a branch that already has an open "
            "PR to --base is pushed and that PR is reported (exit 0, "
            "pre_existing: true); a create whose PR-create call returns "
            "409/422 is reported the same way when exactly one open PR from "
            "this branch to --base is found. The title/body are not applied "
            "to an existing PR -- use --update-pr --pr <n> for edits. "
            "Body input: --body-env (a bare switch; reads a body a caller's "
            "harness already staged via `loadout-stage-body --create-branch "
            "<branch>` -- no JSON escaping, no caller-supplied filesystem "
            "path) or --body-stdin (JSON-wrapped "
            "{\"body\": \"...\"} read from stdin) -- exactly one is required "
            "to create a PR; supplying both is a usage error. --title is "
            "gated against the Conventional Commits grammar (see "
            "--skip-title-check; a non-conformant title exits "
            f"{EXIT_PR_TITLE_INVALID}). Before pushing (create-PR path "
            "only), untracked-and-unignored files matching a configurable "
            "scratch-pattern list (.clagentic/loadout/config.yaml "
            "push.scratch_patterns) are WARNED about on stderr; --strict "
            f"fails instead, exit {EXIT_SCRATCH_LITTER_FOUND}. On a "
            "--merge-method='merge' repo (default), every commit in "
            "<fetched --base>..HEAD is also checked against the same "
            "Conventional Commits grammar; a non-conformant subject (e.g. a "
            "stray merge commit from another PR) fails closed, exit "
            f"{EXIT_STRAY_MERGE_COMMIT} -- see --skip-branch-commit-check. "
            "The push never forces (no --force, no --force-with-lease): "
            "bot-identity re-authoring skips commits already on the remote "
            "branch, and a genuine non-fast-forward is rejected by git with "
            "a hint to open a superseding branch. "
            "--no-force-with-lease is accepted as a no-op. --dry-run performs a read-only "
            "push attempt through the same minted credential path, "
            "surfacing git's own lines (pre-push hook output withheld) with "
            "no ref updated on the remote. --verbose/--trace enables git's own verbose push "
            "output plus a GIT_TRACE passthrough (also reachable via the "
            "CLAGENTIC_LOADOUT_PUSH_GIT_TRACE env var) for phase-level "
            "diagnosis -- see those flags' own help. Before pushing "
            "(create-PR path only), an OPTIONAL, DEFAULT-OFF pre-flight "
            "check (.clagentic/loadout/config.yaml push.contention_check) "
            "refuses when the checked-out branch looks like another unit of "
            "work already in flight in this checkout; a real refusal exits "
            f"{EXIT_WORKING_TREE_CONTENTION} -- see "
            "--override-contention-check's own help for the required "
            "escape hatch. TASK-ID GUARD (.clagentic/loadout/config.yaml "
            "push.task_id_guard_pattern): an OPTIONAL, deployment-configured "
            "regex checked against --title and every branch commit subject. "
            "NO PATTERN CONFIGURED -> this check is a strict NO-OP (nothing "
            "inspected, nothing blocked) -- byte-identical to today's "
            "behavior. Once a pattern IS configured, the default mode is "
            "BLOCK (push.task_id_guard_mode: off|warn|block overrides it); a "
            f"match in block mode exits {EXIT_TASK_ID_GUARD_VIOLATION}. See "
            "docs/verbs.md's `loadout-push` section for the full contract."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  echo '{\"body\":\"plain text PR body\"}' | \\\n"
            "    loadout-stage-body --caller builder --create-branch $(git rev-parse --abbrev-ref HEAD)\n"
            "  push --caller builder --title 'feat: add x' --body-env\n"
            "  echo '{\"body\":\"...\"}' | push --caller builder --title "
            "'feat: add x' --body-stdin\n"
            "  push --caller builder --update-pr --pr 42 --title 'new title'\n"
            "  push --caller builder   # fold: push new commits to the branch's open PR\n"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"push {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    parser.add_argument(
        "--caller",
        default=None,
        help=f"Role/name whose token is resolved via the credential provider. "
        f"Already-attested, opaque config key downstream (the credential "
        f"provider never re-authenticates it itself -- see "
        f"transport.credential_provider's module docstring). It must match "
        f"this process's own already attested invoking identity (transport."
        f"attestation.resolve_bound_identity) or the call is refused "
        f"fail-closed before any I/O (transport.caller_binding.bind_caller). "
        f"{_describe_omitted_caller()}",
    )
    add_identity_dir_argument(parser)
    parser.add_argument(
        "--title",
        default=None,
        help="PR title. Required to create a PR. Omit it to FOLD: from a "
        "branch that already has an open PR to --base, a push without "
        "--title pushes the new commits, makes no create call, reports that "
        "PR (pre_existing: true) and exits 0; with no open PR it exits "
        f"{EXIT_USAGE} before pushing. Validated against the "
        "Conventional Commits grammar (merge.title_gate, the same check "
        "the merge gate applies) before any push or PR call — see "
        "--skip-title-check.",
    )
    parser.add_argument(
        "--body-stdin",
        action="store_true",
        help="Read the PR body as JSON ({\"body\": \"...\"}) from stdin. "
        "Optional for --update-pr — omit to leave the existing body "
        "untouched. Mutually exclusive with --body-env; --body-env is "
        "usually the more ergonomic path when composing valid JSON inline "
        "is awkward -- see that flag's own help.",
    )
    parser.add_argument(
        "--body-env",
        action="store_true",
        dest="body_env",
        help="Read the PR body from a location this deployment already "
        "sanctioned and staged ahead of time -- a bare switch, "
        "no caller-supplied filesystem path anywhere. On the create path, "
        "stage first via `loadout-stage-body --caller <role> "
        "--create-branch <branch>`; this verb resolves its OWN current "
        "branch (git rev-parse --abbrev-ref HEAD) and requires the staged "
        "body's identity stamp to match. On --update-pr, stage via "
        "`loadout-stage-body --caller <role> --target-pr <n>` instead -- "
        "this verb checks the stamp against --pr. A missing stage or a "
        "mismatch exits EXIT_BODY_ENV_UNAVAILABLE. Mutually exclusive with "
        "--body-stdin; supplying both is a usage error. Optional for "
        "--update-pr — omit to leave the existing body untouched. "
        + BODY_ENV_NOT_EPHEMERAL_NOTE,
    )
    parser.add_argument(
        "--update-pr",
        action="store_true",
        dest="update_pr",
        help="Update an existing PR's title/body instead of pushing + "
        "creating a new one. Requires --pr and at least one of --title/"
        "--body-stdin/--body-env. No git push, no re-authoring. Supplying "
        "a body on this path ALSO requires exactly one of --replace-body/"
        "--append-body (see those flags) -- there is no default body mode.",
    )
    parser.add_argument("--pr", type=int, default=None, dest="pr_number", help="PR number to update.")
    body_mode_group = parser.add_mutually_exclusive_group()
    body_mode_group.add_argument(
        "--replace-body",
        action="store_true",
        dest="replace_body",
        help="On --update-pr, REPLACE the PR's existing body wholesale "
        "with the supplied --body-stdin/--body-env content. REQUIRED "
        "(together with --append-body, mutually exclusive with it) "
        "whenever a body is supplied on --update-pr -- there is no "
        "default body mode; supplying a body without one of these two "
        "flags is a usage error. Destructive: the prior body is gone. "
        "Ignored (has no effect) on the PR-create path, where there is no "
        "prior body to replace.",
    )
    body_mode_group.add_argument(
        "--append-body",
        action="store_true",
        dest="append_body",
        help="On --update-pr, APPEND the supplied --body-stdin/--body-env "
        "content to the PR's EXISTING body (read fresh via a GET "
        "immediately before the update PATCH, then joined with a blank-"
        "line separator) rather than replacing it. REQUIRED (together "
        "with --replace-body, mutually exclusive with it) whenever a body "
        "is supplied on --update-pr. Ignored on the PR-create path.",
    )
    parser.add_argument("--base", default="main", help="Base branch for the PR (default: main).")
    parser.add_argument(
        "--platform",
        choices=(PLATFORM_FORGEJO, PLATFORM_GITHUB),
        default=None,
        help="Target platform override. When omitted, auto-detected from "
        "the resolved git remote URL.",
    )
    parser.add_argument(
        "--repo",
        default="",
        help="Explicit owner/repo override. Required for --platform github. "
        "Derived from the git remote on Forgejo when omitted.",
    )
    parser.add_argument(
        "--repo-path",
        default="",
        dest="repo_path",
        help="Local path to the target repo root. Defaults to the git "
        "toplevel of the current working directory.",
    )
    parser.add_argument(
        "--git-host-base-url",
        default=None,
        help="Accepted for parity with the other loadout verbs' flag of "
        "the same name, but NOT currently consumed by any push-path API "
        "call in this verb: the Forgejo API base this verb actually calls "
        "is always derived from the git remote URL, regardless of this "
        f"flag. Ignored for GitHub. (default env fallback if it were "
        f"consumed: ${GIT_HOST_BASE_URL_ENV_VAR}, or "
        f"{DEFAULT_GIT_HOST_BASE_URL!r} if unset.)",
    )
    parser.add_argument(
        "--issue",
        type=_issue_number,
        default=None,
        dest="issue_number",
        help="Issue number this PR closes. When supplied, a 'Closes #NN' "
        "trailer is auto-injected if absent, and the push fails closed if "
        "the body ends up without a matching trailer. Omit when there is "
        "genuinely no linked issue.",
    )
    parser.add_argument(
        "--issue-task",
        default=None,
        dest="issue_task",
        help="Work item whose issue the configured lookup (user config "
        "issue_lookup) asks for. It is written nowhere. Without it --task-id "
        "counts, then the 'Task:' line of the body. Without the setting it "
        "changes nothing.",
    )
    parser.add_argument(
        "--task-id",
        default=None,
        dest="task_id",
        help="Opaque work-item ref for this invocation's dispatch envelope "
        "(schemas/common.json's task_id fragment). When supplied, a "
        "'Task: <task_id>' trailer is auto-injected into the PR body if "
        "absent (release.dispatch.parse_trailers reads this same trailer "
        "back out downstream). Never resolved or validated here -- passed "
        "through verbatim as an opaque string. Omit when the invocation "
        "carries no task_id (e.g. an ad-hoc mode).",
    )
    parser.add_argument(
        "--bot-name",
        default=None,
        help="Bot identity name to re-author commits to before push. "
        "Omit to skip re-authoring (see --require-bot-identity).",
    )
    parser.add_argument(
        "--bot-email",
        default=None,
        help="Bot identity email to re-author commits to before push. Must "
        "be supplied together with --bot-name.",
    )
    parser.add_argument(
        "--require-bot-identity",
        action="store_true",
        dest="require_bot_identity",
        help="Fail closed (EXIT_AUTHOR_MISMATCH) if --bot-name/--bot-email "
        "are not both supplied, instead of skipping re-authoring.",
    )
    parser.add_argument(
        "--allowed-namespace",
        action="append",
        dest="allowed_namespaces",
        default=None,
        help="Restrict the push target owner to this namespace. Repeatable. "
        "When omitted, falls back to CLAGENTIC_LOADOUT_ALLOWED_NAMESPACES "
        "(comma-separated); when neither is set, no namespace restriction "
        "is enforced.",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        dest="allowed_hosts",
        default=None,
        help="Restrict the Forgejo API host this invocation will attach a "
        "credential to (the host derived from the live git remote, NOT the "
        "--git-host-base-url flag -- see that flag's own help). Repeatable; "
        "each value is a bare 'host[:port]' or a full 'scheme://host[:port]' "
        "URL. When omitted, falls back to "
        "CLAGENTIC_LOADOUT_PUSH_ALLOWED_HOSTS (comma-separated); when "
        "neither is set AND no push_host_guard.allowed_hosts key is "
        "configured in the user-level config file, no host restriction is "
        "enforced. If that config key IS set, it is the CEILING: this flag "
        "and the env var can only NARROW it (never widen past it) -- see "
        "docs/integration.md's 'Host restriction (push)' section. A "
        f"mismatch exits {EXIT_HOST_DENIED} "
        f"({EXIT_HOST_DENIED}=EXIT_HOST_DENIED); a malformed or explicitly "
        f"null config value exits {EXIT_HOST_CONFIG_INVALID} "
        f"({EXIT_HOST_CONFIG_INVALID}=EXIT_HOST_CONFIG_INVALID) -- both "
        "before any credential is resolved. Independently of this list, "
        "credentialed requests go to the configured git host (same exit "
        "code). Ignored on --platform github "
        "(GitHub coordinate derivation from the git remote is not "
        "supported at all -- see --repo).",
    )
    parser.add_argument(
        "--skip-title-check",
        action="store_true",
        default=False,
        dest="skip_title_check",
        help="Bypass the Conventional Commits PR title gate (--title, on "
        "both create and --update-pr). Default: enforced. Use of this flag "
        "is logged to stderr for audit. On a non-conformant title, exits "
        f"{EXIT_PR_TITLE_INVALID} ({EXIT_PR_TITLE_INVALID}=EXIT_PR_TITLE_INVALID).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        dest="strict_cleanliness",
        help="Fail the pre-push cleanliness check instead of warning "
        "(create-PR path only). Untracked-and-unignored files matching a "
        "configured scratch pattern "
        "(.clagentic/loadout/config.yaml push.scratch_patterns, default: "
        "pr-body-*, *scratch*, *.diff-check*, HANDOFF.md) fail closed "
        f"before any push, exit {EXIT_SCRATCH_LITTER_FOUND} "
        f"({EXIT_SCRATCH_LITTER_FOUND}=EXIT_SCRATCH_LITTER_FOUND). Default: "
        "warn on stderr and continue.",
    )
    parser.add_argument(
        "--override-contention-check",
        action="store_true",
        default=False,
        dest="override_contention_check",
        help="OPERATOR ESCAPE HATCH for the working-tree contention "
        "pre-flight check (create-PR path only; a no-op unless "
        ".clagentic/loadout/config.yaml push.contention_check: true is set "
        "-- the check itself is default OFF). Proceed even though another "
        "unit of work appears to be in flight in this checkout (a checked-"
        "out branch matching push.in_flight_branch_pattern), and print that "
        "the refusal was overridden. Use this when you know the refusal is "
        "wrong -- e.g. a stale feature branch nobody is actively working "
        "from. See docs/verbs.md's `loadout-push` section for the full "
        "contract, including the accepted bounded gap (a build agent that "
        "has not yet created its own feature branch is invisible to this "
        f"check) this flag does not change. On a real refusal (no override), "
        f"exits {EXIT_WORKING_TREE_CONTENTION} "
        f"({EXIT_WORKING_TREE_CONTENTION}=EXIT_WORKING_TREE_CONTENTION).",
    )
    parser.add_argument(
        "--no-force-with-lease",
        action="store_true",
        default=False,
        dest="no_force_with_lease",
        help="No-op, kept for compatibility with callers that pass it. "
        "The push never forces, with or without this flag.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        dest="dry_run",
        help="Read-only push attempt through the SAME minted per-caller "
        "credential path, the SAME hermeticity pre-flight, and the SAME "
        "single git-push call site a real push uses (`git push --dry-run`) "
        "-- no ref is updated on the remote. Surfaces git's own lines and any "
        "`remote: `-prefixed sideband, with each remote location replaced, on "
        "stderr under the caller's own identity; pre-push hook output is "
        "withheld -- the sanctioned substitute for shelling "
        "out to raw git when a push fails opaquely. Skips PR creation/"
        "update and the post-push remote readback (nothing was pushed to "
        "read back). Combine with --verbose/--trace for phase-level "
        "detail. Ignored (has no effect) on --update-pr, which never "
        "pushes.",
    )
    parser.add_argument(
        "--verbose",
        "--trace",
        action="store_true",
        default=False,
        dest="verbose",
        help="Enable git's own verbose push output (`git push -v`) plus "
        "the GIT_TRACE passthrough (packet/hook/transport trace), so a "
        "failed push's phase -- local hook / transport / remote "
        "negotiation / server hook -- is distinguishable without server-"
        "side log access. This is the discoverable form of the "
        "CLAGENTIC_LOADOUT_PUSH_GIT_TRACE environment variable (still "
        "honored as a compat alias -- either turns on the identical "
        "passthrough). All trace output passes through the same "
        "redaction choke point every other push-failure field uses "
        "(push.push_redaction.redact_push_secrets) before it can reach "
        "stdout, stderr, or any raised message -- see docs/"
        "push-failure-reporting.md for exactly what is and is not "
        "redacted.",
    )
    parser.add_argument(
        "--merge-method",
        default=REAL_MERGE_METHOD,
        dest="merge_method",
        help="The RESOLVED merge method this repo/PR will land with -- "
        f"the SAME value the merge gate's own branch commit-subject check "
        f"keys on (merge.commit_subjects.REAL_MERGE_METHOD, default "
        f"{REAL_MERGE_METHOD!r}). Only affects the branch commit-subject "
        "check below; never forwarded to any push or PR-open call. Pass "
        "the value your dispatcher already resolves for this repo's "
        "eventual `loadout-merge --merge-method` call, so the two stay in "
        "sync rather than deriving the signal twice.",
    )
    parser.add_argument(
        "--skip-branch-commit-check",
        action="store_true",
        default=False,
        dest="skip_branch_commit_check",
        help="Bypass the push-time branch commit-subject check (create-PR "
        "path only, --merge-method='merge' repos only). Default: enforced. "
        "Before pushing, every commit in <fetched base>..HEAD is checked "
        "against the same Conventional Commits grammar the merge gate's "
        "commit-subject check (merge.commit_subjects) applies at merge "
        "time -- catching a branch that carries a stray, not-yet-landed "
        "merge commit from another PR minutes after it was introduced "
        "rather than hours later at the merge gate. A CommitCheckUnavailable"
        "Error (the fetch/log itself failing, e.g. origin unreachable) is a "
        "soft-fail: warned on stderr, never blocks the push. A found "
        f"offender exits {EXIT_STRAY_MERGE_COMMIT} "
        f"({EXIT_STRAY_MERGE_COMMIT}=EXIT_STRAY_MERGE_COMMIT). Use of this "
        "flag is logged to stderr for audit.",
    )
    parser.add_argument(
        "--skip-verify",
        action="store_true",
        default=False,
        dest="skip_verify",
        help="Do not run the repo's declared verification commands "
        "(.clagentic/loadout/config.yaml push.verify). Default: they run in "
        "the checkout at the head being pushed, before the PR is created "
        "(or, on --update-pr, before a body edit), their results are "
        "appended to the PR body, and a failing one refuses the push, exit "
        f"{EXIT_VERIFY_FAILED} ({EXIT_VERIFY_FAILED}=EXIT_VERIFY_FAILED). "
        "An entry declared detached_recorded starts a recorded test run and "
        f"exits {EXIT_VERIFY_PENDING} ({EXIT_VERIFY_PENDING}=EXIT_VERIFY_PENDING) "
        "naming the run, pushing nothing; call again once it ends. "
        "This flag is never silent: it is logged to stderr and recorded in "
        "the PR body. A no-op when push.verify is not configured.",
    )
    return parser


#: Pointer text appended to every --body-stdin content-validation failure
#: (lr-df5a11, operator-directed; lr-e1e2fb redesign; retired hand-write
#: fallback lr-efbcc6): names a copy-pasteable next step, not just "invalid
#: JSON," so a caller hitting this error comes away knowing exactly what to
#: run instead of improvising its own disk-staging location (the observed
#: failure mode this pointer exists to close -- staging a scratch file
#: inside .git/, under /root, or leaving it stray in the working tree, each
#: caught only by a human denying a permission prompt).
#:
#: --body-env (via loadout-stage-body --create-branch) is named as the
#: SOLE next step: it is the sanctioned mechanism (see this module's own
#: docstring, "BODY-INPUT ERGONOMICS") that removes the escaping step
#: entirely with NO caller-supplied filesystem path anywhere. A prior
#: revision of this pointer ALSO named a raw printf/echo-redirect two-step
#: staging fallback for a caller that "must use --body-stdin directly" --
#: that fallback is retired now that loadout-stage-body is guard-admitted
#: for every calling role this deployment runs (lr-1779c8);
#: naming a retired staging mechanism in this same error text would recreate
#: the exact contradiction this fix exists to close (a caller told to use
#: the sanctioned path AND handed a hand-write alternative in the same
#: breath).
_BODY_STDIN_STAGING_POINTER = (
    "RECOMMENDED: stage the body first via `loadout-stage-body --caller "
    "<role> --create-branch <branch>` (reading plain text from stdin, no "
    "JSON escaping required), then invoke this verb with --body-env instead "
    "of --body-stdin -- see that flag's own help and docs/integration.md."
)


def _unwrap_body_json(raw: bytes, *, source_label: str) -> str:
    """Decode + unwrap a `{"body": "<PR description>"}` JSON envelope,
    shared by every reader of that envelope shape (lr-2b20d2): both
    --body-stdin (typed directly by a caller) and --body-env (staged via
    `loadout-stage-body`, which documents this same {"body": ...} wrapper
    as its stdin contract) hand this function raw bytes and get back the
    unwrapped body string, or a BodyEmptyError naming exactly which
    reader's flag failed. Extracted from what was _read_body_stdin's
    inline logic so the two readers cannot drift out of agreement on what
    "the envelope" means -- see this module's BODY-INPUT ERGONOMICS
    docstring section for why the envelope exists at all, and this task's
    own history for why letting the two readers diverge is the defect
    class being closed here: *source_label* is only used for the
    caller-visible flag name in an error message (e.g. "--body-stdin" or
    "--body-env"), never to change unwrap behavior -- there is no
    content-sniffing here, the envelope is unconditionally required.
    """
    if len(raw) == 0:
        raise BodyEmptyError(
            f"{source_label} received empty input (0 bytes). The git host would "
            f"reject an empty PR body. {_BODY_STDIN_STAGING_POINTER}"
        )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BodyEmptyError(
            f"{source_label} does not contain valid JSON: {exc}. Expected "
            f'{{"body": "<PR description>"}}. {_BODY_STDIN_STAGING_POINTER}'
        ) from exc
    if not isinstance(parsed, dict):
        raise BodyEmptyError(
            f"{source_label} must contain a JSON OBJECT with a 'body' key; "
            f"got {type(parsed).__name__}. {_BODY_STDIN_STAGING_POINTER}"
        )
    body_value = parsed.get("body")
    if not isinstance(body_value, str) or not body_value.strip():
        raise BodyEmptyError(
            f"{source_label} has no non-empty 'body' string field "
            f"(got {body_value!r}). {_BODY_STDIN_STAGING_POINTER}"
        )
    return body_value


def _read_body_stdin() -> str:
    """Read + validate --body-stdin content. Raises BodyEmptyError (the
    shared push.errors vocabulary) on any validation failure; main()
    translates that to EXIT_BODY_EMPTY at the CLI boundary, mirroring how
    review.verb translates ReviewBodyStdinEmptyError."""
    raw = sys.stdin.buffer.read()
    return _unwrap_body_json(raw, source_label="--body-stdin")


def _read_body_env(
    *,
    staged: "_StagedBody",
    caller: str,
    create_branch: str | None = None,
    target_pr: int | None = None,
    stage_kwargs: dict | None = None,
) -> str:
    """Read + validate --body-env content (lr-e1e2fb): a body a caller's
    harness already staged via `loadout-stage-body`, using the SAME
    identity-stamped read-and-consume API
    (transport.body_env.read_caller_body_bytes) reviewer roles already use
    for the update/comment path. No filesystem path is ever supplied by
    this verb's own caller -- EXACTLY ONE of *create_branch* / *target_pr*
    is THIS VERB's own resolved binding (the current git branch for the
    create path, or --pr for --update-pr), never a value read from a
    caller-facing flag whose value could vary the staging LOCATION.

    UNWRAPS the staged {"body": "..."} JSON envelope via the same
    _unwrap_body_json helper --body-stdin uses (lr-2b20d2): loadout-stage-body
    stages JSON-wrapped content -- that is its documented stdin contract, the
    same one review.verb's and transport.git_host_api's own staged-body
    readers already parse -- so a verbatim-bytes read here was the sole
    outlier reader disagreeing with that contract, shipping the literal
    wrapper (escaped newlines, braces and all) as the PR body. There is no
    content-sniffing: the envelope is unconditionally required, exactly as
    it is for --body-stdin.

    Raises PushVerbError(code=EXIT_BODY_ENV_UNAVAILABLE) if no body is
    staged for this caller/binding (missing stage, or a mismatched
    identity stamp); raises BodyEmptyError if the staged content is missing,
    not valid JSON, or reads back empty/whitespace-only, mirroring
    --body-stdin's own refusals (the git host would reject an empty PR body
    either way).
    """
    try:
        pair = peek_caller_body(
            caller=caller, expect_create_branch=create_branch, expect_target_pr=target_pr,
            **(stage_kwargs or {}),
        )
    except BodyEnvError as exc:
        _fail(str(exc), code=EXIT_BODY_ENV_UNAVAILABLE)
    staged.pair = pair
    staged.caller = caller
    # The claim must resolve the root the peek just validated.
    staged.env = (stage_kwargs or {}).get("env")
    return _unwrap_body_json(pair.data, source_label="--body-env")


class _StagedBody:
    """Holds the --body-env pair this invocation read WITHOUT claiming it: a
    refusal before the first remote write leaves the pair on disk exactly as
    staged. `consume` is the single claim point, called only at the two
    first-remote-write sites; it requires the pair on disk to still equal the
    one read at the start, then deletes it."""

    def __init__(self) -> None:
        self.pair: StagedPair | None = None
        self.caller: str | None = None
        self.env: dict[str, str] | None = None
        self._claimed: ClaimedBody | None = None
        self._claimed_pair: StagedPair | None = None
        self._spent_note: str | None = None

    @property
    def pending(self) -> bool:
        return self.pair is not None

    def claim(self) -> None:
        """Claim the pair read at the start so no other invocation can use
        it; it stays recoverable until `consume` or `restore`. No-op when
        nothing was read. Exits 28 when the pair changed since it was read."""
        pair, self.pair = self.pair, None
        if pair is None:
            return
        try:
            self._claimed = claim_caller_body(caller=self.caller, expected=pair, env=self.env)
        except BodyEnvError as exc:
            _fail(str(exc), code=EXIT_BODY_ENV_UNAVAILABLE)
        self._claimed_pair = pair

    def consume(self, reason: str | None = None) -> None:
        """Delete the pair (claiming it first when not yet claimed). No-op
        when nothing was read or it was already spent. *reason*, when given,
        is what the failure message says about why the pair was not kept."""
        if self._claimed is None:
            self.claim()
        claimed, self._claimed = self._claimed, None
        if claimed is None:
            return
        claimed.consume()
        if reason is not None:
            self._spent_note = f"push: the staged --body-env pair was not kept: {reason}"

    def discard_claim(self) -> None:
        """Delete a pair that is claimed but not yet spent or restored; a
        no-op otherwise, and never claims by itself."""
        claimed, self._claimed = self._claimed, None
        if claimed is not None:
            claimed.consume()

    def restore(self) -> None:
        """Return a claimed pair to its public slot after a failure before
        any ref reached the remote, so a retry reads it again. A newer stage
        in the slot wins and the claimed copy is deleted."""
        claimed, self._claimed = self._claimed, None
        if claimed is None:
            return
        try:
            if claimed.restore():
                self.pair, self._claimed_pair = self._claimed_pair, None
                return
            self._spent_note = (
                "push: the staged --body-env pair was not kept: a newer pair was "
                "staged for this binding after this push started; that newer pair "
                "is untouched and the pair this push read was deleted"
            )
        except OSError as exc:
            claimed.consume()
            self._spent_note = (
                f"push: the staged --body-env pair was not kept: it could not be "
                f"returned to its slot ({exc.strerror or exc}); re-stage via "
                f"loadout-stage-body before retrying"
            )

    def refusal_note(self) -> str | None:
        """What is true about the pair after a refusal: kept (with its
        expiry) or why it was not; None when there is nothing to say."""
        if self._spent_note is not None:
            return self._spent_note
        if self.pair is None:
            return None
        expires = datetime.fromtimestamp(self.pair.expires_at, tz=timezone.utc)
        return (
            f"push: no remote write happened and the staged --body-env pair "
            f"under {str(self.pair.staging_root)!r} was left as staged; it "
            f"stays usable for a corrected retry until "
            f"{expires.strftime('%Y-%m-%dT%H:%M:%SZ')} (stamp age limit), "
            f"and only while the staging root resolves to the same directory."
        )


def _check_title_gate(
    args: argparse.Namespace, owner: str, repo: str, *, project_root: Path
) -> None:
    """Run the shared Conventional Commits title gate (merge.title_gate,
    reused verbatim — lr-6067) against --title when one is supplied, on
    BOTH the PR-open and --update-pr paths: a retitle via --update-pr can
    introduce an invalid title exactly as an open can.

    A no-op when --title was not supplied (e.g. an --update-pr call that
    only changes the body) — there is nothing to validate. No PR number
    exists yet at PR-open time, so `pr_number=None`; the merge gate's own
    call (merge.verb, unchanged by this) always has a real PR number, since
    a merge only ever targets an existing PR.

    Raises merge.errors.TitleInvalidError, caught at the CLI boundary in
    main() and mapped to EXIT_PR_TITLE_INVALID; a no-op when
    --skip-title-check was passed (logged here for audit, mirroring
    merge.verb's own bypass logging).

    ALSO runs the task-id guard (lr-4005f5, task_id_guard) against the SAME
    --title string, after the grammar check above — an unrelated,
    independent, deployment-config-gated check over the same value, ordered
    so the more commonly hit grammar failure surfaces first.
    """
    if args.title is None:
        return
    if args.skip_title_check:
        print(
            f"push: PR title gate BYPASSED via --skip-title-check for "
            f"{owner}/{repo} (title={args.title!r})",
            file=sys.stderr,
        )
    pr_number = args.pr_number if args.update_pr else None
    check_pr_title(args.title, pr_number, owner, repo, skip=args.skip_title_check)

    _run_task_id_guard_title_check(args, project_root=project_root)


def _run_task_id_guard_title_check(args: argparse.Namespace, *, project_root: Path) -> None:
    """Task-id guard, PR-title surface (lr-4005f5, task_id_guard) — refuses
    (mode="block") or warns (mode="warn") when --title matches the
    deployment's own configured `push.task_id_guard_pattern`. A strict no-op
    with no pattern configured (see task_id_guard's own module docstring,
    "NO-OP BY DEFAULT") — byte-identical to today's behavior on every repo
    that has not opted in.

    Runs AFTER the Conventional Commits title gate above: unrelated,
    independent checks over the SAME string, ordered so a caller sees the
    grammar failure first (the more commonly hit check) before this
    deployment-specific one.
    """
    if args.title is None:
        return
    config = load_task_id_guard_config(project_root)
    warning = check_task_id_guard(
        args.title, field="PR title", pattern=config.pattern, mode=config.mode
    )
    if warning:
        print(f"push: WARNING -- {warning}", file=sys.stderr)


def _run_contention_check(
    project_root: Path, *, override: bool, branch: str
) -> None:
    """Optional, config-gated pre-flight working-tree contention check
    (lr-78a584, push.contention_check) -- refuses when another unit of work
    already appears to be in flight in this checkout.

    DEFAULT OFF: `push.contention_config.load_contention_config` returns
    `enabled=False` unless a repo has explicitly set
    `.clagentic/loadout/config.yaml` `push: contention_check: true` --
    `check_working_tree_contention` itself short-circuits before reading any
    git state when disabled, so an unconfigured repo's behavior is
    byte-identical to before this check existed.

    Runs BEFORE token resolution and BEFORE
    `push.identity.pin_commits_to_bot_identity` (the actual commit-history
    mutation this check exists to gate -- a re-authoring rewrite of HEAD
    via new commit objects + `git update-ref`, lr-ac7bb0) -- a refusal here
    must never spend a token mint or touch history first.

    *branch* names the branch this invocation is itself pushing; that branch
    is never counted as other work in flight (it is always the checked-out
    branch, so counting it refused every push). It is matched by its full
    `refs/heads/` ref, so a differently-named local branch such as
    `origin/<branch>` is still other work.

    Raises push.contention_check.WorkingTreeContentionError when contention
    is found and *override* is False; caught at the CLI boundary in main()
    and mapped to EXIT_WORKING_TREE_CONTENTION. When *override* is True and
    contention WAS found, this prints an explicit "overridden" line to
    stderr rather than proceeding silently -- an override that leaves no
    trace of having fired is not meaningfully different from no override
    existing at all (see push.contention_check's own module docstring,
    defect (2) of the predecessor this check replaces).
    """
    config = load_contention_config(project_root)
    try:
        verdict = check_working_tree_contention(
            project_root,
            enabled=config.enabled,
            branch_pattern=config.branch_pattern,
            override=override,
            own_branches=own_branch_refs(branch),
        )
    except WorkingTreeContentionError as exc:
        _fail(str(exc), code=EXIT_WORKING_TREE_CONTENTION)
        return  # pragma: no cover -- _fail always raises
    if verdict.overridden:
        print(
            f"push: WARNING -- working-tree contention check OVERRIDDEN via "
            f"--override-contention-check ({verdict.reason}) -- proceeding "
            f"anyway.",
            file=sys.stderr,
        )


def _run_cleanliness_check(project_root: Path, *, strict: bool) -> None:
    """Pre-push scratch-litter check (lr-d7a8, push.cleanliness_check).

    The push verb never runs `git add` (safe by design), so it can push
    silently with unignored, untracked scratch litter still sitting in the
    tree unless something flags it. This is that flag: a config-driven
    pattern list (push.cleanliness_config, .clagentic/loadout/config.yaml
    `push.scratch_patterns`) matched against
    `git ls-files --others --exclude-standard` (untracked AND unignored
    only — a gitignored scratch file is silent, per task requirement).

    Default: WARN to stderr, listing every matched file and which pattern
    matched, and continue. `strict=True`: the SAME matches raise
    ScratchLitterFoundError, caught at the CLI boundary in main() and
    mapped to EXIT_SCRATCH_LITTER_FOUND — no push, no PR call.

    TOOL-ALTITUDE (lr-d7a8): this decision belongs to the verb itself, not
    a guard hook or the merge gate — it never touches the working tree.

    A CleanlinessCheckError (the underlying `git ls-files` call itself
    failing) is treated as a soft-fail: warned to stderr and otherwise
    ignored, never blocking a push over the check's own execution failure
    (a --strict caller who wants a hard failure here can already read the
    warning and treat it as a signal in CI).
    """
    patterns = load_scratch_patterns(project_root).patterns
    try:
        matches = check_cleanliness(project_root, patterns=patterns, strict=strict)
    except CleanlinessCheckError as exc:
        print(f"push: pre-push cleanliness check could not run -- {exc}", file=sys.stderr)
        return

    if matches:
        listed = "\n".join(f"  {path!r} (matched pattern {pattern!r})" for path, pattern in matches)
        print(
            f"push: WARNING -- untracked, unignored scratch litter found "
            f"before push:\n{listed}",
            file=sys.stderr,
        )


def _run_branch_commit_check(
    project_root: Path,
    *,
    base_branch: str,
    remote: str,
    merge_method: str,
    skip: bool,
    token: str | None = None,
    temp_parent: str | None = None,
) -> None:
    """Push-time branch commit-subject check (lr-dd1742,
    push.branch_commit_check) -- catches a branch carrying a stray,
    not-yet-landed merge commit from another PR at push time instead of
    hours later at the merge gate (merge.commit_subjects' own
    EXIT_COMMIT_SUBJECT_INVALID). No-op for any *merge_method* other than
    "merge" (see push.branch_commit_check's own docstring for why this
    reuses merge.commit_subjects.REAL_MERGE_METHOD rather than a second
    signal), and when *skip* is True (logged here for audit, mirroring
    _check_title_gate's own bypass logging).

    A CommitCheckUnavailableError (the underlying git fetch/log failing --
    unreachable origin, no such base branch) is a SOFT-FAIL: warned on
    stderr, never blocks the push -- this check's own inability to run must
    never refuse a push that would otherwise be clean, exactly like
    _run_cleanliness_check's own CleanlinessCheckError handling.

    Raises push.branch_commit_check.StrayMergeCommitError when at least one
    offending commit is found; caught at the CLI boundary in main() and
    mapped to EXIT_STRAY_MERGE_COMMIT.
    """
    if skip:
        print(
            f"push: branch commit-subject check BYPASSED via "
            f"--skip-branch-commit-check for {project_root} "
            f"(base={base_branch!r})",
            file=sys.stderr,
        )
        return
    try:
        check_branch_for_stray_merge_commits(
            project_root, base_branch, merge_method=merge_method, remote=remote, skip=False,
            token=token, **temp_parent_kwargs(temp_parent),
        )
    except CommitCheckUnavailableError as exc:
        print(
            f"push: branch commit-subject check could not run -- {exc}",
            file=sys.stderr,
        )


def _run_task_id_guard_commit_check(
    project_root: Path,
    *,
    base_branch: str,
    remote: str,
    token: str | None = None,
    temp_parent: str | None = None,
) -> None:
    """Task-id guard, branch-commit-subject surface (lr-4005f5,
    task_id_guard) -- refuses (mode="block") or warns (mode="warn") when any
    commit in `<fetched base>..HEAD` carries a subject (first line only)
    matching the deployment's own configured `push.task_id_guard_pattern`.

    UNCONDITIONAL ON merge_method (unlike `_run_branch_commit_check`
    above): this is a push-time backstop against a task id reaching PERMANENT
    history at all -- it fires regardless of how this repo eventually merges,
    since a squash/rebase-merge repo still carries the branch commit in its
    own reflog/PR-diff history even though the resulting merge commit's own
    subject is rewritten from the PR title. The merge-time gate
    (merge.commit_subjects, extended lr-4005f5) is the one that stays
    merge_method='merge'-scoped -- see that module's own docstring for why
    ONLY a real, non-squash merge lands a branch subject on the base branch
    verbatim.

    A strict no-op with no pattern configured (task_id_guard's own
    "NO-OP BY DEFAULT") -- reuses `push.branch_commit_check.
    fetch_branch_commit_subjects`, the SAME fetch+log primitive
    `_run_branch_commit_check` already uses, rather than a second `git
    fetch`/`git log` round-trip over the same range.

    A CommitCheckUnavailableError (the underlying git fetch/log failing) is
    a SOFT-FAIL: warned on stderr, never blocks the push -- mirrors
    `_run_branch_commit_check`'s own posture exactly (this check's own
    inability to run must never refuse a push that would otherwise be
    clean).

    *token* is the minted token, presented only to an anchored http(s)
    destination by the shared hermetic fetch primitive.

    Raises task_id_guard.TaskIdGuardViolation on the first matching commit
    subject (mode="block"); caught at the CLI boundary in main() and mapped
    to EXIT_TASK_ID_GUARD_VIOLATION.
    """
    config = load_task_id_guard_config(project_root)
    if config.pattern is None:
        return

    try:
        subjects = fetch_branch_commit_subjects(
            project_root, base_branch, remote=remote, token=token,
            **temp_parent_kwargs(temp_parent),
        )
    except CommitCheckUnavailableError as exc:
        print(
            f"push: task-id guard commit-subject check could not run -- {exc}",
            file=sys.stderr,
        )
        return

    for sha, subject in subjects:
        warning = check_task_id_guard(
            subject,
            field=f"branch commit subject ({sha})",
            pattern=config.pattern,
            mode=config.mode,
        )
        if warning:
            print(f"push: WARNING -- {warning}", file=sys.stderr)


#: Values of the `verification` field in the success envelope: what the verb
#: did about the repo's declared `push.verify` checks on this invocation.
VERIFICATION_RAN = "ran"
VERIFICATION_SKIPPED_DIRTY_TREE = "skipped_dirty_tree"
VERIFICATION_SKIPPED_NOT_PR_HEAD = "skipped_not_pr_head"
VERIFICATION_SKIPPED_NO_NEW_COMMITS = "skipped_no_new_commits"
VERIFICATION_SKIPPED_FLAG = "skipped_flag"
#: No check ran: a passed record exists for every declared check at this head.
VERIFICATION_REUSED = "reused"
VERIFICATION_NONE = "none"


#: A full object name in either git object format (SHA-1 or SHA-256).
_FULL_SHA_RE = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _checkout_head_sha(project_root: Path) -> str | None:
    """The full (40- or 64-hex) commit the checkout at *project_root* is on,
    or None when it cannot be read (not a git work tree, git failure)."""
    import subprocess

    probe = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(project_root),
        capture_output=True, text=True,
    )
    sha = probe.stdout.strip()
    if probe.returncode != 0 or not _FULL_SHA_RE.match(sha):
        return None
    return sha


#: How many dirty entries the dirty-tree skip message lists before an
#: "and M more" tail.
DIRTY_ENTRIES_SHOWN = 5


@dataclass(frozen=True)
class DirtyTree:
    """Uncommitted state of a checkout in git's default status view."""

    #: One `git status --short` line per entry; an untracked directory is a
    #: single entry, not one per file inside it.
    entries: tuple[str, ...]
    #: True when there is at least one entry and every entry is untracked.
    untracked_only: bool

    @property
    def count(self) -> int:
        return len(self.entries)


def _dirty_tree(project_root: Path) -> DirtyTree | None:
    """The checkout's uncommitted entries: tracked changes (staged or not) plus
    untracked, non-ignored paths, with an untracked directory collapsed to one
    entry as `git status` shows it. No entries means a clean tree; None means
    the state could not be read, which callers must not treat as clean."""
    import subprocess

    # Submodules are asked for explicitly: the repository's submodule.<name>.ignore or
    # diff.ignoreSubmodules would hide a changed one.
    probe = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"],
        cwd=str(project_root), capture_output=True, text=True,
    )
    if probe.returncode != 0:
        return None
    entries = tuple(line.rstrip() for line in probe.stdout.splitlines() if line.strip())
    return DirtyTree(
        entries=entries,
        untracked_only=bool(entries) and all(e.startswith("??") for e in entries),
    )


def _dirty_skip_message(tree: DirtyTree | None) -> str:
    """The stderr line for a push.verify skip caused by a dirty tree."""
    if tree is None:
        shown = "an unreadable number of path(s)"
    else:
        shown = f"{tree.count} path(s)"
        if tree.untracked_only:
            shown += " (untracked-only)"
        listed = list(tree.entries[:DIRTY_ENTRIES_SHOWN])
        hidden = tree.count - len(listed)
        if hidden > 0:
            listed.append(f"and {hidden} more")
        shown += ": " + ", ".join(listed)
    return (
        f"push: push.verify checks SKIPPED -- the checkout has "
        f"uncommitted changes in {shown}; verification would not describe the PR."
    )


def _report_base_refs(remote_name: str, base: str) -> tuple[str, str]:
    """The refs the push reports compare the branch against, in order: the
    remote-tracking ref of *base* first, because a local *base* branch that is
    behind its remote makes every report describe commits the branch does not
    carry; the bare *base* second, for a checkout with no remote-tracking ref.
    Every path that runs the reports takes its refs from here."""
    return (identity.remote_tracking_ref(remote_name, base), base)


def _report_base_remote(
    args: argparse.Namespace, api_base: str, owner: str, repo: str, project_root: Path
) -> str:
    """The remote the report base refs are read from: the one whose URL names
    the PR target (host, owner, repo), not the head branch's tracking remote.
    The host is GitHub's on the GitHub path, else the host of *api_base*."""
    anchor = f"https://{DEFAULT_GITHUB_HOSTNAME}" if args.platform == PLATFORM_GITHUB else api_base
    host = urllib.parse.urlsplit(anchor).hostname or ""
    return git_coords.remote_naming_repo(
        host, owner, repo, git_coords.current_branch(project_root), project_root
    )


@dataclass(frozen=True)
class _ReuseRequest:
    """The head a caller has proven to be the one being pushed or updated, and
    the repository it is in: the two facts a passed record must match for its
    run to stand in for a new one."""

    head_sha: str
    owner: str
    repo: str
    #: A last check a caller makes only once a passed record has been found
    #: (so the common no-record case costs nothing): true when the head is
    #: still what it proved. None means nothing further to confirm.
    confirm: Callable[[], bool] | None = None


def _reusable_verify_records(
    entries: Sequence[VerifyEntry], request: _ReuseRequest, project_root: Path
) -> tuple[VerdictRecord, ...] | None:
    """The passed record of every declared check at the request's head, or None
    when any check lacks one (the checks then run as usual)."""
    tree_sha = _tree_sha_of(project_root, request.head_sha)
    if tree_sha is None:
        return None
    return passed_records_at_head(
        records_root(),
        [gate_name(KIND_PUSH_VERIFY, entry.name) for entry in entries],
        request.head_sha,
        repo=f"{request.owner}/{request.repo}",
        tree_sha=tree_sha,
        untrusted_roots=(project_root,),
    )


def _run_verification(
    project_root: Path,
    *,
    body: str | None,
    skip: bool,
    tested_sha: str | None = None,
    results_out: list[VerifyResult] | None = None,
    profile_items_out: list[CompletenessItem] | None = None,
    base_refs: Sequence[str] = (),
) -> str | None:
    """Body-only view of `_run_verification_outcome`."""
    return _run_verification_outcome(
        project_root, body=body, skip=skip, tested_sha=tested_sha,
        results_out=results_out, profile_items_out=profile_items_out,
        base_refs=base_refs,
    )[0]


def _run_verification_outcome(
    project_root: Path,
    *,
    body: str | None,
    skip: bool,
    tested_sha: str | None = None,
    results_out: list[VerifyResult] | None = None,
    profile_items_out: list[CompletenessItem] | None = None,
    base_refs: Sequence[str] = (),
    reuse: _ReuseRequest | None = None,
    reused_out: list[VerdictRecord] | None = None,
    repo: str | None = None,
    head_sha: str | None = None,
) -> tuple[str | None, str, str | None]:
    """Run the repo's declared `push.verify` commands (push.verify_run) in
    *project_root* and return (body, outcome, tested sha): *body* with a
    `## Verification` section appended recording the outcome, one of the
    VERIFICATION_* values, and *tested_sha* when the checks actually ran.
    *tested_sha* is stamped into the section only when the caller has
    confirmed it is the commit under test (the `--update-pr` path); otherwise
    the section carries no stamp.

    With nothing configured, returns *body* unchanged -- byte-identical to a
    build without this feature, including when *skip* is set (there is
    nothing to skip, so nothing to record). With *skip*, no command runs; the
    bypass is logged to stderr and written into the returned body so a
    reader of the PR can see it was not verified. When *body* is None and
    something ran or was skipped, the returned body is the section alone, so
    the record is never lost; a caller that passed None must treat the result
    as an addition to an existing body, not a replacement.

    *results_out*, when given, receives every result the run produced, the
    failing one included, so the caller can leave a verdict record for each.
    *profile_items_out*, when given, receives the profile completeness items
    this step printed, so the records point at the very read that was reported
    rather than at a second read the checks or the push could have outrun.
    *base_refs* are the refs the branch's base may be found under, first
    resolvable first; with any, a breaking change to the repository's declared
    interface is reported with its consumers (push.interface_report), and a
    public symbol the branch adds that nothing calls or tests is reported
    (push.uncalled_report), as is the behaviour the branch removes
    (push.removed_report), before anything is skipped or run, and none
    changes the outcome.

    *reuse*, when given by a caller that has proven the head is the one under
    verification with a clean tree, lets a passed verdict record for every
    declared check at that head stand in for a new run: nothing runs, the
    section names each reused record, the outcome is VERIFICATION_REUSED and
    the records go to *reused_out*. With any check lacking one, the checks run.

    An entry declared `detached_recorded` is not waited for: it is started as a
    recorded detached run, or its run is read back (push.detached_verify), before
    any other check runs. *repo* is the `owner/repo` the run is keyed by, and
    *head_sha* the head the caller resolved for this call, which the run must be of.

    Raises push.verify_config.InvalidVerifyConfigError for malformed config,
    push.verify_run.VerificationFailedError on the first failing check, and
    push.detached_verify.DetachedVerifyPendingError / DetachedVerifyRefusedError
    for a detached entry that is not finished or cannot stand; all are mapped to
    exit codes in main().
    """
    entries = load_verify_entries(project_root)
    profile_items = profile_report.read_items(project_root)
    profile_report.print_items(profile_items)
    if profile_items_out is not None:
        profile_items_out.extend(profile_items)
    if base_refs:
        interface_report.print_notice(project_root, base_refs)
        uncalled_report.print_notice(project_root, base_refs)
        removed_report.print_notice(project_root, base_refs)
    if not entries:
        return body, VERIFICATION_NONE, None
    if skip:
        names = ", ".join(e.name for e in entries)
        print(
            f"push: verification BYPASSED via --skip-verify for {project_root} "
            f"(checks not run: {names})",
            file=sys.stderr,
        )
        return (
            _with_section(body, render_skipped_section(entries)),
            VERIFICATION_SKIPPED_FLAG,
            None,
        )
    reusable = _reusable_verify_records(entries, reuse, project_root) if reuse else None
    if reuse is not None and reusable is not None and (
        reuse.confirm is None or reuse.confirm()
    ):
        print(
            f"push: push.verify checks REUSED at {reuse.head_sha} -- passed record(s) "
            f"{', '.join(record.id for record in reusable)}; no check was run",
            file=sys.stderr,
        )
        if reused_out is not None:
            reused_out.extend(reusable)
        return (
            _with_section(body, render_reused_section(reusable, reuse.head_sha)),
            VERIFICATION_REUSED,
            reuse.head_sha,
        )
    try:
        precomputed = _resolve_detached_entries(entries, project_root, repo, head_sha)
        print(
            f"push: running {len(entries) - len(precomputed)} verification check(s) in {project_root}",
            file=sys.stderr,
        )
        results = run_verifications(entries, project_root, precomputed=precomputed)
    except VerificationFailedError as exc:
        if results_out is not None:
            results_out.extend(exc.results)
        raise
    if results_out is not None:
        results_out.extend(results)
    return (
        _with_section(body, render_verification_section(results, tested_sha)),
        VERIFICATION_RAN,
        tested_sha,
    )


def _resolve_detached_entries(
    entries: Sequence[VerifyEntry], project_root: Path, repo: str | None, head_sha: str | None
) -> dict[str, VerifyResult]:
    """The passed result of every `detached_recorded` entry, read from its recorded
    run (started first when none exists); empty when no entry is detached. Raises
    DetachedVerifyPendingError or DetachedVerifyRefusedError when one is not finished
    or cannot stand."""
    if not any(entry.detached_recorded for entry in entries):
        return {}
    tree_sha = _tree_sha_of(project_root, head_sha) if head_sha else None
    if head_sha is None or tree_sha is None:
        _fail(
            f"push.verify: a detached_recorded check needs the checkout's head commit and tree, "
            f"and git could not read them in {project_root}",
            code=EXIT_VERIFY_FAILED,
        )
    dirty = _dirty_tree(project_root)
    context = DetachedContext(
        project_root=project_root,
        repo=repo or str(project_root.resolve()),
        head_sha=head_sha,
        tree_sha=tree_sha,
        clean=dirty is not None and dirty.count == 0,
    )
    return resolve_detached_entries(tuple(entries), context)


def _with_section(body: str | None, section: str) -> str:
    """*body* with *section* appended, or *section* alone when no body was
    supplied -- a verification outcome is never dropped for want of a body."""
    return section if body is None else append_section(body, section)


def _tree_sha_of(project_root: Path, head_sha: str) -> str | None:
    """The tree object of *head_sha* in the checkout, or None when git cannot
    say (the commit is not in this object database)."""
    import subprocess

    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{head_sha}^{{tree}}"],
        cwd=str(project_root), capture_output=True, text=True,
    )
    tree = probe.stdout.strip()
    return tree if probe.returncode == 0 and _FULL_SHA_RE.match(tree) else None


def _create_path_reuse_request(
    args: argparse.Namespace,
    owner: str,
    repo: str,
    head_sha: str | None,
    remote_name: str,
    branch: str,
    project_root: Path,
    *,
    token: str,
    temp_parent: str | None,
) -> _ReuseRequest | None:
    """The request that lets the create path reuse a passed record. Reuse is
    confirmed only from a clean checkout whose head the remote already holds,
    read with `git ls-remote`, never from a local tracking ref: a stale ref must
    not stand in for the remote."""
    if args.skip_verify or head_sha is None:
        return None

    def _remote_holds_head_from_a_clean_tree() -> bool:
        dirty_tree = _dirty_tree(project_root)
        if dirty_tree is None or dirty_tree.count > 0:
            return False
        try:
            readback = read_remote_head(
                remote_name, branch, project_root, token=token,
                **temp_parent_kwargs(temp_parent),
            )
        except RemoteReadbackError:
            return False
        return readback.remote_head_sha == head_sha

    return _ReuseRequest(
        head_sha, owner, repo, confirm=_remote_holds_head_from_a_clean_tree
    )


def _emit_verify_records(
    results: list[VerifyResult],
    *,
    head_sha: str,
    project_root: Path,
    owner: str,
    repo: str,
    profile_items: Sequence[CompletenessItem],
) -> list[str]:
    """Leave one verdict record per verification result, for *head_sha*: the
    commit the remote holds (create path) or the PR head the checkout was
    proven to be (update path), never a head read before commits were
    re-authored. The exit is the command's own; a run that timed out or never
    started records -1. A run with no test result (ended by a signal, or the
    test verb's own no-result exit) writes no record: it measured nothing, and a
    record of it would displace a completed pass at the same head. The gate then
    reads as not measured, or by the completed record. A write that fails is
    reported and leaves the gate reading as not measured. *profile_items* are the
    completeness items the verification step already read and printed; they are
    never read again here. Returns the ids written."""
    if not results:
        return []
    tree_sha = _tree_sha_of(project_root, head_sha)
    evidence = profile_report.evidence_ref(profile_items)
    ids: list[str] = []
    for result in results:
        if result.no_result:
            print(
                f"push: push.verify check {result.name!r} ended with no result "
                f"({result.status_label}); no verdict record was written for it",
                file=sys.stderr,
            )
            continue
        record = try_emit_record(
            "push",
            gate=gate_name(KIND_PUSH_VERIFY, result.name),
            head_sha=head_sha,
            tool="loadout-push",
            exit=result.exit_code if result.exit_code is not None else -1,
            started=result.started or utc_timestamp(),
            finished=result.finished or utc_timestamp(),
            tree_sha=tree_sha,
            repo=f"{owner}/{repo}",
            evidence_ref=evidence,
            untrusted_roots=(project_root,),
        )
        if record is not None:
            ids.append(record.id)
    return ids


def _resolve_repo_root(repo_path_override: str) -> Path:
    if repo_path_override:
        p = Path(repo_path_override).resolve()
        if not p.is_dir():
            raise PushUsageError(
                f"--repo-path {repo_path_override!r} does not exist or is not a directory"
            )
        return p
    import subprocess

    probe = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if probe.returncode == 0 and probe.stdout.strip():
        return Path(probe.stdout.strip()).resolve()
    return Path.cwd()


def _resolve_effective_bot_identity(
    bot_name: str | None,
    bot_email: str | None,
    *,
    caller: str,
    platform: str,
    config_root: str | Path | None = None,
    provider_verified_app_slug: str | None = None,
) -> tuple[str | None, str | None, str]:
    """Resolve the (name, email) to re-author commits to, PLUS a source label
    for diagnostics. Precedence (lr-f145d2, most-specific first; lr-43c8d7
    inserts tier 2 below tier 1's old position):

      1. --bot-name/--bot-email (CLI, always wins when BOTH are supplied on
         this invocation's own argv).
      2. PROVIDER-VERIFIED (lr-43c8d7 ADDITION): when *caller* is a
         recognized agent caller on GitHub (same gate as the tier below) AND
         *provider_verified_app_slug* is non-empty, the bot identity is
         derived from THAT value -- a credential-minting provider's own
         broker-verified App slug (transport.credential_provider.
         ResolvedToken.app_slug), checked against reality at token-mint
         time, rather than an operator-typed `github_app.slugs.<caller>`
         config entry naming the SAME fact. See "PROVIDER-VERIFIED TIER"
         below for the full rationale and non-goals.
      3. Derived from *caller* + config (push.agent_identity), when *caller*
         is a recognized agent caller (present in this deployment's declared
         `github_app.callers` registry) AND *platform* is `PLATFORM_GITHUB`
         -- see below. This is now the STANDALONE FALLBACK within the
         recognized-agent-caller gate: reached when tier 2 has nothing to
         offer (no provider, or a provider that supplied an empty
         app_slug -- both real, non-error states).
      4. push.identity_config.load_builder_identity (the deployment-tier
         `builder_identity:` user-config section, lr-4e8a43 task ADDITION 2).
      5. Neither (source "none") -- ONLY reachable when *caller*/*platform*
         is NOT a recognized agent caller on GitHub; see FAIL-CLOSED below.

    DERIVED-FROM-CALLER, UNCONDITIONAL FOR A RECOGNIZED AGENT CALLER ON
    GITHUB (lr-f145d2, restating lr-0902ba remediation item 1): lr-4e8a43
    wired load_builder_identity into this verb, but shipped OPT-IN -- with
    no `builder_identity:` section configured, re-authoring silently
    no-ops and this verb inherits ambient git config. Verified live: a
    deployment that had ALREADY declared a caller -> GitHub App slug
    mapping (`github_app.slugs`/`github_app.callers`, the SAME config
    `review.github_backend.resolve_own_login` and
    `merge.reviewer_login.resolve_reviewer_login` already derive bot LOGINS
    from) still produced commits attributed to the invoking human's own
    personal account, because nothing derived a bot COMMIT identity from
    that already-declared mapping. This tier closes that gap: for a
    recognized agent caller pushing to GitHub, the bot identity is derived
    from data the deployment already provided for token minting -- no
    second identity string to configure, no new required config key.

    PLATFORM IS PART OF THE GATE, NOT THE RESOLVER'S FAILURE PATH
    (lr-f145d2 follow-up, post-review correction): an earlier revision
    gated only on caller here and let resolve_agent_bot_identity raise for
    a non-GitHub platform, which converted EVERY Forgejo push from a
    recognized agent caller -- the overwhelming majority of a typical
    deployment's actual push traffic -- into a hard EXIT_AUTHOR_MISMATCH
    failure with no fix available. is_recognized_agent_caller now takes
    *platform* directly and returns False for any non-GitHub platform,
    so a Forgejo push from a recognized caller never enters tier 2 at all
    and falls through to tier 3/4 exactly as it did before this module
    existed -- see is_recognized_agent_caller's own docstring for the full
    account.

    FAIL-CLOSED FOR A RECOGNIZED AGENT CALLER ON GITHUB (task requirement,
    NOT additive): when *caller*+*platform* is_recognized_agent_caller but
    resolve_agent_bot_identity cannot resolve an identity for it (no
    github_app.slugs.<caller> entry configured), this function raises
    AgentBotIdentityNotResolvableError rather than falling through to tier 3
    or tier 4 -- today's ambient-git-config inherit fallback is
    UNREACHABLE for a recognized agent caller on GitHub. This is the one
    FAIL path in this function that is not "config present but malformed"
    (that is InvalidBuilderIdentityConfigError, tier 3, unchanged from
    lr-4e8a43).

    EXTERNAL-USER SAFETY (task non-negotiable constraint, argued explicitly
    in this task's own PR body): tier 2/3 is gated on
    is_recognized_agent_caller, which itself requires *platform* to be
    GitHub AND a NON-EMPTY `github_app.callers` list to be configured at
    all. A deployment with no `github_app` section (the out-of-the-box,
    external-consumer state) -- or a caller string that is simply not in
    that list, or any push to a non-GitHub platform -- gets
    is_recognized_agent_caller() == False unconditionally, so this function
    falls through past tier 2/3 exactly as it did before this change, all
    the way to tier 4/5 with ZERO behavior change from lr-4e8a43's shipped
    shape. Only a deployment that has ALREADY told loadout who its agent
    callers are, pushing to GitHub specifically (exactly the deployments
    this bug was observed against), sees tier 2/3 activate at all. A
    deployment with no credential-provider identity integration (the common
    external case, and every deployment before this task) always has
    *provider_verified_app_slug*=None, so tier 2 never fires and tier 3
    behaves exactly as tier 2 did before this task.

    PROVIDER-VERIFIED TIER, NON-GOALS (lr-43c8d7): this tier does NOT widen
    is_recognized_agent_caller's own gate -- a caller absent from
    `github_app.callers`, or a push to Forgejo, never reaches tier 2
    regardless of what *provider_verified_app_slug* carries (the platform
    gate stays exactly where lr-f145d2 put it, see
    is_recognized_agent_caller's own docstring). This tier only changes
    WHICH SLUG resolve_agent_bot_identity uses once that gate has already
    passed -- it is a slug-SOURCE precedence change within an
    already-existing tier, not a new activation path. It also does NOT
    rescue a caller this function would otherwise raise
    AgentBotIdentityNotResolvableError for: *this function itself* still
    fails closed on that condition even when *provider_verified_app_slug*
    is None (unresolvable via config, provider not yet consulted) -- see
    `_run_create_pr`'s own call-site comment for WHY that ordering is
    preserved (a token mint is not spent ahead of a push that config alone
    already proves cannot proceed) and how the provider-verified override
    is actually applied there: as a SECOND call to this function, made
    AFTER the token has been minted, only when the FIRST call (made before
    minting, with *provider_verified_app_slug* omitted) already resolved
    via `"caller-derived"` -- i.e. this tier OVERRIDES an already-resolvable
    config-derived identity's slug source, it does not open a new path to
    resolvability a bare config lookup did not already have. A future task
    that wants the provider tier to also RESCUE an otherwise-unresolvable
    caller would need to change `_run_create_pr`'s ordering (mint before
    the fail-closed gate), which is a bigger behavior change than this task
    was scoped for and is named here as a deliberate non-goal, not an
    oversight.

    --bot-name/--bot-email STILL WIN when BOTH are explicitly supplied on
    this invocation's own argv -- an explicit per-call override is never
    silently replaced by a derived or deployment-wide default.

    Returns (name, email, source) where source is one of "cli",
    "provider-verified", "caller-derived", "config", or "none" (diagnostic
    label only, never part of the JSON success envelope).

    Raises:
        identity_config.InvalidBuilderIdentityConfigError: the
            builder_identity: section is present but malformed (tier 4,
            unchanged from lr-4e8a43) -- fails closed rather than silently
            falling back to no identity, since a malformed config the
            operator believes is active is exactly the false-assurance
            class that wiring closes.
        AgentBotIdentityNotResolvableError: *caller* is a recognized agent
            caller but neither tier 2 nor tier 3 could resolve an identity
            for it (see FAIL-CLOSED above).
    """
    if bot_name and bot_email:
        return bot_name, bot_email, "cli"

    if is_recognized_agent_caller(caller, platform, config_root=config_root):
        derived_name, derived_email = resolve_agent_bot_identity(
            caller, platform, config_root=config_root,
            provider_verified_app_slug=provider_verified_app_slug,
        )
        source = (
            "provider-verified"
            if provider_verified_app_slug and provider_verified_app_slug.strip()
            else "caller-derived"
        )
        return derived_name, derived_email, source

    config_name, config_email = load_builder_identity(config_root=config_root)
    if config_name and config_email:
        return config_name, config_email, "config"

    return bot_name, bot_email, "none"


def _perform_remote_readback(
    *,
    remote: str,
    branch: str,
    project_root: Path,
    expected_bot_email: str | None,
    token: str | None = None,
    temp_parent: str | None = None,
) -> dict:
    """Post-push authoritative remote state (lr-4e8a43): read the branch's
    HEAD back FROM THE REMOTE via `git ls-remote` (push.remote_readback,
    never a local `git rev-parse` re-read) and, when a bot identity was
    supplied for this push, verify the AUTHOR of the commit the remote now
    holds -- not merely that the ref advanced (task ADDITION 1).

    ADDITIVE-ONLY, NEVER A NEW HARD FAILURE (task scope: build the RETURN,
    not the ENFORCEMENT): a `git push` that already returned success has, by
    definition, landed on the remote -- a subsequent transient failure of
    THIS diagnostic re-read (e.g. a network blip in the seconds after a
    successful push) must never turn an already-successful push+PR-open into
    a hard failure. On any RemoteReadbackError this returns a degraded
    result (`remote_head_sha=None`) and prints a stderr warning naming the
    exact failure -- the caller still gets EXIT_OK, and the envelope
    honestly reports that the remote fact could not be confirmed rather than
    silently omitting the field or substituting a local value (which would
    reintroduce the exact defect this task exists to close).

    *token* is the minted push credential: the read runs through the same
    credentialed, hermetic envelope as the push, so it can see a remote the
    process's ambient identity cannot (without it, the read failed on exactly
    those remotes and a landed push looked unconfirmed).

    Returns a dict merged directly into the JSON success envelope:
      remote_head_sha: the SHA `git ls-remote` reported, or None on failure.
      remote_head_sha_source: "git_ls_remote" on success, None on failure --
        the provenance tag a downstream consumer keys validation off (see
        push.remote_readback module docstring).
      readback (lr-361de3): the SAME stable {verified, source, detail} shape
        every other remote-mutating verb's envelope now carries (see
        transport.readback_envelope) -- verified=True with
        source="git_ls_remote" on success; verified=False with
        source="read_unavailable" on an unconfirmed readback. Rendered
        ALONGSIDE the pre-existing remote_head_sha/remote_head_sha_source
        keys above (back-compat: an existing caller reading those two keys
        directly is unaffected) rather than replacing them -- this task's
        cross-verb stability requirement (ONE predicate a consumer can apply
        to every verb's envelope) is satisfied by the new `readback` key
        without breaking a caller who already reads the older, push-specific
        keys.
      authorship_checked / authorship_matches: present only when
        expected_bot_email was supplied AND the readback itself succeeded --
        a caller with no configured bot identity sees neither key rather
        than a misleading `false`.

    STILL ADDITIVE, NOT FAIL-CLOSED (explicit decision, lr-361de3): unlike
    the merge/close readbacks this task also adds (which DO fail the verb on
    an unconfirmed readback), this function's own failure mode is UNCHANGED
    from lr-4e8a43's original, already-adjudicated design -- a `git push`
    that already returned success has, by construction, landed; a subsequent
    read failure here is diagnostic, not evidence the push itself failed.
    Merge/close had NO readback at all before this task and are net-new
    fail-closed gates; push already had an intentionally additive readback
    this task is not asked to relitigate. See this task's PR body for the
    full rationale.
    """
    try:
        readback = read_remote_head(
            remote, branch, project_root, token=token, **temp_parent_kwargs(temp_parent)
        )
    except RemoteReadbackError as exc:
        print(
            f"push: WARNING -- post-push remote readback could not confirm "
            f"the pushed branch on the remote: {exc}. The push and PR-open "
            f"calls already succeeded; this is a diagnostic re-read only. "
            f"remote_head_sha is omitted (never substituted with a local "
            f"value) so a caller cannot mistake this for a confirmed remote "
            f"fact.",
            file=sys.stderr,
        )
        return {
            "remote_head_sha": None,
            "remote_head_sha_source": None,
            READBACK_ENVELOPE_KEY: Readback(
                verified=False,
                source=READBACK_SOURCE_READ_UNAVAILABLE,
                detail={"reason": str(exc)},
            ).to_dict(),
        }

    envelope = {
        "remote_head_sha": readback.remote_head_sha,
        "remote_head_sha_source": readback.source,
        READBACK_ENVELOPE_KEY: Readback(
            verified=True,
            source=READBACK_SOURCE_GIT_LS_REMOTE,
            detail={"remote_head_sha": readback.remote_head_sha},
        ).to_dict(),
    }

    if expected_bot_email:
        authorship = verify_remote_authorship(
            readback.remote_head_sha, expected_bot_email, project_root
        )
        envelope["authorship_checked"] = authorship.checked
        envelope["authorship_matches"] = authorship.matches
        if not authorship.matches:
            print(
                f"push: WARNING -- the commit the remote confirms at "
                f"{readback.remote_head_sha!r} is authored by "
                f"{authorship.actual_email!r}, not the expected bot identity "
                f"{authorship.expected_email!r}. ADDITIVE-ONLY: this push is "
                f"NOT failed over the mismatch (enforcement is a separate, "
                f"config-gated follow-up) -- reported in the envelope for "
                f"the caller to act on.",
                file=sys.stderr,
            )

    return envelope


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(
    argv: list[str] | None = None,
    *,
    token_provider: TokenProvider | None = None,
    opener=None,
    builder_identity_config_root: str | Path | None = None,
    identity_provider=None,
    host_config_root: str | Path | None = None,
) -> int:
    """CLI entrypoint. Returns the process exit code (does not call
    sys.exit itself so it stays testable).

    `builder_identity_config_root` (lr-4e8a43): a TEST-ONLY injection seam,
    mirroring `token_provider`/`opener` above -- overrides the user-level
    config root `push.identity_config.load_builder_identity` reads
    `builder_identity:` from (see `_resolve_effective_bot_identity`). A real
    CLI invocation never passes this; it exists so a test can point the
    lookup at an isolated `tmp_path` instead of the real machine's
    `~/.config/clagentic/loadout/config.yaml` -- there is no corresponding
    CLI flag, since the config ROOT itself is deployment-fixed, not a
    per-invocation choice (mirrors identity_config.load_builder_identity's
    own `config_root` parameter, which is documented there as
    primarily-for-tests too).

    `host_config_root` (lr-57573e): the SAME TEST-ONLY injection shape as
    `builder_identity_config_root` above, for push.host_guard's own
    config-ceiling tier (`push.host_guard.resolve_host_ceiling`) --
    overrides the user-level config root the `push_host_guard:` section is
    read from. A real CLI invocation never passes this; no corresponding
    CLI flag exists for the same reason `builder_identity_config_root` has
    none (the config root is deployment-fixed, not per-invocation).

    `identity_provider` (lr-c75c9a): a zero-arg callable returning a
    `transport.attestation.Identity` (defaults to
    `transport.attestation.resolve_bound_identity`, the caller-BOUND
    resolver -- see that function's own docstring for the discriminator and
    the `attestation.bound_identity` policy that decides whether an
    undiscriminated miss falls through to the built-in OS-user layer) --
    the injection point for the fail-closed --caller/attested-invoker
    binding (transport.caller_binding.bind_caller), mirroring the identical
    parameter transport.git_host_api.main already carries for the same
    purpose. Called on the omitted-caller path CONTINGENT on the effective
    `attestation.bound_identity` policy (lr-620837 fold-in #4): under
    `required`, `transport.caller_binding.resolve_for_binding` calls this
    resolver even on an omitted --caller, deriving the effective caller
    from the resolved identity's own subject, so a process with no
    attested identity at all can refuse here too; under `builtin-fallback`
    (the default), an omitted --caller never reaches this resolver at all
    and derives `DEFAULT_ROLE` directly -- see that function's own
    docstring for the full policy-gated rule.
    """
    # Started as the console script, this verb runs outside a role's shell sandbox:
    # restart it as isolated Python from a cleaned environment (isolate.py).
    reexec_isolated()
    if argv is None:
        argv = sys.argv[1:]

    if any(arg in ("--help", "-h") for arg in argv):
        _build_arg_parser().print_help()
        return EXIT_OK

    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE

    staged = _StagedBody()
    completed = False
    try:
        code = _run(
            args,
            token_provider=token_provider,
            opener=opener,
            builder_identity_config_root=builder_identity_config_root,
            identity_provider=identity_provider,
            host_config_root=host_config_root,
            staged=staged,
        )
        completed = True
        return code
    except PushVerbError as exc:
        print(f"push: {exc}", file=sys.stderr)
        if exc.envelope is not None:
            # lr-1fb18b: a caller that parses JSON output (mirroring the
            # success envelopes _run_create_pr/_run_update_pr already print
            # to stdout) gets the SAME structured evidence a human reading
            # stderr text gets -- printed to stderr, never stdout, so it
            # never collides with a caller that expects stdout to carry
            # JSON only on a successful push (see docs/push-failure-
            # reporting.md, which documents this envelope's fields).
            print(json.dumps(exc.envelope), file=sys.stderr)
        return exc.code
    except PushUsageError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except BodyEmptyError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_BODY_EMPTY
    except TitleInvalidError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_PR_TITLE_INVALID
    except ScratchLitterFoundError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_SCRATCH_LITTER_FOUND
    except StrayMergeCommitError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_STRAY_MERGE_COMMIT
    except TaskIdGuardViolation as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_TASK_ID_GUARD_VIOLATION
    except CallerBindingError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_CALLER_INVOKER_MISMATCH
    except InvalidPushHostConfigError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_HOST_CONFIG_INVALID
    except VerificationFailedError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_VERIFY_FAILED
    except DetachedVerifyPendingError as exc:
        print(f"push: {exc}", file=sys.stderr)
        print(json.dumps(exc.envelope()), file=sys.stderr)
        return EXIT_VERIFY_PENDING
    except DetachedVerifyRefusedError as exc:
        print(f"push: {exc}", file=sys.stderr)
        print(json.dumps(exc.envelope()), file=sys.stderr)
        return EXIT_VERIFY_FAILED
    except InvalidVerifyConfigError as exc:
        print(f"push: {exc}", file=sys.stderr)
        return EXIT_VERIFY_CONFIG_INVALID
    finally:
        # An unexpected error mid-push leaves a claim nobody will use.
        staged.discard_claim()
        # A pair still held here is on disk as staged. Say what is actually
        # true about it (or why it was spent), but only on a refusal -- never
        # on a successful --dry-run.
        note = None if completed else staged.refusal_note()
        if note is not None:
            print(note, file=sys.stderr)


def _run(
    args: argparse.Namespace,
    *,
    token_provider: TokenProvider | None,
    opener,
    builder_identity_config_root: str | Path | None = None,
    identity_provider=None,
    host_config_root: str | Path | None = None,
    staged: _StagedBody | None = None,
) -> int:
    if staged is None:
        staged = _StagedBody()

    # 1. Argument-shape validation, before any I/O.
    if args.body_env and args.body_stdin:
        raise PushUsageError(
            "--body-env and --body-stdin are mutually exclusive body "
            "sources -- supply exactly one."
        )

    has_body_input = args.body_env or args.body_stdin
    if args.update_pr:
        if args.pr_number is None:
            raise PushUsageError("--update-pr requires --pr <n>.")
        if args.title is None and not has_body_input:
            raise PushUsageError(
                "--update-pr requires at least one of --title, --body-env, "
                "or --body-stdin."
            )
        # Explicit body-mode requirement (lr-2500b7, operator directive):
        # a body supplied on --update-pr with NO stated mode is a usage
        # error -- there is no default, and none is inferred. Only the
        # caller knows whether this edit is a deliberate revision (replace)
        # or an addition (append); the tool guessing at that intent is the
        # exact defect class this closes (see this module's own
        # "BODY-MODE" section below for the full rationale).
        if has_body_input and not (args.replace_body or args.append_body):
            raise PushUsageError(
                "--update-pr with a body (--body-env/--body-stdin) requires "
                "exactly one of --replace-body or --append-body -- there is "
                "no default body mode. State whether this edit REPLACES the "
                "PR's existing body or APPENDS to it; guessing is refused."
            )
    # No --title is not rejected here: with no --title the verb is the fold
    # form, which needs the open-PR lookup (after the token mint, before any
    # ref moves) to know whether it is valid. See _run_create_pr.

    if bool(args.bot_name) != bool(args.bot_email):
        raise PushUsageError("--bot-name and --bot-email must be supplied together.")

    # 2. caller/project_root resolved BEFORE body reading: --body-env on the
    # create path binds to THIS process's own current branch
    # (push.git_coords.current_branch), which requires project_root to
    # compute -- so branch resolution must happen before the read, not after.
    #
    # --caller/attested-invoker fail-closed binding (lr-c75c9a, mirrors
    # transport.git_host_api's identical check; OMITTED-CALLER FIX,
    # lr-620837 fold-in #4 -- see caller_binding.resolve_for_binding's own
    # docstring, "OMITTED --caller/--role IS POLICY-GATED"): checked
    # BEFORE any I/O -- before project_root/branch resolution, before any
    # body read, before any token mint. Whether an omitted --caller
    # requires attestation is now the effective attestation.bound_identity
    # policy: under the default "builtin-fallback", an omitted --caller
    # derives DEFAULT_ROLE with no resolution attempted and no refusal
    # possible (this package's originally-released behavior); under
    # "required", an omitted --caller derives the resolved attested
    # identity's own subject, and a process with no attested identity at
    # all is refused here exactly like an explicit mismatched --caller
    # always was.
    resolve_identity_fn = identity_provider if identity_provider is not None else _resolve_identity
    seam_kwargs: dict[str, object] = {}
    # The configured mint command reads CLAGENTIC_IDENTITY_DIR from its own
    # environment, so the identity folded from --identity-dir must reach that
    # child; without --identity-dir it inherits the process env (None).
    token_child_env: dict[str, str] | None = None
    if args.identity_dir is not None:
        # Folded once, before any resolution or mint, and the folded mapping is
        # the one every identity read below sees: a conflict with the variable
        # refuses here, naming both sources.
        try:
            identity_env = dict(env_with_identity_dir(os.environ, args.identity_dir))
        except IdentityError as exc:
            _fail(f"attested-identity resolution FAILED -- {exc}", code=EXIT_CALLER_INVOKER_MISMATCH)
        token_child_env = identity_env
        if identity_provider is None:
            resolve_identity_fn = lambda: _resolve_identity(env=identity_env)  # noqa: E731
        seam_kwargs["seam_actor_fn"] = lambda: _configured_actor(env=identity_env)
    try:
        attested_identity = _resolve_for_binding(
            caller_explicit=args.caller is not None,
            caller=args.caller or DEFAULT_ROLE,
            resolve_identity_fn=resolve_identity_fn,
            **seam_kwargs,
        )
        temp_parent = staging_temp_parent(attested_identity)
    except AttestationError as exc:
        _fail(f"attested-identity resolution FAILED -- {exc}", code=EXIT_CALLER_INVOKER_MISMATCH)
    caller = args.caller if args.caller is not None else attested_identity.subject
    bind_caller(caller, caller_explicit=True, identity=attested_identity)
    # Under an assertion identity provider the staged body lives in the
    # verified delivery directory and only the staging actor may claim it;
    # otherwise both stay None and the existing TMPDIR path applies.
    stage_kwargs = staging_kwargs(attested_identity, actor_key="expect_actor")
    identity_fields = provider_fields(attested_identity)

    project_root = _resolve_repo_root(args.repo_path)

    # git's own failure on a config it cannot read does not say what to check.
    try:
        check_repo_local_config_hazards(project_root, temp_parent=temp_parent)
    except RepoLocalConfigHazardError as exc:
        _fail(str(exc), code=EXIT_HERMETICITY_FAILED)

    # 3. Body resolution + issue-link enforcement (create path, and update
    # when --body-env or --body-stdin was passed). --body-env (lr-e1e2fb, the
    # RECOMMENDED path -- no caller-supplied filesystem path anywhere) is
    # checked first so a caller supplying it never pays for a stdin read at
    # all. On the create path it binds to this verb's own resolved current
    # branch; on --update-pr it binds to --pr instead (an existing PR, the
    # same binding loadout-stage-body's own --target-pr mode uses).
    #
    # PROTECTED-BRANCH CHECK BEFORE CONSUMING (security re-audit nit,
    # follow-up): on the create path, --body-env READ-AND-CONSUMES the
    # staged body
    # (transport.body_env.read_caller_body_bytes) -- _run_create_pr's own
    # protected-branch refusal (detached HEAD resolves to the literal
    # "HEAD", which IS in git_coords.PROTECTED_BRANCHES) fires LATER than
    # this point, so without this check here a caller on a detached HEAD
    # would stage a body, have it consumed by this read, THEN hit the
    # protected-branch refusal deep in _run_create_pr with nothing left to
    # retry -- a re-stage-from-scratch tax for a failure this verb could
    # have caught before ever touching the staged body. Checked here,
    # BEFORE the read, using the SAME current_branch value _run_create_pr
    # itself resolves moments later (git_coords.current_branch is a cheap,
    # idempotent `git rev-parse --abbrev-ref HEAD` -- recomputing it is not
    # a second source of truth, just an earlier call to the same one).
    body: str | None = None
    if args.body_env:
        if args.update_pr:
            body = _read_body_env(
                staged=staged, caller=caller, target_pr=args.pr_number,
                stage_kwargs=stage_kwargs,
            )
        else:
            current_branch = git_coords.current_branch(project_root)
            if current_branch in git_coords.PROTECTED_BRANCHES:
                _fail(
                    f"refusing to push from detached HEAD or protected "
                    f"branch: {current_branch!r}. Nothing was consumed -- "
                    f"the staged --body-env content (if any) is untouched "
                    f"and does not need to be re-staged once you are on a "
                    f"real branch.",
                    code=EXIT_PUSH_FAILED,
                )
            body = _read_body_env(
                staged=staged, caller=caller, create_branch=current_branch,
                stage_kwargs=stage_kwargs,
            )
    elif args.body_stdin:
        body = _read_body_stdin()
    elif not args.update_pr and args.title is not None:
        raise BodyEmptyError(
            f"PR body is required to create a PR. Pass --body-env (stage "
            f"first via loadout-stage-body, RECOMMENDED) or --body-stdin "
            f"(JSON-wrapped). {_BODY_STDIN_STAGING_POINTER}"
        )

    if body is not None and args.task_id:
        body = normalize_task_trailer(body, args.task_id)

    allowed_namespaces = resolve_allowed_namespaces(
        frozenset(args.allowed_namespaces) if args.allowed_namespaces else None
    )

    # 4. Platform resolution -- MUST happen before host-config-ceiling
    # resolution below (lr-57573e fold-in #1, F3): the push_host_guard
    # allowlist only ever applies to a Forgejo-derived api_base (see
    # push.host_guard's own module docstring, api_base is "" on
    # --platform github and never legitimately matches a configured entry);
    # resolving/validating push_host_guard config unconditionally, before
    # args.platform is even known, made a malformed config value refuse a
    # GitHub push too, even though the guard is documented as never
    # applying there.
    raw_remote_url = git_coords.read_remote_url_best_effort(project_root)
    try:
        resolved_platform = resolve_platform(args.platform, raw_remote_url)
    except PlatformResolutionError:
        _fail(
            "cannot auto-detect platform: no --platform flag given and no "
            "git remote URL is available. Pass --platform explicitly.",
            code=EXIT_REMOTE_ERROR,
        )
    args.platform = resolved_platform

    if body is not None and args.issue_number is not None:
        repo_ref = _repo_ref_best_effort(args, raw_remote_url)
        body = normalize_closes_trailer(body, args.issue_number, repo_ref)
        try:
            enforce_issue_link(body, args.issue_number, repo_ref)
        except MissingIssueLinkError as exc:
            _fail(str(exc), code=EXIT_MISSING_ISSUE_LINK)

    for warning in repo_config_warnings(project_root):
        print(f"push: {warning}", file=sys.stderr)

    # HOST-CONFIG-CEILING (lr-57573e): resolved (and, on a malformed
    # push_host_guard.allowed_hosts config value, refused via
    # InvalidPushHostConfigError -> EXIT_HOST_CONFIG_INVALID) BEFORE any
    # credential is resolved or git operation attempted -- mirrors
    # transport.read_host_guard's own "fires before any credential" posture
    # for the sibling guard. ONLY resolved/validated on the Forgejo path
    # (lr-57573e fold-in #1, F3): a GitHub push never derives api_base from
    # the git remote at all (see push.host_guard's own module docstring),
    # so a malformed push_host_guard config must not affect it -- on
    # --platform github, allowed_hosts/host_config_is_set stay at their
    # permissive/unset defaults and _run_update_pr/_run_create_pr already
    # skip check_host_allowed unconditionally for GitHub regardless. ONE
    # config read (F2): resolve_host_ceiling returns both allowed_hosts and
    # host_config_is_set from a single load_configured_hosts call, rather
    # than resolve_allowed_hosts and push_host_config_is_set each
    # re-reading/re-parsing the same config key independently.
    allowed_hosts: frozenset[str] | None = None
    host_config_is_set = False
    if args.platform != PLATFORM_GITHUB:
        ceiling = resolve_host_ceiling(
            frozenset(args.allowed_hosts) if args.allowed_hosts else None,
            config_root=host_config_root,
        )
        allowed_hosts = ceiling.allowed_hosts
        host_config_is_set = ceiling.config_is_set

    if args.update_pr:
        return _run_update_pr(
            args, body=body, caller=caller, project_root=project_root,
            allowed_namespaces=allowed_namespaces, allowed_hosts=allowed_hosts,
            host_config_is_set=host_config_is_set, host_config_root=host_config_root,
            token_provider=token_provider, opener=opener,
            staged=staged, identity_fields=identity_fields,
            token_child_env=token_child_env,
        )

    return _run_create_pr(
        args, body=body, caller=caller, project_root=project_root,
        allowed_namespaces=allowed_namespaces, allowed_hosts=allowed_hosts,
        host_config_is_set=host_config_is_set, host_config_root=host_config_root,
        token_provider=token_provider, opener=opener,
        builder_identity_config_root=builder_identity_config_root,
        staged=staged, identity_fields=identity_fields, temp_parent=temp_parent,
        token_child_env=token_child_env,
    )


def _repo_ref_best_effort(args: argparse.Namespace, raw_remote_url: str | None) -> RepoRef | None:
    """The target repository as far as it can be told before it is resolved:
    an issue reference that names a repository is compared with it. None when
    it cannot be told; the step that resolves it reports why."""
    api_base = ""
    try:
        if args.platform != PLATFORM_GITHUB:
            api_base, owner, repo = git_coords.parse_forgejo_coords(raw_remote_url or "")
        if args.repo:
            owner, repo = git_coords.parse_owner_repo(args.repo)
        elif args.platform == PLATFORM_GITHUB:
            return None
    except RemoteResolutionError:
        return None
    return RepoRef.for_platform(args.platform, owner, repo, api_base)


def _read_pr_body(args, owner: str, repo: str, api_base: str, number: int, *, token: str, opener) -> str:
    if args.platform == PLATFORM_GITHUB:
        return github_backend.get_pr_body(owner, repo, number, token=token, opener=opener)
    return forgejo_get_pr_body(api_base, owner, repo, number, token=token, opener=opener)


def _write_pr_body(
    args, owner: str, repo: str, api_base: str, number: int, body: str, *, token: str, opener
) -> None:
    if args.platform == PLATFORM_GITHUB:
        github_backend.update_pr(owner, repo, number, token=token, body=body, opener=opener)
    else:
        forgejo_update_pr(api_base, owner, repo, number, token=token, body=body, opener=opener)


def _require_git_host(api_base: str, config_root: str | Path | None) -> None:
    """Refuse before any mint unless *api_base* is the configured git host."""
    try:
        require_configured_git_host(api_base, config_root=config_root)
    except DestinationRefusedError as exc:
        _fail(str(exc), code=EXIT_HOST_DENIED)


def _resolve_owner_repo_for_update(args: argparse.Namespace, project_root: Path) -> tuple[str, str, str]:
    """Returns (owner, repo, api_base) — api_base is "" on the GitHub path
    (github_backend hardcodes its own public API base)."""
    if args.platform == PLATFORM_GITHUB:
        if not args.repo:
            raise RemoteResolutionError(
                "--repo is required for --platform github (e.g. --repo "
                "some-owner/some-repo); GitHub coordinate derivation from "
                "git remote is not supported."
            )
        owner, repo = git_coords.parse_owner_repo(args.repo)
        return owner, repo, ""

    if args.repo:
        owner, repo = git_coords.parse_owner_repo(args.repo)
        remote_name = git_coords.tracking_remote(git_coords.current_branch(project_root), project_root)
        raw_url = git_coords.remote_url(remote_name, project_root)
        api_base, _o, _r = git_coords.parse_forgejo_coords(raw_url)
    else:
        remote_name = git_coords.tracking_remote(git_coords.current_branch(project_root), project_root)
        raw_url = git_coords.remote_url(remote_name, project_root)
        api_base, owner, repo = git_coords.parse_forgejo_coords(raw_url)
    return owner, repo, api_base


#: Separator joined between the PR's existing body and newly-appended
#: content on --append-body (lr-2500b7). A blank line, matching ordinary
#: markdown paragraph separation -- neither string is re-wrapped or
#: otherwise transformed, so this is the only formatting choice made here.
_APPEND_BODY_SEPARATOR = "\n\n"


def _commits_ahead_of_upstream(project_root: Path) -> tuple[str, int] | None:
    """Return (upstream ref, number of local commits not on it), or None when
    that cannot be determined (no upstream configured, git failure)."""
    import subprocess

    upstream = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        cwd=str(project_root), capture_output=True, text=True,
    )
    if upstream.returncode != 0 or not upstream.stdout.strip():
        return None
    counts = subprocess.run(
        ["git", "rev-list", "--left-right", "--count", "@{u}...HEAD"],
        cwd=str(project_root), capture_output=True, text=True,
    )
    if counts.returncode != 0:
        return None
    parts = counts.stdout.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return None
    return upstream.stdout.strip(), int(parts[1])


def _warn_if_ahead_of_remote_tracking(project_root: Path) -> None:
    """Warn on stderr when the current local branch is AHEAD of its own
    remote-tracking ref (lr-2500b7): the exact situation the originating
    incident was misdiagnosed as -- a caller ran --update-pr (a metadata-
    only verb that never pushes) while local commits sat unpushed, and
    reasonably assumed the metadata call meant those commits had landed too.

    Best-effort only: never raises, never affects the exit code. `git
    rev-list --left-right --count <upstream>...HEAD` failing (e.g. no
    upstream configured) is silently skipped -- this is a diagnostic nicety
    for the common case, not a new precondition on every --update-pr call.
    """
    state = _commits_ahead_of_upstream(project_root)
    if state is None:
        return
    upstream_ref, ahead = state
    if ahead > 0:
        print(
            f"push: WARNING -- the local branch is {ahead} commit(s) ahead of "
            f"its remote-tracking ref {upstream_ref!r}. --update-pr "
            f"NEVER pushes (metadata-only: title/body PATCH) -- those local "
            f"commits are NOT on the remote after this call. Use the create "
            f"path (push without --update-pr) to push them.",
            file=sys.stderr,
        )


def _checkout_is_pr_head(
    args: argparse.Namespace,
    owner: str,
    repo: str,
    api_base: str,
    project_root: Path,
    *,
    token: str,
    opener,
) -> bool:
    """True only when the checkout's HEAD equals the PR's live head SHA read
    from the host. Anything else (different commit, unreadable either side)
    returns False after one stderr line saying verification was skipped."""
    local_sha = _checkout_head_sha(project_root)
    pr_sha = ""
    pr_read_error = ""
    try:
        if args.platform == PLATFORM_GITHUB:
            pr_sha = github_backend.get_pr_head_sha(
                owner, repo, args.pr_number, token=token, opener=opener
            )
        else:
            pr_sha = forgejo_get_pr_head_sha(
                api_base, owner, repo, args.pr_number, token=token, opener=opener
            )
    except PrOpenError as exc:
        pr_read_error = f" ({exc})"
    if local_sha and _FULL_SHA_RE.match(pr_sha) and local_sha == pr_sha:
        return True
    print(
        f"push: push.verify checks SKIPPED -- the checkout is not the PR head "
        f"(checkout HEAD {local_sha or 'unreadable'}, PR head "
        f"{pr_sha or 'unreadable'}){pr_read_error}; verification would not "
        f"describe the PR.",
        file=sys.stderr,
    )
    return False


def _run_update_pr(
    args: argparse.Namespace,
    *,
    body: str | None,
    caller: str,
    project_root: Path,
    allowed_namespaces: frozenset[str],
    allowed_hosts: frozenset[str] | None,
    host_config_is_set: bool,
    host_config_root: str | Path | None = None,
    token_provider: TokenProvider | None,
    opener,
    staged: _StagedBody,
    identity_fields: dict | None = None,
    token_child_env: dict[str, str] | None = None,
) -> int:
    try:
        owner, repo, api_base = _resolve_owner_repo_for_update(args, project_root)
    except RemoteResolutionError as exc:
        _fail(str(exc), code=EXIT_REMOTE_ERROR)

    try:
        check_namespace_allowed(owner, repo, allowed_namespaces=allowed_namespaces)
    except NamespaceDeniedError as exc:
        _fail(str(exc), code=EXIT_NAMESPACE_DENIED)

    # Host anchoring (lr-0e39f9; config-ceiling + mode-aware message
    # lr-57573e): api_base is "" on the GitHub path (github_backend
    # hardcodes its own public API base, see
    # _resolve_owner_repo_for_update's own docstring) -- an empty string
    # never legitimately matches a configured allowed-host entry, so this
    # check is skipped unconditionally for GitHub rather than requiring
    # every deployment's allowlist to also carry an empty-string entry.
    if args.platform != PLATFORM_GITHUB:
        try:
            check_host_allowed(
                api_base, allowed_hosts=allowed_hosts, config_is_set=host_config_is_set
            )
        except HostDeniedError as exc:
            _fail(str(exc), code=EXIT_HOST_DENIED)
        _require_git_host(api_base, host_config_root)

    _check_title_gate(args, owner, repo, project_root=project_root)

    # Token resolution is lazy: it is needed to read the PR's live head before
    # a verification run, and again for the body append / PATCH below, but a
    # call that never verifies still mints nothing earlier than it used to.
    token_cache: list[str] = []

    def _token() -> str:
        if not token_cache:
            print(f"push: resolving token for caller={caller!r} (PR update)", file=sys.stderr)
            active_provider = (
                token_provider
                if token_provider is not None
                else resolve_platform_provider(args.platform, child_env=token_child_env)
            )
            try:
                token_cache.append(
                    _resolve_token_result(caller, active_provider, repo=f"{owner}/{repo}").token
                )
            except CredentialProviderError as exc:
                _fail(f"token resolution FAILED -- {exc}", code=EXIT_TOKEN_FETCH_FAILED)
        return token_cache[0]

    # Verification runs whenever the update could be carrying new work (a
    # body is being written, or the checkout holds commits, or an unknown
    # state, beyond its upstream) AND the checkout is provably the PR's
    # current head. This path never pushes, so a checkout on any other commit
    # would verify code the PR does not contain and stamp the PR as tested;
    # an unreadable PR head is treated the same way (never verify an
    # unconfirmed SHA). With no body supplied the record is still written:
    # the section becomes the body and is APPENDED to the PR's existing one
    # (never replacing it), whatever body-mode flag was given.
    ahead_state = _commits_ahead_of_upstream(project_root)
    has_new_commits = ahead_state is None or ahead_state[1] > 0
    force_append = False
    verification = VERIFICATION_NONE
    verification_sha: str | None = None
    verification_record_ids: list[str] = []
    reused_records: list[VerdictRecord] = []
    if body is not None or has_new_commits:
        body_supplied = body is not None
        run_checks = True
        if not args.skip_verify and load_verify_entries(project_root):
            run_checks = _checkout_is_pr_head(
                args, owner, repo, api_base, project_root, token=_token(), opener=opener
            )
            if not run_checks:
                verification = VERIFICATION_SKIPPED_NOT_PR_HEAD
            else:
                # The checkout is the PR head commit, but uncommitted edits
                # would still make the run describe code the PR lacks.
                dirty_tree = _dirty_tree(project_root)
                if dirty_tree is None or dirty_tree.count > 0:
                    run_checks = False
                    verification = VERIFICATION_SKIPPED_DIRTY_TREE
                    print(_dirty_skip_message(dirty_tree), file=sys.stderr)
        if run_checks:
            verify_results: list[VerifyResult] = []
            verify_profile_items: list[CompletenessItem] = []
            tested_head = _checkout_head_sha(project_root)
            # Reuse needs the checkout proven to be the PR head with a clean
            # tree (the gate above) and no commit past the upstream, so the
            # head it names is exactly what an earlier run measured.
            reuse = (
                _ReuseRequest(tested_head, owner, repo)
                if tested_head and not has_new_commits else None
            )
            try:
                body, verification, verification_sha = _run_verification_outcome(
                    project_root, body=body, skip=args.skip_verify,
                    tested_sha=tested_head, results_out=verify_results,
                    profile_items_out=verify_profile_items,
                    base_refs=_report_base_refs(
                        _report_base_remote(args, api_base, owner, repo, project_root),
                        args.base,
                    ),
                    reuse=reuse, reused_out=reused_records,
                    repo=f"{owner}/{repo}", head_sha=tested_head,
                )
            except VerificationFailedError:
                # The checkout is the PR head, so a failing run is a measurement
                # of that head too: record it before the refusal.
                if tested_head:
                    _emit_verify_records(
                        verify_results, head_sha=tested_head, project_root=project_root,
                        owner=owner, repo=repo, profile_items=verify_profile_items,
                    )
                raise
            if tested_head and verification == VERIFICATION_RAN:
                verification_record_ids = _emit_verify_records(
                    verify_results, head_sha=tested_head, project_root=project_root,
                    owner=owner, repo=repo, profile_items=verify_profile_items,
                )
            force_append = body is not None and not body_supplied
    elif load_verify_entries(project_root):
        verification = VERIFICATION_SKIPPED_NO_NEW_COMMITS
        print(
            "push: push.verify checks SKIPPED -- metadata-only update with no "
            "commits ahead of the upstream",
            file=sys.stderr,
        )

    token = _token()

    # Append mode (lr-2500b7): GET the CURRENT body immediately before the
    # update PATCH, then concatenate -- update_pr()'s own PATCH contract on
    # both backends stays a single unambiguous whole-field replace; append
    # is composed here, at the call site, not as a mode flag threaded into
    # either backend's update_pr().
    effective_body = body
    if body is not None and (args.append_body or force_append):
        try:
            if args.platform == PLATFORM_GITHUB:
                current_body = github_backend.get_pr_body(owner, repo, args.pr_number, token=token, opener=opener)
            else:
                current_body = forgejo_get_pr_body(api_base, owner, repo, args.pr_number, token=token, opener=opener)
        except PrOpenError as exc:
            _fail(str(exc), code=EXIT_PR_FAILED)
        effective_body = append_to_existing(
            current_body, body, separator=_APPEND_BODY_SEPARATOR
        )

    issue_step = IssueLinkStep(
        issue_number=args.issue_number, issue_task=args.issue_task, task_id=args.task_id,
        repo=RepoRef.for_platform(args.platform, owner, repo, api_base), token=token,
    )
    if effective_body is not None:
        effective_body = issue_step.linked(effective_body)
    elif issue_step.enabled:
        current_body = issue_step.read(
            lambda: _read_pr_body(
                args, owner, repo, api_base, args.pr_number, token=token, opener=opener
            )
        )
        if current_body is not None:
            linked_body = issue_step.linked(current_body)
            if linked_body != current_body:
                effective_body = linked_body

    # Every read and refusal is behind us: the PATCH is the first remote
    # write, so the staged pair is spent here and on every path after.
    staged.consume()
    try:
        if args.platform == PLATFORM_GITHUB:
            github_backend.update_pr(owner, repo, args.pr_number, token=token, title=args.title, body=effective_body, opener=opener)
            pr_url = f"https://github.com/{owner}/{repo}/pull/{args.pr_number}"
        else:
            forgejo_update_pr(api_base, owner, repo, args.pr_number, token=token, title=args.title, body=effective_body, opener=opener)
            pr_url = f"{api_base}/{owner}/{repo}/pulls/{args.pr_number}"
    except PrOpenError as exc:
        _fail(str(exc), code=EXIT_PR_FAILED)

    # NO head_sha ON THIS PATH (lr-2500b7, defect 1): --update-pr never
    # pushes (see this module's own docstring, "PR open, and the
    # update-existing-PR path") -- a LOCAL `git rev-parse HEAD` value
    # reported here, formatted identically to the create path's genuinely-
    # pushed remote fact, is exactly the defect a caller reasonably reads as
    # "this SHA is on the remote" when it never went anywhere. Rather than
    # perform a remote readback of a value this verb did not itself produce
    # (misleading in the OTHER direction -- implying this call caused that
    # remote state), this path reports NO sha field at all and an explicit
    # `pushed: false` marker, plus a best-effort stderr warning when the
    # local branch is ahead of its tracking ref (the exact scenario the
    # originating incident was misdiagnosed as).
    _warn_if_ahead_of_remote_tracking(project_root)

    print(f"push: PR #{args.pr_number} updated: {pr_url}")
    result = {
        "pr_number": args.pr_number, "pr_url": pr_url, "owner": owner, "repo": repo,
        "pushed": False, "verification": verification,
    }
    if verification_sha:
        result["verification_sha"] = verification_sha
    if verification_record_ids:
        result["verdict_records"] = verification_record_ids
    if reused_records:
        result["reused_records"] = [record.id for record in reused_records]
    issue_step.report(result)
    result.update(identity_fields or {})
    print(json.dumps(result))
    return EXIT_OK


def _pr_url(args: argparse.Namespace, owner: str, repo: str, api_base: str, number: int) -> str:
    if args.platform == PLATFORM_GITHUB:
        return f"https://github.com/{owner}/{repo}/pull/{number}"
    return f"{api_base}/{owner}/{repo}/pulls/{number}"


def _open_pr_numbers(
    args: argparse.Namespace,
    owner: str,
    repo: str,
    api_base: str,
    branch: str,
    *,
    token: str,
    opener,
) -> list[int]:
    """Read-only lookup of the open PRs from *branch* to --base. Raises
    PrOpenError when the platform cannot answer."""
    if args.platform == PLATFORM_GITHUB:
        return github_backend.find_open_prs(
            owner, repo, token=token, head=branch, base=args.base, opener=opener
        )
    return forgejo_find_open_prs(
        api_base, owner, repo, token=token, head=branch, base=args.base, opener=opener
    )


def _fold_target_or_usage_error(
    args: argparse.Namespace,
    owner: str,
    repo: str,
    api_base: str,
    branch: str,
    *,
    token: str,
    opener,
) -> int:
    """Fold form (no --title): the number of the one open PR this branch
    already has to --base. Anything else is a usage error raised before any
    ref moves, naming both forms."""
    forms = (
        "Pass --title (with a body) to create a PR, or run from a branch that "
        "already has an open PR to --base to push to it (the fold form: no "
        "--title)."
    )
    try:
        numbers = _open_pr_numbers(
            args, owner, repo, api_base, branch, token=token, opener=opener
        )
    except PrOpenError as exc:
        raise PushUsageError(
            f"no --title was given, and the open-PR lookup for branch "
            f"{branch!r} -> {args.base!r} failed ({exc}), so the fold form "
            f"cannot be confirmed. Nothing was pushed. {forms}"
        ) from exc
    if len(numbers) != 1:
        found = "no open PR" if not numbers else f"{len(numbers)} open PRs"
        raise PushUsageError(
            f"no --title was given, and branch {branch!r} has {found} to "
            f"{args.base!r} to fold into. Nothing was pushed. {forms}"
        )
    return numbers[0]


def _run_create_pr(
    args: argparse.Namespace,
    *,
    body: str | None,
    caller: str,
    project_root: Path,
    allowed_namespaces: frozenset[str],
    allowed_hosts: frozenset[str] | None,
    host_config_is_set: bool,
    host_config_root: str | Path | None = None,
    token_provider: TokenProvider | None,
    opener,
    builder_identity_config_root: str | Path | None = None,
    staged: _StagedBody,
    identity_fields: dict | None = None,
    temp_parent: str | None = None,
    token_child_env: dict[str, str] | None = None,
) -> int:
    branch = git_coords.current_branch(project_root)
    if branch in git_coords.PROTECTED_BRANCHES:
        _fail(f"refusing to push from detached HEAD or protected branch: {branch!r}", code=EXIT_PUSH_FAILED)

    _run_contention_check(
        project_root, override=args.override_contention_check,
        branch=branch,
    )

    if args.platform == PLATFORM_GITHUB and not args.repo:
        _fail(
            "--repo is required for --platform github (e.g. --repo "
            "some-owner/some-repo); GitHub coordinate derivation from "
            "git remote is not supported.",
            code=EXIT_REMOTE_ERROR,
        )
    # A URL-valued tracking remote cannot satisfy `git remote get-url`; the
    # resolution error carries a category-only message (never the remote value),
    # so it is reported the way the update path reports it, not as a traceback.
    try:
        if args.platform == PLATFORM_GITHUB:
            owner, repo = git_coords.parse_owner_repo(args.repo)
            api_base = ""
            remote_name = git_coords.tracking_remote(branch, project_root)
        else:
            if args.repo:
                owner, repo = git_coords.parse_owner_repo(args.repo)
                remote_name = git_coords.tracking_remote(branch, project_root)
                raw_url = git_coords.remote_url(remote_name, project_root)
                api_base, _o, _r = git_coords.parse_forgejo_coords(raw_url)
            else:
                remote_name = git_coords.tracking_remote(branch, project_root)
                raw_url = git_coords.remote_url(remote_name, project_root)
                api_base, owner, repo = git_coords.parse_forgejo_coords(raw_url)
    except RemoteResolutionError as exc:
        _fail(str(exc), code=EXIT_REMOTE_ERROR)

    try:
        check_namespace_allowed(owner, repo, allowed_namespaces=allowed_namespaces)
    except NamespaceDeniedError as exc:
        _fail(str(exc), code=EXIT_NAMESPACE_DENIED)

    # Host anchoring (lr-0e39f9; config-ceiling + mode-aware message
    # lr-57573e): api_base is "" on the GitHub path (a fixed literal set two
    # branches above, never derived from the git remote) -- skipped
    # unconditionally for GitHub, mirroring _run_update_pr's own identical
    # guard (see that function's own comment for the full rationale).
    if args.platform != PLATFORM_GITHUB:
        try:
            check_host_allowed(
                api_base, allowed_hosts=allowed_hosts, config_is_set=host_config_is_set
            )
        except HostDeniedError as exc:
            _fail(str(exc), code=EXIT_HOST_DENIED)
        # Covers the API calls and, through the anchor below, the git transport:
        # both present the token to this host.
        _require_git_host(api_base, host_config_root)

    # Token destination anchoring: the minted token is presented to whatever the
    # push (and the pre-reauthor fetch and readback) reaches, so the tracking
    # remote must be a configured remote whose push destinations are the
    # platform host or cannot reach a peer, for both its push and its fetch
    # urls. Runs before the mint.
    anchor_url = f"https://{DEFAULT_GITHUB_HOSTNAME}" if args.platform == PLATFORM_GITHUB else api_base
    try:
        check_push_destination(
            remote_name, anchor_url=anchor_url, git_cwd=project_root,
            **temp_parent_kwargs(temp_parent),
        )
    except DestinationDeniedError as exc:
        _fail(str(exc), code=EXIT_REMOTE_ERROR)

    _check_title_gate(args, owner, repo, project_root=project_root)

    # Builder-identity resolution happens BEFORE token resolution -- UNCHANGED
    # ordering from lr-4e8a43 (cheap, purely local YAML validation +
    # caller-derivation, no credential mint or network call yet): a
    # malformed builder_identity: config, or a recognized agent caller with
    # NO resolvable config-tier slug, must fail loud before this invocation
    # spends a token mint on a push it is about to refuse anyway. This
    # pass resolves with provider_verified_app_slug=None (the provider has
    # not been consulted yet) -- see below for how a provider's verified
    # slug is folded in AFTER minting, as an OVERRIDE on an already-resolved
    # identity, never as a way to rescue a failure this pass raises.
    try:
        effective_bot_name, effective_bot_email, identity_source = _resolve_effective_bot_identity(
            args.bot_name, args.bot_email,
            caller=caller, platform=args.platform,
            config_root=builder_identity_config_root,
        )
    except InvalidBuilderIdentityConfigError as exc:
        _fail(
            f"deployment builder_identity config is present but invalid -- {exc} "
            f"Refusing to fall back to no bot identity silently: a malformed "
            f"config an operator believes is active must fail loud, not "
            f"produce false assurance.",
            code=EXIT_AUTHOR_MISMATCH,
        )
    except AgentBotIdentityNotResolvableError as exc:
        _fail(
            f"caller {caller!r} is a recognized agent caller but its bot "
            f"commit identity could not be derived -- {exc} Refusing to "
            f"fall back to ambient git config for a recognized agent caller "
            f"-- a mis-attributed commit is unrecoverable once merged.",
            code=EXIT_AUTHOR_MISMATCH,
        )

    print(f"push: resolving token for caller={caller!r}", file=sys.stderr)
    active_provider = (
        token_provider
        if token_provider is not None
        else resolve_platform_provider(args.platform, child_env=token_child_env)
    )
    try:
        resolved = _resolve_token_result(caller, active_provider, repo=f"{owner}/{repo}")
    except CredentialProviderError as exc:
        _fail(f"token resolution FAILED -- {exc}", code=EXIT_TOKEN_FETCH_FAILED)
    token = resolved.token

    # Fold form (no --title): confirm the branch already has an open PR now,
    # after the mint and before re-authoring or any push moves a ref.
    fold_pr_number: int | None = None
    if args.title is None:
        fold_pr_number = _fold_target_or_usage_error(
            args, owner, repo, api_base, branch, token=token, opener=opener,
        )

    # Provider-verified OVERRIDE (lr-43c8d7), applied AFTER the identity gate
    # above already succeeded: when the resolved provider supplied a
    # verified app_slug for this mint AND the identity that gate resolved
    # was itself "caller-derived" (i.e. it came from
    # github_app.slugs.<caller> config, the tier this override sits above --
    # see _resolve_effective_bot_identity's own docstring), re-derive the
    # SAME (name, email) shape using the provider's slug instead of the
    # config one. This can only ever RUN when tier 2/3's gate already
    # accepted the caller as resolvable -- it never rescues a
    # AgentBotIdentityNotResolvableError the gate above already raised (that
    # ordering constraint -- resolving identity before spending a token
    # mint -- is preserved exactly as lr-4e8a43 established it; see this
    # task's own PR body for the trade-off this decision makes explicit).
    # --bot-name/--bot-email (identity_source == "cli") and
    # builder_identity: config (identity_source == "config") are NEVER
    # touched by this override -- both already won at a higher or
    # independent precedence tier.
    if identity_source == "caller-derived" and resolved.app_slug and resolved.app_slug.strip():
        effective_bot_name, effective_bot_email = resolve_agent_bot_identity(
            caller, args.platform, config_root=builder_identity_config_root,
            provider_verified_app_slug=resolved.app_slug,
        )
        identity_source = "provider-verified"

    if identity_source == "provider-verified":
        print(
            f"push: derived bot commit identity from caller={caller!r} via "
            f"the credential provider's VERIFIED app_slug "
            f"(name={effective_bot_name!r}) -- this took precedence over "
            f"github_app.slugs config, --bot-name/--bot-email, and "
            f"builder_identity: config.",
            file=sys.stderr,
        )
    elif identity_source == "caller-derived":
        print(
            f"push: derived bot commit identity from caller={caller!r} via "
            f"this deployment's github_app.slugs mapping "
            f"(name={effective_bot_name!r}) -- --bot-name/--bot-email and "
            f"builder_identity: config were not consulted.",
            file=sys.stderr,
        )
    elif identity_source == "config":
        print(
            f"push: using deployment builder_identity from config "
            f"(name={effective_bot_name!r}) -- --bot-name/--bot-email were "
            f"not supplied on this invocation.",
            file=sys.stderr,
        )

    # DIRTY-WORK-TREE PRE-FLIGHT (lr-4cd7ac, diagnosis lr-60781e; rationale
    # updated lr-ac7bb0): runs ONLY when a bot identity was actually
    # resolved -- with no bot identity, pin_commits_to_bot_identity below
    # either no-ops (returns False) or fails closed on missing identity,
    # and never reaches re-authoring at all, so there is nothing for this
    # check to guard. Fires BEFORE the re-authoring attempt so a caller
    # sees the dirty-tree cause distinctly from AuthorMismatchError's
    # mis-attribution framing, which does not apply to a precondition
    # failure that never even starts rewriting history.
    if effective_bot_name and effective_bot_email:
        try:
            identity.check_clean_work_tree(project_root)
        except DirtyWorkTreeError as exc:
            _fail(str(exc), code=EXIT_DIRTY_WORK_TREE)

    # Refresh the pushed branch's remote-tracking ref first, so re-authoring
    # excludes every commit already on the remote and the push stays a
    # fast-forward. Same credentialed envelope as the push. A failed fetch (or
    # a branch the remote does not have yet) only warns: a stale ref can at
    # worst yield a non-fast-forward, which git rejects -- it never forces.
    remote_branch_ref: str | None = None
    if effective_bot_name and effective_bot_email:
        try:
            git_fetch_with_token(
                remote_name, branch, token, project_root, **temp_parent_kwargs(temp_parent)
            )
        except GitFetchError as exc:
            print(
                f"push: WARNING -- could not refresh the remote copy of {branch!r} "
                f"before re-authoring ({exc}); the branch may not exist on the "
                f"remote yet, or the ref may be stale.",
                file=sys.stderr,
            )
        except (GitVersionTooOldError, RepoLocalConfigHazardError) as exc:
            _fail(str(exc), code=EXIT_HERMETICITY_FAILED)
        remote_branch_ref = identity.remote_tracking_ref(remote_name, branch)

    try:
        history_rewritten = identity.pin_commits_to_bot_identity(
            effective_bot_name, effective_bot_email, args.base, project_root,
            fail_closed_on_missing=args.require_bot_identity,
            remote_branch_ref=remote_branch_ref,
        )
    except AuthorMismatchError as exc:
        _fail(str(exc), code=EXIT_AUTHOR_MISMATCH)

    _run_cleanliness_check(project_root, strict=args.strict_cleanliness)

    # The guard fetches share the push's credentialed hermetic primitive and the
    # minted token: the destination was anchored above, so the token goes only
    # to the platform host, and a private repo is still checked. A hermeticity
    # refusal is fail-closed, the same as at the pre-reauthor fetch and the push.
    try:
        _run_branch_commit_check(
            project_root,
            base_branch=args.base,
            remote=remote_name,
            merge_method=args.merge_method,
            skip=args.skip_branch_commit_check,
            token=token,
            temp_parent=temp_parent,
        )

        _run_task_id_guard_commit_check(
            project_root, base_branch=args.base, remote=remote_name, token=token,
            temp_parent=temp_parent,
        )
    except (GitVersionTooOldError, RepoLocalConfigHazardError) as exc:
        _fail(str(exc), code=EXIT_HERMETICITY_FAILED)

    # Repo-declared verification, at the head that is about to be pushed
    # (bot-identity re-authoring above has already settled it), before any
    # ref moves or PR exists. A dry run pushes nothing and opens no PR, so it
    # does not spend a verification run.
    verify_results: list[VerifyResult] = []
    verify_profile_items: list[CompletenessItem] = []
    verified_head: str | None = None
    reused_records: list[VerdictRecord] = []
    if not args.dry_run:
        verified_head = _checkout_head_sha(project_root)
        body, _outcome, _tested_sha = _run_verification_outcome(
            project_root, body=body, skip=args.skip_verify, results_out=verify_results,
            profile_items_out=verify_profile_items,
            base_refs=_report_base_refs(
                _report_base_remote(args, api_base, owner, repo, project_root),
                args.base,
            ),
            reuse=_create_path_reuse_request(
                args, owner, repo, verified_head, remote_name, branch, project_root,
                token=token, temp_parent=temp_parent,
            ),
            reused_out=reused_records,
            repo=f"{owner}/{repo}", head_sha=verified_head,
        )

    # The push never forces (no --force, no --force-with-lease): a branch that
    # is not a fast-forward of the remote's copy is rejected by git and
    # reported with the superseding-branch remedy. State that on every push so
    # a caller never has to infer it.
    print(
        f"push: does not force (plain push; history rewritten={history_rewritten}) -- "
        f"a non-fast-forward is rejected by git, never overwritten",
        file=sys.stderr,
    )

    other_platform_label = PLATFORM_FORGEJO if args.platform == PLATFORM_GITHUB else PLATFORM_GITHUB
    # The push is the first remote write: spend the staged pair here and on
    # every path after. A dry run writes nothing, so it keeps the pair.
    # The pair is claimed here but only deleted once a ref may have moved:
    # a failure before git reached the remote returns it to its slot.
    if not args.dry_run:
        staged.claim()
    try:
        git_push_with_token(
            remote_name, branch, token, project_root,
            platform=args.platform,
            other_platform_label=other_platform_label,
            dry_run=args.dry_run,
            verbose=args.verbose,
            **temp_parent_kwargs(temp_parent),
        )
    except (GitVersionTooOldError, RepoLocalConfigHazardError) as exc:
        staged.restore()
        _fail(str(exc), code=EXIT_HERMETICITY_FAILED)
    except GitPushError as exc:
        if exc.reached_transport:
            staged.consume(
                "the push reached the remote transport, so a ref may have moved; "
                "re-stage via loadout-stage-body before retrying"
            )
        else:
            staged.restore()
        # lr-1fb18b: the human-readable str(exc) already folds the hook's
        # own message text into the printed line (see push.git_push's
        # message-building, which this exception's __str__ derives from
        # verbatim) -- but a caller that reads the structured JSON envelope
        # instead of scraping stderr text previously got NOTHING on a push
        # failure (only the two success paths ever emitted JSON). Every
        # field here is already redacted -- GitPushError.__init__ redacts
        # message/raw_stderr/reject_reason/remote_lines/local_hook_lines
        # structurally at construction (see push.errors.GitPushError) --
        # so this envelope carries no unredacted text a plain-text stderr
        # reader wasn't already going to see.
        # The lines are the same remote-location-masked copies the message
        # shows (masked once in push.git_push); the counts stay for callers
        # that already read them.
        envelope = {
            "sub_cause": exc.sub_cause,
            "exit_code": exc.exit_code,
            "reached_transport": exc.reached_transport,
            "reject_reason": exc.reject_reason,
            "remote_line_count": len(exc.remote_lines),
            "local_hook_line_count": len(exc.local_hook_lines),
            "remote_lines": list(exc.remote_lines),
            "local_hook_lines": list(exc.local_hook_lines),
        }
        _fail(str(exc), code=EXIT_PUSH_FAILED, envelope=envelope)

    # The push went through: from here a PR call may run, so the pair is spent.
    staged.discard_claim()

    if args.dry_run:
        # --DRY-RUN STOPS HERE (lr-68039e): nothing was pushed to the
        # remote (git_push_with_token already printed the full transcript
        # to stderr) -- a PR create/update call and the post-push remote
        # readback below both assume a real push landed, which this
        # invocation deliberately did not perform. EXIT_OK: a dry-run that
        # completed its git-push --dry-run attempt (whether or not the
        # attempt itself would have succeeded -- a non-zero dry-run exit
        # already raised GitPushError above and exited EXIT_PUSH_FAILED)
        # is a successful DIAGNOSTIC run.
        print(
            f"push: --dry-run complete for {owner}/{repo}#{branch} -- no ref "
            f"was updated on the remote; see the transcript above.",
            file=sys.stderr,
        )
        return EXIT_OK

    # Post-push authoritative remote readback (lr-4e8a43) -- performed BEFORE
    # the PR-open call so its result is available to enrich a PR-open
    # failure message too (see the KNOWN TRAP handling below: a redundant
    # PR-create 409 after a successful push is exactly the case where a
    # caller most needs to know the push landed).
    remote_readback_envelope = _perform_remote_readback(
        remote=remote_name, branch=branch, project_root=project_root,
        expected_bot_email=effective_bot_email, token=token, temp_parent=temp_parent,
    )

    # Verification records name the head the REMOTE now holds, read back above,
    # and only when it is the commit the checks ran against: a head that cannot
    # be confirmed, or that differs, is not a measurement of what was pushed, so
    # the gate stays not measured rather than being recorded against a guess.
    verification_record_ids: list[str] = []
    if verify_results:
        confirmed_head = remote_readback_envelope.get("remote_head_sha")
        if confirmed_head and confirmed_head == verified_head:
            verification_record_ids = _emit_verify_records(
                verify_results, head_sha=confirmed_head, project_root=project_root,
                owner=owner, repo=repo, profile_items=verify_profile_items,
            )
        else:
            print(
                f"push: WARNING -- no verdict record was written for the verification "
                f"run: the remote head {confirmed_head or 'could not be read back'} is not "
                f"confirmed to be the commit it ran against ({verified_head or 'unreadable'}). "
                f"Those gates will read as not measured at the pushed head.",
                file=sys.stderr,
            )

    pre_existing = fold_pr_number is not None
    pr_number = fold_pr_number
    issue_step = IssueLinkStep(
        issue_number=args.issue_number, issue_task=args.issue_task, task_id=args.task_id,
        repo=RepoRef.for_platform(args.platform, owner, repo, api_base), token=token,
    )
    if not pre_existing:
        body = issue_step.linked(body)
    try:
        if pre_existing:
            pass  # fold form: the PR already exists, so no create call is made
        elif args.platform == PLATFORM_GITHUB:
            pr_number = github_backend.create_pr(
                owner, repo, token=token, head=branch, base=args.base,
                title=args.title, body=body, opener=opener,
            )
        else:
            pr_number = forgejo_create_pr(
                api_base, owner, repo, token=token, head=branch, base=args.base,
                title=args.title, body=body, opener=opener,
            )
    except PrOpenError as exc:
        # A 409/422 can mean a PR for this head/base pair already exists. That
        # is the success this call reports, but only when a read-only lookup
        # positively finds exactly one open PR: the status alone is not proof.
        # Any other outcome (no match, several, a lookup error, any other
        # status) falls through to the failure below.
        if exc.status_code in (409, 422):
            try:
                existing = _open_pr_numbers(
                    args, owner, repo, api_base, branch, token=token, opener=opener,
                )
            except PrOpenError:
                existing = []
            if len(existing) == 1:
                pr_number = existing[0]
                pre_existing = True
        if not pre_existing:
            _fail_create_pr(exc, remote_readback_envelope)

    pr_url = _pr_url(args, owner, repo, api_base, pr_number)
    if pre_existing:
        issue_step.link_open_pr(
            lambda: _read_pr_body(args, owner, repo, api_base, pr_number, token=token, opener=opener),
            lambda linked: _write_pr_body(
                args, owner, repo, api_base, pr_number, linked, token=token, opener=opener
            ),
        )

    # NO bare local head_sha (lr-361de3, FALSE-REPORT FIX): prior to this
    # fix, the envelope carried BOTH a bare `head_sha` (this verb's own local
    # `git rev-parse HEAD`, via _resolve_head_sha) AND
    # `remote_readback_envelope`'s `remote_head_sha` (the SAME commit,
    # confirmed via a genuine `git ls-remote` round-trip) -- a caller had no
    # way to tell which of the two same-shaped SHA fields was the
    # authoritative remote fact and which was a local read formatted
    # identically to it. Verified real and unfixed on origin/main (this
    # task's own research pass, seq 2 item (c) instance 1) -- the in-flight
    # lr-2500b7 branch touched ONLY _run_update_pr, never this create path.
    # THE FIX: drop the bare local value entirely. remote_readback_envelope's
    # `remote_head_sha` (and the new `readback` key below) is now the SOLE
    # SHA this envelope reports -- there is exactly one field a caller can
    # read as "the pushed commit," and it is always the remote-confirmed
    # one (or explicitly absent/unverified when the readback itself could
    # not confirm it -- see _perform_remote_readback's own docstring).
    envelope = {
        "pr_number": pr_number, "pr_url": pr_url, "owner": owner, "repo": repo,
    }
    envelope.update(remote_readback_envelope)
    if pre_existing:
        envelope["pre_existing"] = True
    if verification_record_ids:
        envelope["verdict_records"] = verification_record_ids
    if reused_records:
        envelope["verification"] = VERIFICATION_REUSED
        envelope["reused_records"] = [record.id for record in reused_records]
    issue_step.report(envelope)
    envelope.update(identity_fields or {})
    ratio = ratio_for_push(project_root, args.base)
    envelope["ratio"] = ratio
    print(notice_line(ratio), file=sys.stderr)

    if pre_existing:
        print(
            f"push: the push landed; PR #{pr_number} already exists for "
            f"{branch!r} -> {args.base!r}: {pr_url}. No PR was created, and "
            f"any --title/--body was not applied -- use --update-pr --pr "
            f"{pr_number} to edit the title or body."
        )
    else:
        print(f"push: PR #{pr_number} opened: {pr_url}")
    print(json.dumps(envelope))
    return EXIT_OK


def _fail_create_pr(exc: PrOpenError, remote_readback_envelope: dict) -> None:
    """Exit EXIT_PR_FAILED for a genuine PR-create failure, with the message
    that says whether the push itself landed.

    KNOWN TRAP: a redundant PR-create call can 409/422 ("PR already exists
    for this head/base pair") even though the git push before it already
    landed. A confirmed single existing PR is handled by the caller as a
    success; what reaches here is a failure the lookup could not resolve, so
    the message is unambiguous about WHICH part failed and reports the
    confirmed remote_head_sha the readback already obtained."""
    remote_sha_note = (
        f" The push itself already landed -- remote_head_sha "
        f"{remote_readback_envelope.get('remote_head_sha')!r} was "
        f"confirmed via a fresh {remote_readback_envelope.get('remote_head_sha_source')!r} "
        f"readback before this PR-open call was attempted."
        if remote_readback_envelope.get("remote_head_sha")
        else (
            " git push itself exited 0 before this PR-open call, so the "
            "push landed; only the post-push remote readback could not "
            "confirm the remote head (see the readback warning above) -- "
            "do not treat this exit as a failed push."
        )
    )
    likely_redundant = (
        f" HTTP {exc.status_code} may mean a PR for this head/base pair "
        f"already exists (a REDUNDANT create, not a failed push) -- check "
        f"the target repo for an existing open PR from this branch before "
        f"retrying create."
        if exc.status_code in (409, 422)
        else ""
    )
    _fail(f"{exc}{remote_sha_note}{likely_redundant}", code=EXIT_PR_FAILED)

if __name__ == "__main__":
    sys.exit(main())
