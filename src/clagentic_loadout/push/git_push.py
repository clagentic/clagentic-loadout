"""push.git_push — token-safe `git push` via GIT_ASKPASS + HOME isolation.

Wave B slice 3 (lr-09ca, tome #688). Ported from the reference push
transport's token-injection strategy (git_push_with_token, lr-350c/lr-82df)
— this is a SECURITY POSTURE the task explicitly requires preserved
verbatim, not identity to strip:

  - Token is written to a temp file (mode 0600), never placed on argv or in
    the remote URL.
  - GIT_ASKPASS points at a tiny generated shell script that reads the token
    from that file — git calls the script once per credential prompt; the
    token never appears in a log line git itself emits. The script answers
    only git's prompts for the approved addresses (see push.git_login).
  - HOME is isolated to an empty per-call temp dir for the push subprocess.
    GIT_ASKPASS does NOT take precedence over ~/.netrc or
    ~/.git-credentials for http(s) remotes — libcurl resolves those BEFORE
    GIT_ASKPASS is ever consulted. An ambient credential under the real HOME
    (mapping the target host to a different identity) would silently win
    over the configured token. Isolating HOME to an empty dir removes every
    ambient credential source, making GIT_ASKPASS the sole credential input.
  - The whole token-carrying temp dir is removed in a finally block.

No token value is ever included in a raised exception message — only git's
own stderr (which git-credential does not populate with the token) and,
optionally, a platform-mismatch hint string built from static labels.

REJECT-REASON PARSER, NOT A SUBSTRING CLASSIFIER (lr-f57f13, D6 DECIDED):
prior revisions of this module classified a push failure by substring-
matching known phrases across the WHOLE stderr blob
("non-fast-forward"/"fetch first" in lower(), etc.) — an ENUMERATE-THE-GOOD
taxonomy that is fail-OPEN by construction on the diagnostic axis: any cause
nobody anticipated silently falls into "unknown," which reads to an operator
as "the tool has no information" even when raw stderr (always carried,
never gated on classification -- see push.errors.GitPushError) already had
the answer in it. Three real, proven bugs of exactly this shape shipped
under that construction (git 2.43.0, verified):
  1. A --force-with-lease rejection prints "(stale info)" as a DISTINCT
     THIRD literal beside "non-fast-forward"/"fetch first" -- neither
     substring matched, so a genuine lease-staleness rejection (the OPPOSITE
     of "no information": git's own hint text for THIS one case is a bare
     three lines with no explanatory hint block at all, unlike a plain
     "fetch first" rejection's five hint: lines) fell through to "unknown."
  2. A "cannot lock ref" server-side race falls through to "unknown" when
     it arrives with no "remote: "-prefixed line.
  3. "error: src refspec X does not match any" (a LOCAL refspec-resolution
     failure, e.g. loadout pushing a branch name that does not exist
     locally under that exact name) was misattributed to
     local-hook-rejected -- WORSE than unknown, a confidently FALSE label,
     because _extract_local_hook_lines treated any unprefixed line above
     the summary as hook output with no verification a hook actually ran.

THE FIX: git states the per-ref rejection reason in a FIXED, PARSEABLE
POSITION -- the parenthetical in
`! [rejected]        <refspec> (<reason>)` or
`! [remote rejected] <refspec> (<reason>)`. `_parse_reject_reason` lifts
that reason VERBATIM rather than re-deriving it via substring guesswork.
This is exhaustive BY CONSTRUCTION over every reason git's porcelain output
can produce (a new git version adding a new reason literal is still parsed
correctly, since the parser reads the position, not an enumerated string
list) and immune to the enumerate-the-good trap: adding a fourth or fifth
substring branch to the old classifier would have preserved the exact
construction that produced all three bugs above, just moved the boundary.
`_classify_push_failure` now derives its coarse sub_cause LABEL (see
push.push_failure_labels) from the parsed reason plus the pre-existing
remote-line/local-hook-line/transport-substring signals, but the reason
text itself is always parsed structurally first.

NEVER FORCES (lr-d9683c): `git_push_with_token` has no force or lease
parameter and its argv never carries `--force`/`--force-with-lease`. An
automatic lease on a re-authored branch could overwrite a published branch,
so the capability is gone rather than gated; a genuine non-fast-forward is
git's own rejection, reported with NON_FAST_FORWARD_HINT.

Push-failure observability (ported for parity from the reference push
transport's lr-a1fd4d / lr-8460a4 fixes, refined by lr-f57f13): a bare
client-side summary line ("error: failed to push some refs") is
undiagnosable on its own. On failure this module additionally:
  - extracts and surfaces "remote: "-prefixed lines verbatim (the actual
    pre-receive/hook rejection reason a server sends back);
  - detects and surfaces a LOCAL .git/hooks/pre-push abort distinctly from
    a remote rejection or a transport failure;
  - parses the per-ref reject-reason parenthetical structurally (see
    above), rather than substring-matching the whole blob;
  - classifies the failure into a coarse sub_cause label (see
    push.push_failure_labels for the full enumerable set) folded into the
    raised message text, ALWAYS alongside the full raw transcript -- never
    instead of it (classification is additive metadata, never a
    replacement for the evidence -- see push.errors.GitPushError); and
  - honors an opt-in GIT_TRACE passthrough (see _GIT_TRACE_ENV_VAR) so
    transport vs. local-hook vs. remote-hook phase is distinguishable at
    the source when the coarse classification isn't enough.

DISCOVERABLE --verbose/--trace, SAME PASSTHROUGH (lr-68039e): the
GIT_TRACE passthrough above was, until this task, reachable ONLY via the
undiscoverable CLAGENTIC_LOADOUT_PUSH_GIT_TRACE env var -- absent from
`push --help` entirely. `push.verb`'s `--verbose`/`--trace` flag now sets
this SAME env var's effect programmatically (see *verbose* below) rather
than adding a second trace mechanism; the env var keeps working as a
compat alias for a caller that already sets it. `git push -v` is also
added to the argv on the same flag, for the ordinary (non-GIT_TRACE)
verbose-porcelain output git itself defines.

--DRY-RUN, THE SAME CALL SITE (lr-68039e): a read-only substitute for an
agent shelling out to raw git when a push fails opaquely. *dry_run* below
appends `--dry-run` to the SAME argv this function always builds -- through
the SAME `_credentialed_git_env` envelope, the SAME single
`subprocess.run` call, the SAME hermeticity pre-flight (`check_git_version`,
`check_repo_local_config_hazards`) a real push runs. This is deliberate:
a dry-run that used a second call site or skipped pre-flight would report
success where a real push would refuse, which is a misleading affordance,
worse than no affordance at all. On a dry-run, this function prints the
transcript (git's own lines only, remote locations replaced, pre-push hook
output withheld) to stderr UNCONDITIONALLY --
including on the exit-0 case a real push's own success path never prints
anything for, since a dry-run's only purpose is to surface that
transcript to the caller.

REPORTING RESOLVED FACTS, NOT GUESSES (CLAUDE.md hard rule 4; lr-f57f13
REJECTED an alternative that would have violated it): even when
classification lands on "unknown," this module reports what it OBSERVED --
exit code, stderr byte count, whether a "To <url>" line was present (the
real did-we-reach-transport signal), the resolved refspec -- never a narrative claim like "the push
either never reached the server-side hook or was refused before it," which
would be flatly false for a locally-detected non-fast-forward/lease failure
(absence of remote sideband is EXPECTED and carries zero information in
that case; the push was rejected client-side and the server was never
asked at all).

SECRET REDACTION, STRUCTURAL AT GitPushError CONSTRUCTION (lr-f57f13,
hardened per a pre-merge security review): every field this module passes
into `GitPushError` is redacted INSIDE that class's own `__init__` (see
push.errors.GitPushError) — this module passes *known_secrets=(token,)*
through to the constructor rather than pre-redacting each argument itself,
so the guarantee holds regardless of which module constructs a
`GitPushError` in the future, not merely because this module's own call
site happens to redact first.

CREDENTIALED PRE-PUSH FETCH (lr-f57f13, pre-merge security review
finding, fixed here): `push.verb` fetches the target branch's remote-tracking
ref before bot-identity re-authoring so already-pushed commits are never
rebuilt. The FIRST shipped version of a pre-push fetch
ran a bare ambient `git fetch` with no credential envelope at all —
outside the minted-token path this module exists to enforce, and on
failure folded raw, unredacted stderr into a printed warning.
`_credentialed_git_env` below is the SHARED environment-construction
primitive (GIT_ASKPASS + isolated HOME + opt-in GIT_TRACE) both
`git_push_with_token` and the new `git_fetch_with_token` build their
subprocess call on top of — a single tested implementation of "how this
package talks to a remote with a minted token," rather than a second,
divergent copy for the pre-push fetch to reinvent (and potentially get
wrong) on its own.

HERMETIC AGAINST AMBIENT CREDENTIAL MACHINERY, NOT MERELY HOME-ISOLATED
(lr-a868d2): HOME isolation alone (the posture above, unchanged) removes
~/.netrc / ~/.git-credentials / ~/.gitconfig as ambient sources but does NOT
reach a `credential.helper` configured at SYSTEM scope (/etc/gitconfig) or
at REPO-LOCAL scope (the target repo's own `.git/config`, which git reads
unconditionally — no environment variable disables it). The operator
constraint driving this fix: workspace credentials may ALWAYS exist and
differ across environments, so the guarantee cannot depend on the host
having been cleaned. `_credentialed_git_env` takes its environment from
`push.git_hermeticity.isolated_git_env` (GIT_CONFIG_GLOBAL/SYSTEM
redirected to /dev/null, GIT_CONFIG_NOSYSTEM=1, any ambient GIT_ASKPASS/
SSH_ASKPASS/GIT_SSH/GIT_SSH_COMMAND stripped before this module's own
GIT_ASKPASS is set, and any GIT_CONFIG_COUNT/KEY_<n>/VALUE_<n> injection
channel removed) and adds `-c credential.helper=""` as a command-scope
override on the subprocess argv itself (see push.git_hermeticity's own
module docstring for why the env-level recipe is required and the `-c`
override alone is not sufficient). The checkout's config cannot be suppressed by
any of the above — see `push.git_hermeticity.check_repo_local_config_hazards`
and `git_push_with_token`/`git_fetch_with_token`'s own fail-closed
validation of it before either ever spawns a subprocess. A minimum git
version (`push.git_hermeticity.MIN_GIT_VERSION`, 2.20) is also enforced
before any credentialed call, for git's own protected-configuration
guarantee that a command-line `-c` override wins over repo-local config for
security-sensitive keys.

None of this ever surfaces the token: remote/hook text is the server's or
the local repo's own message, never anything git-credential populates.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from clagentic_loadout.process_tree import run_to_completion
from clagentic_loadout.push import private_repo
from clagentic_loadout.push.destination_guard import (
    approved_urls,
    destinations_are_local,
    is_local_destination,
    push_locations,
)
from clagentic_loadout.push.errors import GitPushError
from clagentic_loadout.push.git_hermeticity import (
    GitVersionTooOldError,
    RepoLocalConfigHazardError,
    check_git_version,
    check_repo_local_config_hazards,
    isolated_git_env,
)
from clagentic_loadout.push.git_login import (
    Login,
    checkout_proxy_arguments,
    empty_proxy_passwords,
    make_askpass_script,
)
from clagentic_loadout.push.push_failure_labels import (
    NON_FAST_FORWARD_HINT,
    PERMISSION_DENIED_HINT,
    SUB_CAUSE_AUTH_FAILED,
    SUB_CAUSE_BAD_REFSPEC,
    SUB_CAUSE_LOCAL_HOOK_REJECTED,
    SUB_CAUSE_MALFORMED_TOKEN,
    SUB_CAUSE_NON_FAST_FORWARD,
    SUB_CAUSE_OTHER_REJECT_REASON,
    SUB_CAUSE_PERMISSION_DENIED,
    SUB_CAUSE_PRE_RECEIVE_REJECTED,
    SUB_CAUSE_TRANSPORT,
    SUB_CAUSE_UNKNOWN,
)
from clagentic_loadout.push.push_redaction import redact_push_secrets, redact_remote_locations

#: git-transport auth failure substrings that plausibly indicate a
#: platform/credential mismatch rather than a dead credential.
_AUTH_MISMATCH_MARKERS = ("invalid username or token", "authentication failed")

#: Env var name for the opt-in GIT_TRACE passthrough. When set to a truthy
#: value, git's own trace output (packet negotiation, hook invocation,
#: transport phase) is captured into the push subprocess's stderr so the
#: failure message can show, at the source, which phase (local hook /
#: transport / remote) the push actually reached — without depending on
#: server-side logs. Off by default: GIT_TRACE output is verbose and not
#: needed for the common case where remote/local-hook extraction below
#: already names the cause. See push.push_redaction: this trace output
#: passes through the same redaction choke point as everything else before
#: it can reach a raised message.
_GIT_TRACE_ENV_VAR = "CLAGENTIC_LOADOUT_PUSH_GIT_TRACE"

#: The exact client-side summary line git prints on any push rejection,
#: regardless of cause. Used as the anchor for _extract_local_hook_lines:
#: any non-blank stderr line ABOVE this summary, when there are no
#: "remote: " lines, is the local pre-push hook's own output (the hook runs
#: client-side, before any network I/O, and git does not prefix its output
#: at all — unlike a rejecting remote, which git DOES prefix with "remote:").
_PUSH_FAILURE_SUMMARY_MARKER = "error: failed to push some refs"

#: Prefixes of git's OWN client-side status lines that can legitimately
#: precede the summary line without a hook being involved — e.g. a plain
#: non-fast-forward rejection prints "To <url>" then
#: " ! [rejected]  <refspec> (non-fast-forward)" before the generic summary.
#: These must NOT be misattributed to a local pre-push hook: a hook's own
#: output is never one of git's own fixed status-line shapes. Matched by
#: prefix so refspec/URL text after the marker doesn't defeat the match.
_GIT_OWN_STATUS_LINE_PREFIXES = ("To ", "! [", "!  [")

#: The literal prefix of git's client-side destination line, e.g.
#: "To /path/to/remote.git" or "To https://host/owner/repo.git" -- presence
#: of this line is the REAL did-we-reach-transport signal (per this task's
#: own REPORTING RESOLVED FACTS section): git prints it once it has resolved
#: and begun talking to the named remote, independent of whether the remote
#: ultimately accepted or rejected anything.
_TO_LINE_PREFIX = "To "

#: A single stderr line reporting the LOCAL refspec itself did not resolve
#: — e.g. loadout building "<branch>:<branch>" from a branch name that does
#: not exist locally under that exact name. This is a usage/argument-shape
#: defect, never a remote or local-hook rejection (lr-f57f13 bug 3: this
#: shape was previously misattributed to local-hook-rejected because it has
#: no "To "/"! [" line above the summary to exclude it structurally).
_BAD_REFSPEC_PREFIX = "error: src refspec "

#: Structural parser for git's per-ref rejection line, matching EITHER
#: porcelain shape:
#:   " ! [rejected]        <refspec> (<reason>)"
#:   " ! [remote rejected] <refspec> (<reason>)"
#: Lifting the parenthetical VERBATIM is exhaustive by construction over
#: every reason git's porcelain output can produce (lr-f57f13, D6 DECIDED)
#: — a future git version adding a new literal is still parsed correctly,
#: since this reads the FIXED POSITION, not an enumerated string list.
#: Whitespace after "[rejected]"/"[remote rejected]" is variable-width
#: (git pads it for column alignment), hence `\s+`.
_REJECT_REASON_RE = re.compile(
    r"^\s*!\s*\[(?:rejected|remote rejected)\]\s+\S+\s+->\s+\S+\s+\((?P<reason>[^)]+)\)\s*$"
)

#: Known non-fast-forward-shaped reject reasons (lr-f57f13 bug 1 fix): git
#: emits "non-fast-forward" for a bare `--force`-less rejection, "fetch
#: first" for the "someone else already pushed" case, and "stale info" for
#: a --force-with-lease rejection whose remote-tracking ref loadout never
#: refreshed before evaluating the lease against it. All three are the SAME
#: coarse shape from an operator's perspective — a client-side conflict
#: against remote state the local repo does not yet have — and all three
#: get the SAME sub_cause label; the individual literal is still preserved
#: verbatim in `GitPushError.reject_reason` for anyone who needs the
#: distinction.
_NON_FAST_FORWARD_REASONS = frozenset({"non-fast-forward", "fetch first", "stale info"})


#: git's own client-side transport-auth failure line, e.g.:
#:   fatal: Authentication failed for 'http://host/owner/repo.git/'
#: This is HOST-INDEPENDENT: git itself emits this literal (not a vendor
#: message) whenever libcurl's credential negotiation is rejected, regardless
#: of which platform is on the other end. lr-91bac6: a Forgejo 401 response
#: body is ALSO prefixed "remote: " -- exactly like genuine pre-receive/
#: policy text -- so remote-line presence alone cannot distinguish a dead
#: credential from a branch-protection gate. This marker is checked BEFORE
#: the remote-lines branch in _classify_push_failure for that reason.
_AUTH_FAILED_MARKER = "authentication failed"


def _is_auth_failure(stderr: str) -> bool:
    """True when *stderr* carries git's own host-independent transport-auth
    failure shape ("fatal: Authentication failed for '<url>'") -- see
    _AUTH_FAILED_MARKER. Anchored on git's own literal, never on
    platform-specific vendor wording (e.g. Forgejo's "Credentials are
    incorrect or have expired" body text), so this holds across hosts."""
    return _AUTH_FAILED_MARKER in stderr.lower()


#: git's own client-side line for an HTTP 403 from the smart-HTTP endpoint:
#:   fatal: unable to access '<url>': The requested URL returned error: 403
#: Host-independent, like _AUTH_FAILED_MARKER; vendor body text is not used.
_PERMISSION_DENIED_MARKER = "the requested url returned error: 403"


def _is_permission_denied(stderr: str) -> bool:
    """True when *stderr* carries git's own HTTP 403 line (see
    _PERMISSION_DENIED_MARKER): the credential authenticated but may not
    write."""
    return _PERMISSION_DENIED_MARKER in stderr.lower()


#: Generic (non-vendor-specific) malformed-credential-SHAPE vocabulary
#: (lr-91bac6, comment #1 case (c)): a server-side credential validator
#: repudiating the SHAPE of a token (wrong number of segments, a parse
#: failure) rather than an expiry/revocation/scope denial of an otherwise
#: well-formed one. NAMED TRADE-OFF (see SUB_CAUSE_MALFORMED_TOKEN's own
#: docstring in push_failure_labels): git's own transport layer does not
#: distinguish "malformed" from "expired" -- both arrive as the identical
#: HTTP-401 -> "fatal: Authentication failed" shape (verified against a
#: real Gitea/Forgejo-shaped server), so there is no purely git-transport-
#: level anchor available for this case the way _AUTH_FAILED_MARKER is for
#: auth-failed in general. This vocabulary is anchored on RFC 7519's own
#: JSON Web Token structural-validation term of art ("malformed" / "invalid
#: ... segment(s)" / "invalid ... token"), the industry-standard way a
#: credential-shape validation failure is described, not a single vendor's
#: exact phrasing -- but it is still, unavoidably, a body-text signal
#: rather than a git-emitted one. A host that names this failure some other
#: way falls through to SUB_CAUSE_AUTH_FAILED instead (same "go fix your
#: credential" family, never a false pre-receive-rejected).
_MALFORMED_TOKEN_MARKERS = (
    "malformed",
    "invalid number of segments",
    "invalid token",
)


def _is_malformed_token_failure(stderr: str) -> bool:
    """True when *stderr* carries generic malformed-credential-SHAPE
    vocabulary (see _MALFORMED_TOKEN_MARKERS) alongside git's own
    "Authentication failed" transport marker -- i.e. the server answered
    (git reached the point of reporting an auth failure at all) and its own
    response body describes a credential-SHAPE rejection, not a bare
    connection failure that merely happens to mention one of these words in
    an unrelated context. Requiring _is_auth_failure to also hold keeps
    this scoped to the actual transport-auth-failure shape, matching
    _AUTH_MISMATCH_MARKERS' own existing convention of only firing within
    an auth-shaped failure."""
    lower = stderr.lower()
    return _is_auth_failure(stderr) and any(marker in lower for marker in _MALFORMED_TOKEN_MARKERS)


def _extract_remote_lines(stderr: str) -> list[str]:
    """Extract the remote-side lines from git push stderr.

    git prefixes every line the remote (receive-pack / pre-receive hook)
    sends back with "remote: " — these lines carry the ACTUAL rejection
    reason (pre-receive hook policy text, e.g.) and are otherwise dropped
    when the caller only surfaces the generic client-side summary line
    ("error: failed to push some refs to <url>").

    Blank "remote:" separator lines (git emits a bare "remote: " between
    hook sections) are dropped; only lines carrying real content survive.

    Returns an empty list when stderr contains no "remote: " lines (e.g. a
    transport-level failure that never reached the server).
    """
    lines = []
    for line in stderr.splitlines():
        stripped = line.strip()
        if stripped.startswith("remote:"):
            content = stripped[len("remote:") :].strip()
            if content:
                lines.append(content)
    return lines


def _is_git_own_status_line(stripped_line: str) -> bool:
    """True when *stripped_line* is one of git's own fixed client-side
    status lines (push destination / per-ref rejection annotation), not
    hook output."""
    return stripped_line.startswith(_GIT_OWN_STATUS_LINE_PREFIXES)


def _has_to_line(stderr: str) -> bool:
    """True when stderr contains git's client-side destination line ("To
    <remote>") — the REAL did-we-reach-transport signal (see module
    docstring, REPORTING RESOLVED FACTS). git prints this line once it has
    resolved the remote and begun negotiating with it, regardless of
    whether that negotiation is ultimately accepted or rejected — a bad
    refspec or an early transport failure never reaches this point."""
    return any(line.strip().startswith(_TO_LINE_PREFIX) for line in stderr.splitlines())


def _is_bad_refspec_line(stripped_line: str) -> bool:
    """True when *stripped_line* is git's own "src refspec ... does not
    match any" line (lr-f57f13 bug 3) — a LOCAL refspec-resolution failure,
    never local-hook output."""
    return stripped_line.startswith(_BAD_REFSPEC_PREFIX)


def _has_bad_refspec_line(stderr: str) -> bool:
    return any(_is_bad_refspec_line(line.strip()) for line in stderr.splitlines())


def _parse_reject_reason(stderr: str) -> str | None:
    """Parse git's per-ref reject-reason parenthetical from a fixed,
    structural position (module docstring, D6 DECIDED) rather than
    substring-matching the whole blob. Returns the reason VERBATIM (e.g.
    "stale info", "non-fast-forward", "cannot lock ref 'refs/heads/main': ...",
    "pre-receive hook declined"), or None when no such line is present
    (e.g. a bad-refspec or transport failure, which has no "! [...]" line
    at all)."""
    for line in stderr.splitlines():
        match = _REJECT_REASON_RE.match(line)
        if match:
            return match.group("reason").strip()
    return None


def _extract_local_hook_lines(stderr: str, stdout: str = "") -> list[str]:
    """Extract a local pre-push hook's own stdout/stderr lines from a git
    push subprocess's captured output.

    A client-side ``.git/hooks/pre-push`` script runs BEFORE any network
    negotiation. When it exits non-zero, git aborts the push. Critically,
    git does NOT fold the hook's stdout into its own stderr stream — the
    hook inherits the parent git process's stdout and stderr file
    descriptors DIRECTLY (lr-91bac6 comment #2, case (d), confirmed against
    a real git 2.43.0 pre-push hook): whichever stream the hook's own
    script writes to is where that text lands when a caller captures the
    two streams separately (as `subprocess.run(capture_output=True)` does).
    A hook that writes its diagnostic via a bare `echo` (no `1>&2`) — an
    extremely common pattern for a "friendly" install/version-check message
    — puts its entire text on stdout, invisible to a stderr-only extractor.
    Before this fix, that shape produced `local_hook_lines=()`,
    `remote_lines=()`, `reached_transport=False`, and fell all the way
    through to `sub_cause="unknown"` — indistinguishable from a genuine
    unexplained failure, discarding a hook message that WAS captured (on
    result.stdout) but never read by any extractor.

    *stdout* is OPTIONAL (defaults to "") so classification call sites that
    only have stderr available (e.g. the classifier corpus, which works
    from real git stderr text with no stdout counterpart) keep working
    unchanged.

    Combines two sources, in order:
      1. stdout content verbatim, line by line — on a local-hook rejection
         (no "remote: " lines), stdout can ONLY be the hook's own text; git
         itself never writes anything of its own to stdout on this path
         (its status/summary lines are always stderr).
      2. the stderr lines preceding git's own generic summary line
         ("error: failed to push some refs to '<url>'"), EXCLUDING git's own
         fixed status-line shapes ("To <url>", " ! [rejected] ...") and a
         "src refspec ... does not match any" line (lr-f57f13 bug 3) — same
         exclusion logic as before this fix, unchanged.

    Returns the combined content (stdout lines first, then stderr lines, in
    order), or an empty list when:
      - stderr contains "remote: " lines (this is a remote-side rejection,
        not a local one — see _extract_remote_lines) — stdout is ALSO
        ignored in that case, since a remote-side rejection has no local
        hook involved at all;
      - stdout is empty AND (the stderr summary marker is absent, e.g. a
        "fatal: unable to access..." transport error that never reaches the
        point of printing git's generic summary line, OR every stderr line
        before the summary is one of git's own fixed status lines / a
        bad-refspec line) — a bare transport or non-fast-forward failure
        with nothing on either stream to attribute to a hook.
    """
    if _extract_remote_lines(stderr):
        return []
    hook_lines: list[str] = [stripped for line in stdout.splitlines() if (stripped := line.strip())]
    lines = stderr.splitlines()
    saw_summary = False
    stderr_hook_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(_PUSH_FAILURE_SUMMARY_MARKER):
            saw_summary = True
            break
        if stripped and not _is_git_own_status_line(stripped) and not _is_bad_refspec_line(stripped):
            stderr_hook_lines.append(stripped)
    if saw_summary:
        hook_lines.extend(stderr_hook_lines)
    return hook_lines


def _classify_push_failure(stderr: str, stdout: str = "") -> str:
    """Classify a failed git push into a coarse sub-cause (see
    push.push_failure_labels for the full enumerable label set).

    lr-f57f13 D6 DECIDED: derives from `_parse_reject_reason`'s structural
    parse FIRST, rather than substring-matching the whole stderr blob — see
    module docstring for the three proven bugs this replaces
    (stale-info-as-unknown, cannot-lock-ref-as-unknown,
    src-refspec-as-local-hook-rejected).

    *stdout* (lr-91bac6 comment #2, case (d)): OPTIONAL, defaults to "" for
    a call site that only has stderr (e.g. the classifier corpus below).
    Passed through unchanged to `_extract_local_hook_lines` — a local
    pre-push hook's diagnostic can land on EITHER stream depending on
    whether the hook script itself redirects to stderr (see that function's
    own docstring for why git does not fold hook stdout into its stderr).
    Without this, a stdout-only hook message produces empty
    `local_hook_lines`, and this classifier falls all the way through to
    `unknown` even though `reached_transport` is correctly `False` and the
    hook's own diagnostic WAS captured, just on the stream this classifier
    used to ignore.

    Ordering:
      1. A "src refspec ... does not match any" line (bad-refspec) is
         checked FIRST and unconditionally — this shape is a local
         refspec-resolution failure that occurs before ANY hook could run
         or any network call could happen, and previously fell into
         local-hook-rejected purely because it has no "To "/"! [" line to
         exclude it (lr-f57f13 bug 3).
      2. git's own host-independent transport-auth failure shape
         ("fatal: Authentication failed for '<url>'", see _is_auth_failure)
         -> auth-failed OR malformed-token. Checked BEFORE the remote-lines
         branch below (lr-91bac6): Forgejo (and other hosts) prefix their
         HTTP 401 response body with "remote: " exactly as they prefix
         genuine pre-receive/policy text, so remote-line presence alone
         cannot tell a rejected credential from a branch-protection gate.
         Anchoring on git's own literal instead of any vendor wording keeps
         this correct across hosts. WITHIN this auth-failure shape, a
         SECOND distinction (lr-91bac6 comment #1, case (c)) further splits
         it: _is_malformed_token_failure is checked FIRST -- a server-side
         credential-SHAPE repudiation (malformed/garbled token, a JWT
         parse failure) is a DIFFERENT remediation (fix the credential-
         minting/broker path) from a well-formed-but-rejected credential
         (auth-failed's own case: rotate a dead/expired/revoked one). Git's
         transport layer does not distinguish these two causes (both are
         the identical HTTP-401 shape, verified empirically -- see
         push_failure_labels.SUB_CAUSE_MALFORMED_TOKEN's own docstring for
         the full trade-off this necessarily body-text-anchored check
         accepts), so malformed-token is checked first specifically so it
         is never absorbed into the auth-failed bucket, and falls back to
         auth-failed (never to pre-receive-rejected) when the body text
         does not use recognizable malformed-credential vocabulary.
      2b. git's own host-independent HTTP 403 line ("The requested URL
         returned error: 403", see _is_permission_denied) -> permission-denied.
         The host authenticated the credential and refused the write; its
         "remote: " body is not a hook's output, so this is checked before
         the remote-lines branch.
      3. Remote lines present (and not an auth failure of either kind) ->
         pre-receive-rejected (a "cannot lock ref" server race also arrives
         this way when it carries a "remote: " line — lr-f57f13 bug 2's
         proven repro).
      4. Local hook lines present (and no remote lines, no bad-refspec) ->
         local-hook-rejected. Checked against BOTH streams (lr-91bac6
         comment #2, case (d)) — a hook's diagnostic on stdout alone
         (common for a bare `echo` with no `1>&2`) is a first-class
         local-gate outcome here, exactly like a hook's diagnostic on
         stderr, and this branch fires for it BEFORE any fallthrough to
         unknown can occur. `reached_transport=False` combined with
         non-empty hook output on either stream is never reported as
         unknown.
      5. A parsed reject reason matching a known non-fast-forward-shaped
         literal (non-fast-forward / fetch first / stale info) ->
         non-fast-forward.
      6. A parsed reject reason that does not match any known shape ->
         other-reject-reason (classification found A reason, just not one
         this taxonomy names yet — never silently relabeled "unknown").
      7. No reject reason, but a recognized transport-failure substring ->
         transport.
      8. None of the above -> unknown. ALWAYS carries the full raw
         transcript on the raised GitPushError regardless (see that class's
         own docstring) — this label states "the classifier could not name
         a cause," never "the remote said nothing" (see module docstring,
         REPORTING RESOLVED FACTS, for why the latter would be an unproven
         and possibly false narrative).

    This is a best-effort classification for the failure message; callers
    should still surface the raw (and remote-extracted / hook-extracted /
    reject-reason) text rather than relying on the label alone —
    classification is ADDITIVE METADATA, never a substitute for the
    transcript (see push.errors.GitPushError).
    """
    if _has_bad_refspec_line(stderr):
        return SUB_CAUSE_BAD_REFSPEC
    if _is_malformed_token_failure(stderr):
        return SUB_CAUSE_MALFORMED_TOKEN
    if _is_auth_failure(stderr):
        return SUB_CAUSE_AUTH_FAILED
    if _is_permission_denied(stderr):
        return SUB_CAUSE_PERMISSION_DENIED
    if _extract_remote_lines(stderr):
        return SUB_CAUSE_PRE_RECEIVE_REJECTED
    if _extract_local_hook_lines(stderr, stdout):
        return SUB_CAUSE_LOCAL_HOOK_REJECTED

    reason = _parse_reject_reason(stderr)
    if reason is not None:
        if reason.lower() in _NON_FAST_FORWARD_REASONS:
            return SUB_CAUSE_NON_FAST_FORWARD
        return SUB_CAUSE_OTHER_REJECT_REASON

    lower = stderr.lower()
    if (
        "could not resolve host" in lower
        or "could not connect" in lower
        # git/libcurl's actual real-world phrasing (verified against git
        # 2.43.0's own libcurl backend, lr-f57f13): "Couldn't connect to
        # server", not "could not connect" -- both are kept since the exact
        # wording is libcurl-version-dependent and neither superseded the
        # other in observed output.
        or "couldn't connect to server" in lower
        or "connection timed out" in lower
        or "connection refused" in lower
    ):
        return SUB_CAUSE_TRANSPORT
    return SUB_CAUSE_UNKNOWN


#: Command-scope override prepended to every credentialed git invocation
#: (lr-a868d2): defense-in-depth alongside the env-level neutralization in
#: `neutralize_ambient_git_env` -- NOT sufficient alone (see
#: push.git_hermeticity's own module docstring for why an empty `-c`
#: override cannot clear an inherited MULTI-VALUED credential.helper list by
#: itself), but still worth applying once the env-level fix already makes
#: the multi-valued-list problem moot: this override wins for THIS
#: invocation specifically over anything that could otherwise re-enter via
#: repo-local config precedence rules on a git version at or above the
#: enforced minimum.
_HERMETIC_ARGV_PREFIX = ["-c", "credential.helper="]


@contextlib.contextmanager
def _destination_git_env(
    remote: str,
    token: str | None,
    *,
    push: bool,
    git_cwd: Path | None,
    force_trace: bool = False,
    temp_parent: str | None = None,
    login: Login,
):
    """The git environment and leading git options for a call to *remote*:
    token-carrying only when the
    destination is not local. A local or file:// push runs the destination
    repository's hooks with this process's environment, so a credentialed
    environment (GIT_ASKPASS and the token file it reads) must never reach one;
    a local transport needs no credential. *push* selects the push or the fetch
    destination set. A set mixing local and network destinations raises
    DestinationDeniedError. A token-carrying call answers logins for the
    approved addresses of *remote*, and *login* records what it declined."""
    carried = (
        None
        if destinations_are_local(remote, push=push, git_cwd=git_cwd, temp_parent=temp_parent)
        else token
    )
    addresses = (
        ()
        if carried is None
        else approved_urls(remote, push=push, git_cwd=git_cwd, temp_parent=temp_parent)
    )
    with _credentialed_git_env(
        carried,
        force_trace=force_trace,
        temp_parent=temp_parent,
        addresses=addresses,
        login=login,
    ) as env:
        options = list(_HERMETIC_ARGV_PREFIX)
        if carried is not None:
            options += checkout_proxy_arguments(env, git_cwd, remote, addresses, login)
        yield env, options


@contextlib.contextmanager
def _credentialed_git_env(
    token: str | None,
    *,
    force_trace: bool = False,
    temp_parent: str | None = None,
    addresses: Sequence[str] = (),
    login: Login | None = None,
):
    """Construct the isolated, token-injected, HERMETIC environment every
    credentialed git subprocess in this module runs under, and yield it.

    *token* None builds the same hermetic environment with NO credential: no
    token file, no GIT_ASKPASS (see `_destination_git_env`).

    The environment is `push.git_hermeticity.isolated_git_env`'s, the one the
    config check and the destination guard run in, except that XDG_CONFIG_HOME
    stays the caller's; this adds only what belongs to the call. The token file,
    the script and its note lie in a directory of their own, not beside HOME.

    With a token, only logins for *addresses* are answered, a proxy variable
    that has a user name and no password gets an empty one, and *login* (when
    given) records both.

    *force_trace* (lr-68039e): set True to enable GIT_TRACE the SAME way the
    CLAGENTIC_LOADOUT_PUSH_GIT_TRACE env var already does below --
    programmatically, for `git_push_with_token`'s `verbose` parameter (the
    passthrough `push.verb`'s discoverable --verbose/--trace flag turns on).
    Not a second trace mechanism: both this parameter and the env var set
    the identical `env["GIT_TRACE"] = "1"` this function already applies.

    SHARED PRIMITIVE: `git_push_with_token`, `git_fetch_with_token` and
    `git_ls_remote_with_token` build their subprocess call on this one
    construction, so a further credentialed git call reuses it. The checkout's
    own config is read by git whatever the environment says; the hazard check
    that runs before this context is entered covers it.

    Both directories are removed when the context exits, regardless of what the
    caller did inside it. They are created under *temp_parent* (None: the
    temporary directory).
    """
    login = login or Login()
    with isolated_git_env(temp_parent, keep_xdg_config_home=True) as env:
        tmp_dir = tempfile.mkdtemp(prefix="loadout_push_", dir=temp_parent)
        try:
            if token is not None:
                token_file = os.path.join(tmp_dir, "tok")
                askpass_file = os.path.join(tmp_dir, "askpass.sh")

                with open(token_file, "w") as f:
                    f.write(token)
                os.chmod(token_file, 0o600)

                note_file = os.path.join(tmp_dir, "declined")
                with open(askpass_file, "w") as f:
                    f.write(make_askpass_script(token_file, addresses, note_file))
                os.chmod(askpass_file, 0o700)
                login.watch(Path(note_file))

                env["GIT_ASKPASS"] = askpass_file
                if empty_proxy_passwords(env):
                    login.emptied_proxy_password = True

            # Opt-in diagnostic verbosity passthrough: when the caller sets
            # CLAGENTIC_LOADOUT_PUSH_GIT_TRACE, git's own packet/hook/transport
            # trace is folded into this subprocess's stderr, making the
            # local-hook-vs-transport-vs-remote phase distinguishable at the
            # source. GIT_TRACE writes to stderr by default (no value needed);
            # setting it to "1" is git's own documented on-switch.
            if force_trace or os.environ.get(_GIT_TRACE_ENV_VAR, "").strip().lower() in (
                "1",
                "true",
                "yes",
            ):
                env["GIT_TRACE"] = "1"

            yield env
        finally:
            if token is not None:
                login.keep()
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _private_route(
    remote: str,
    *,
    push: bool,
    action: str,
    git_cwd: Path | None,
    temp_parent: str | None,
    runs_steps: bool = True,
) -> tuple[private_repo.Settings | None, tuple[str, ...], private_repo.PartialClone | None]:
    """(settings, approved URLs, partial clone) when this call uses a private
    repository; (None, (), None) when the setting is off; (None, local URLs,
    None) when it is on and the approved destinations are local, which run as
    without the setting. What the checkout cannot be served with is refused
    here, before anything is sent."""
    settings = private_repo.load_settings()
    if not settings.enabled:
        return None, (), None
    urls = approved_urls(remote, push=push, git_cwd=git_cwd, temp_parent=temp_parent)
    if all(is_local_destination(url) for url in urls):
        private_repo.announce(action, private=False)
        return None, urls, None
    private_repo.require_supported_git(git_cwd)
    private_repo.announce(action, private=True)
    env_for = _env_factory(temp_parent=temp_parent)
    checkout = private_repo.Checkout(git_cwd, env_for)
    checkout.note_transport_settings()
    # Refuses a hook of the config that cannot be switched off. A read runs no
    # step that a hook could run in, and follows a push that has succeeded.
    if runs_steps:
        checkout.config_hooks_off()
    fetch_urls = urls
    if push:
        fetch_urls = approved_urls(remote, push=False, git_cwd=git_cwd, temp_parent=temp_parent)
    partial = private_repo.read_partial_clone(
        git_cwd, env_for, remote, fetch_urls, temp_parent=temp_parent
    )
    return settings, urls, partial


def _env_factory(
    *,
    temp_parent: str | None,
    force_trace: bool = False,
    addresses: Sequence[str] = (),
    login: Login | None = None,
):
    """Builds the environment of one git command of the private path. A command
    given the token answers logins for *addresses*."""
    return lambda token: _credentialed_git_env(
        token,
        force_trace=force_trace,
        temp_parent=temp_parent,
        addresses=addresses,
        login=login,
    )


def _push_one_address(
    open_repo,
    checkout: private_repo.Checkout,
    env_for,
    remote: str,
    url: str,
    branch: str,
    tip: str | None,
    token: str,
    *,
    dry_run: bool,
    verbose: bool,
) -> tuple[subprocess.CompletedProcess, bool, str]:
    """Read the remote's current commit, run the pre-push hooks, push. Returns the
    outcome as `git push` prints it (the hooks' output before the push's),
    whether the push itself ran (False with exit 1 when a hook refused), and the
    outcome's stderr without what --verbose and GIT_TRACE add to it: from git's
    lines and, apart from them, from the hooks'."""
    hook = None
    if tip is not None:
        with open_repo() as repo, env_for(token) as env:
            listing = repo.ls_remote(env, url, branch)
        # 2: the remote has no such branch, which is not a failure.
        if listing.returncode not in (0, 2):
            return listing, False, _without_verbose_lines(listing.stderr)
        remote_oid = next(
            (
                line.split("\t")[0]
                for line in listing.stdout.splitlines()
                if line.endswith(f"\trefs/heads/{branch}")
            ),
            None,
        )
        hook = checkout.run_pre_push_hook(remote, url, branch, tip, remote_oid)
        if hook is not None and hook.returncode != 0:
            # What `git push` itself ends with when its hook refuses.
            summary = f"\n{_PUSH_FAILURE_SUMMARY_MARKER} to '{url}'\n"
            refused = subprocess.CompletedProcess(hook.args, 1, hook.stdout, hook.stderr + summary)
            return refused, False, private_repo.split_trace(hook.stderr)[1] + summary
    # Each push address gets its own private repository, prepared right before its push.
    with open_repo() as repo:
        if tip is not None:
            repo.set_branch(branch, tip)
        with env_for(token) as env:
            pushed = repo.push(env, url, branch, dry_run=dry_run, verbose=verbose)
    said = _without_verbose_lines(pushed.stderr)
    if hook is not None:
        said = private_repo.split_trace(hook.stderr)[1] + said
        pushed = subprocess.CompletedProcess(
            pushed.args, pushed.returncode, hook.stdout + pushed.stdout, hook.stderr + pushed.stderr
        )
    return pushed, True, said


def _push_from_private_repo(
    settings: private_repo.Settings,
    urls: tuple[str, ...],
    remote: str,
    branch: str,
    token: str,
    git_cwd: Path | None,
    *,
    dry_run: bool,
    verbose: bool,
    temp_parent: str | None,
    login: Login,
    partial: private_repo.PartialClone | None,
) -> tuple[subprocess.CompletedProcess, subprocess.CompletedProcess, subprocess.CompletedProcess, bool]:
    """One push per approved URL, as git does. Returns the outcome shaped like
    the single `git push` it stands for (the output of every address in order,
    and the exit code of the failure); the same without what --verbose adds; of
    that, what belongs to the failure whose exit code is reported; and whether
    that failure is a pre-push hook's refusal.

    Raises GitPushError when a later address cannot be prepared after an earlier
    one was already pushed to: that is a failed push, not a refusal."""
    env_for = _env_factory(
        temp_parent=temp_parent, force_trace=verbose, addresses=urls, login=login
    )
    checkout = private_repo.Checkout(git_cwd, env_for, temp_parent=temp_parent)

    def open_repo():
        return private_repo.open_private_repository(
            git_cwd, settings, env_for, temp_parent=temp_parent, partial=partial
        )

    tip = checkout.branch_tip(branch)
    outcomes = []
    sent = False
    told: list[str] = []
    refusals: list[bool] = []
    for url in urls:
        try:
            outcome, pushed, lines = _push_one_address(
                open_repo, checkout, env_for, remote, url, branch, tip, token,
                dry_run=dry_run, verbose=verbose,
            )
        except (RepoLocalConfigHazardError, OSError) as exc:
            if not sent:
                raise
            cause = getattr(exc, "cause", type(exc).__name__)
            raise GitPushError(
                f"git push failed (exit 1, {SUB_CAUSE_UNKNOWN}): a push to an earlier push "
                f"address of the remote had already run, and a later one could not be "
                f"prepared, so nothing was sent to it. {cause}",
                exit_code=1,
                sub_cause=SUB_CAUSE_UNKNOWN,
                raw_stderr="",
                reject_reason=None,
                remote_lines=(),
                local_hook_lines=(),
                reached_transport=True,
                remote=remote,
                refspec=f"{branch}:{branch}",
                known_secrets=(token,),
            ) from exc
        sent = sent or (pushed and not dry_run)
        if (
            pushed
            and outcome.returncode == 0
            and tip is not None
            and (dry_run or checkout.record_pushed(remote, branch, tip))
        ):
            # `push --set-upstream` says so on stdout, which the failure report
            # reads; the remote is not named here.
            said = "would set up" if dry_run else "set up"
            outcome = subprocess.CompletedProcess(
                outcome.args,
                outcome.returncode,
                f"{outcome.stdout}branch '{branch}' {said} to track its tracking remote.\n",
                outcome.stderr,
            )
        outcomes.append(outcome)
        told.append(lines)
        refusals.append(not pushed and outcome.returncode == 1)
        # git goes on after a rejected ref or a refusing hook (exit 1) and ends
        # at a fatal error.
        if outcome.returncode not in (0, 1):
            break

    every = range(len(outcomes))
    reported = next((i for i in reversed(every) if outcomes[i].returncode != 0), every[-1])
    last = outcomes[reported]
    hook_refused = refusals[reported]
    # A hook's refusal is told by its own output; another failure is told by
    # everything but the refusals at other addresses.
    own = [reported] if hook_refused else [i for i in every if not refusals[i]]

    def joined(indexes, stderr: list[str]) -> subprocess.CompletedProcess:
        return private_repo.without_proxy_secrets(
            subprocess.CompletedProcess(
                last.args,
                last.returncode,
                "".join(outcomes[i].stdout for i in indexes),
                "".join(stderr[i] for i in indexes),
            ),
            settings,
        )

    return (
        joined(every, [o.stderr for o in outcomes]),
        joined(every, told),
        joined(own, told),
        hook_refused,
    )


def _hermeticity_preflight(action: str, git_cwd: Path | None, temp_parent: str | None) -> None:
    """Fail-closed pre-flight shared by push, fetch and ls-remote: the
    resolved git version must meet the enforced minimum, and the config the
    checkout pulls in must be readable and carry no unsuppressable hazard.
    *action* is the verb phrase folded into the refusal message ("push 'b' to
    the tracking remote"). It must never name the remote: that value can be a
    URL carrying a credential, or a name written as `<secret>@host/path`.
    """
    check_git_version(git_cwd=git_cwd)
    places: list[str] = []
    if check_repo_local_config_hazards(git_cwd, temp_parent=temp_parent, places=places):
        raise RepoLocalConfigHazardError(
            f"refusing to {action}: the checkout's git config carries a hermeticity "
            f"hazard this package cannot neutralize via environment isolation alone -- "
            f"{', '.join(sorted(set(places)))}. The entry can stand in .git/config, in "
            f"a file it includes or in the worktree's own config; git reads each of them and there is no "
            f"environment variable that suppresses it. Remove the offending entry "
            f"(credential.*, http.extraheader, http.*.extraheader, includeIf.*, or "
            f"url.*.insteadOf/pushInsteadOf) before retrying -- this check fails closed "
            f"with no override."
        )


class GitFetchError(Exception):
    """Raised when the underlying `git fetch` subprocess (via
    `git_fetch_with_token`) exits non-zero. Carries the ALREADY-REDACTED
    stderr (see `push.push_redaction.redact_push_secrets`, applied here
    with the same `known_secrets=(token,)` the push path uses) — a caller
    (push.verb's pre-reauthor fetch) folds `str(exc)` directly into a
    printed warning with no further redaction step required."""


def git_fetch_with_token(
    remote: str,
    branch: str,
    token: str | None,
    git_cwd: Path | None = None,
    *,
    temp_parent: str | None = None,
) -> None:
    """Fetch *branch* from *remote* using *token* for authentication (None:
    the same hermetic fetch with no credential at all), via
    the SAME credentialed environment `git_push_with_token` uses (see
    `_credentialed_git_env`) — never an ambient credential.

    lr-f57f13 (pre-merge security review finding, fixed here): this exists
    because `push.verb` needs to refresh the remote-tracking ref before
    re-authoring commits, and the first shipped version of that refresh ran a bare
    `subprocess.run(["git", "fetch", ...])` with no credential envelope at
    all — authenticating via whatever ambient credential helper happened to
    be configured for the remote, entirely outside the minted-token path
    this module exists to enforce.

    Raises GitFetchError (never includes the token value; stderr is
    redacted via `push.push_redaction.redact_push_secrets` before it is
    ever attached to the exception) on any non-zero `git fetch` exit.

    HERMETICITY PRE-FLIGHT (lr-a868d2): before any subprocess spawns, this
    checks the resolved git version (GitVersionTooOldError if below
    `push.git_hermeticity.MIN_GIT_VERSION`) and the config the checkout
    pulls in for the unsuppressable hazards (RepoLocalConfigHazardError
    if any is found, or if it cannot be read) — see `push.git_hermeticity`'s
    own module docstring for why environment isolation alone cannot cover it. Both
    checks fail closed; neither is optional or configurable, matching the
    operator constraint this fix is built against (ambient credentials may
    always exist and must never be allowed to silently win).
    """
    _hermeticity_preflight(f"fetch {branch!r} from the tracking remote", git_cwd, temp_parent)
    settings, urls, partial = _private_route(
        remote, push=False, action="the fetch", git_cwd=git_cwd, temp_parent=temp_parent
    )
    login = Login()
    if settings is None:
        with _destination_git_env(
            remote,
            None if urls else token,
            push=False,
            git_cwd=git_cwd,
            temp_parent=temp_parent,
            login=login,
        ) as (env, options):
            result = subprocess.run(
                ["git", *options, "fetch", "--", remote, branch],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(git_cwd) if git_cwd is not None else None,
            )
    else:
        env_for = _env_factory(temp_parent=temp_parent, addresses=urls, login=login)
        with private_repo.open_private_repository(
            git_cwd, settings, env_for, temp_parent=temp_parent, partial=partial
        ) as repo:
            with env_for(token) as env:
                result = repo.fetch(env, urls[0], branch)
            if result.returncode == 0:
                checkout = private_repo.Checkout(git_cwd, env_for, temp_parent=temp_parent)
                result = checkout.transfer(
                    remote, branch, repo.path, carry_objects=partial is not None
                )
    if result.returncode != 0:
        # git's fetch diagnostics quote the remote URL, which regex redaction
        # cannot be trusted to mask in every form (a path or query credential);
        # the remote and git's text are withheld rather than filtered.
        explanation = login.explanation(result.stderr)
        raise GitFetchError(
            f"git fetch of {branch!r} from the tracking remote exited "
            f"{result.returncode}; git's output is withheld because it can "
            f"quote the remote URL"
            + (f". {explanation}" if explanation else "")
        )


class LsRemoteResult(subprocess.CompletedProcess):
    """The outcome of `git_ls_remote_with_token`. `explanation` is fixed text
    saying which login a failed read lacked, or ""."""

    explanation = ""


def git_ls_remote_with_token(
    remote: str,
    ref: str | None,
    token: str | None,
    git_cwd: Path | None = None,
    *,
    temp_parent: str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """Run `git ls-remote --exit-code <remote> refs/heads/<ref>` through the
    SAME credentialed, hermetic envelope the push itself used, and return the
    completed process unexamined (stdout and stderr both redacted of *token*).
    *ref* None lists every ref and what HEAD names; *token* None sends no
    credential. With *timeout*, a call that runs longer is ended and raises
    subprocess.TimeoutExpired (not applied on the private-repository path).

    The post-push readback needs this: an ls-remote under the caller's
    ambient credentials fails against any remote the ambient identity cannot
    read, which made a push that had landed look unconfirmed. Same
    hermeticity pre-flight as push and fetch, same fail-closed errors.
    """
    wanted = "every ref" if ref is None else repr(ref)
    _hermeticity_preflight(f"read back {wanted} from the tracking remote", git_cwd, temp_parent)
    settings, urls, partial = _private_route(
        remote,
        push=False,
        action="the remote read",
        git_cwd=git_cwd,
        temp_parent=temp_parent,
        runs_steps=False,
    )
    login = Login()
    if settings is None:
        with _destination_git_env(
            remote,
            None if urls else token,
            push=False,
            git_cwd=git_cwd,
            temp_parent=temp_parent,
            login=login,
        ) as (env, options):
            argv = ["git", *options, *private_repo.ls_remote_arguments(remote, ref)]
            if ref is None:
                # A full listing belongs to *remote* alone: an inherited GIT_DIR
                # would put another repository's config in force.
                env = {k: v for k, v in env.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
            cwd = str(git_cwd) if git_cwd is not None else None
            if timeout is None:
                result = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=cwd)
            else:
                result = run_to_completion(argv, timeout=timeout, env=env, cwd=cwd)
    else:
        env_for = _env_factory(temp_parent=temp_parent, addresses=urls, login=login)
        with private_repo.open_private_repository(
            git_cwd, settings, env_for, temp_parent=temp_parent, partial=partial
        ) as repo:
            with env_for(token) as env:
                result = repo.ls_remote(env, urls[0], ref)
        result = private_repo.without_proxy_secrets(result, settings, mask_stdout=False)
    read = LsRemoteResult(
        result.args,
        result.returncode,
        stdout=redact_push_secrets(result.stdout, known_secrets=(token,) if token else ()),
        stderr=redact_push_secrets(result.stderr, known_secrets=(token,) if token else ()),
    )
    if result.returncode != 0:
        read.explanation = login.explanation(result.stderr)
    return read


#: Shapes of git's OWN push output lines. A pre-push hook writes to the same
#: streams and can echo the remote it is handed, whole or in pieces, which no
#: filter can mask reliably; hook output is therefore never kept, and only a
#: line that has one of these shapes is. A "remote: " sideband line is kept: its
#: locations are replaced like any other. Known limit: a hook line that mimics
#: one of these shapes exactly and carries a lone piece of the remote is kept.
_GIT_OWN_LINE_RE = re.compile(
    r"^(?:"
    r"To \S"
    r"|\s*[ +\-*!=]\s*\[[^\]]+\]\s"
    r"|\s*[ +\-*!=]\s+[0-9a-f]+\.\.\.?[0-9a-f]+\s"
    r"|(?:error|fatal|hint|warning): "
    r"|remote:(?: |\Z)"
    r"|Everything up-to-date\Z"
    r"|[Bb]ranch '"
    rf"|{private_repo.TRACE_LINE}"
    r")"
)

#: Lines that `git push -v` and GIT_TRACE add to a push's stderr.
_VERBOSE_LINE_RE = re.compile(rf"(?:{private_repo.TRACE_LINE}|Pushing to |POST git-)")


def _without_verbose_lines(stderr: str) -> str:
    """*stderr* of git's own push without what --verbose adds to it."""
    return "".join(
        line for line in stderr.splitlines(keepends=True) if not _VERBOSE_LINE_RE.match(line)
    )

#: What a "To <location>" line must reduce to once the remote locations are
#: replaced; any other text after "To " is not a location git printed.
_REPLACED_LOCATION_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://[^\s/]*/)?\[REDACTED\]/?\Z")


def _git_own_lines(stderr: str, locations: tuple[str, ...]) -> list[str]:
    """git's own lines of a push's stderr, each with every remote location
    replaced. Hook output, which cannot be told apart from git's text in
    general, is left out."""
    kept: list[str] = []
    for raw_line in stderr.splitlines():
        if not _GIT_OWN_LINE_RE.match(raw_line):
            continue
        line = redact_remote_locations(raw_line, locations)
        if line.startswith("To ") and not _REPLACED_LOCATION_RE.match(line[3:].strip()):
            continue
        kept.append(line)
    return kept


def _redacted_transcript(
    result: subprocess.CompletedProcess, token: str, locations: tuple[str, ...]
) -> str:
    """The dry-run transcript: git's own push lines, with every remote location
    replaced and the token masked. Pre-push hook output is withheld whole (its
    text can quote the remote location in a form no pattern recognises), so
    stdout, which git never writes on a push, is not part of it. The one place
    git's push output is formatted into text, reached only from the opt-in
    --dry-run path."""
    own_lines = "\n".join(_git_own_lines(result.stderr, locations))
    return redact_push_secrets(
        f"[dry-run exit={result.returncode}] git output (pre-push hook output withheld): {own_lines}",
        known_secrets=(token,),
    )


def git_push_with_token(
    remote: str,
    branch: str,
    token: str,
    git_cwd: Path | None = None,
    *,
    platform: str | None = None,
    other_platform_label: str | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    temp_parent: str | None = None,
) -> str | None:
    """Push *branch* to *remote* using *token* for authentication, via
    GIT_ASKPASS (never the remote URL, never git config, never argv) — see
    `_credentialed_git_env` for the shared environment-construction
    primitive this and `git_fetch_with_token` both build on.

    *platform* / *other_platform_label*: when supplied, an auth-shaped
    rejection (see _AUTH_MISMATCH_MARKERS) is annotated with a
    platform-mismatch hint naming *other_platform_label* as the likely
    actual target — both are caller-supplied labels (e.g. 'forgejo'/
    'github'), never a value this module invents. Omit either to skip the
    hint.

    This function NEVER forces: the argv carries neither `--force` nor
    `--force-with-lease`, so a branch that is not a fast-forward of the
    remote's copy is rejected by git itself and reported with
    NON_FAST_FORWARD_HINT.

    *dry_run* (lr-68039e): pass True to append `--dry-run` to the SAME argv
    this function always builds, through the SAME call site and hermeticity
    pre-flight a real push runs (module docstring, "--DRY-RUN, THE SAME
    CALL SITE") -- no ref is updated on the remote. This function then
    RETURNS the full (redacted) transcript as a string, printing it to
    stderr as well, instead of returning None -- a dry-run's only purpose
    is to surface the transcript, including any `remote: `-prefixed
    sideband, on the caller's own identity, regardless of whether git's own
    dry-run exit code is 0 or non-zero. A non-zero dry-run exit still
    raises GitPushError exactly like a real push would (proving what a real
    push would do), but the transcript is ALSO printed before that raise so
    a caller reading only stderr (not catching the exception) still sees it.

    *verbose* (lr-68039e): pass True to enable the SAME opt-in GIT_TRACE
    passthrough the CLAGENTIC_LOADOUT_PUSH_GIT_TRACE env var already
    provides (see _GIT_TRACE_ENV_VAR) -- programmatically, so `push.verb`'s
    --verbose/--trace flag needs no second trace mechanism -- plus `-v` on
    the git push argv itself for git's own verbose-porcelain output. Redacted
    exactly like every other field this module produces (see
    push.push_redaction) before it can ever reach a raised message or
    stdout/stderr.

    Raises GitPushError (never includes the token value) on any non-zero
    `git push` exit. `GitPushError.__init__` redacts every field
    structurally (see push.errors.GitPushError) — this function passes
    *known_secrets=(token,)* through rather than pre-redacting each
    argument itself.

    HERMETICITY PRE-FLIGHT (lr-a868d2): before any subprocess spawns, this
    checks the resolved git version (GitVersionTooOldError if below
    `push.git_hermeticity.MIN_GIT_VERSION`) and the config the checkout
    pulls in for the unsuppressable hazards (RepoLocalConfigHazardError
    if any is found, or if it cannot be read) — see `push.git_hermeticity`'s
    own module docstring for why environment isolation alone cannot cover it. Both
    checks fail closed; neither is optional or configurable, matching the
    operator constraint this fix is built against (ambient credentials may
    always exist and must never be allowed to silently win). *dry_run* runs
    the IDENTICAL pre-flight -- a dry-run that skipped it would report
    success where a real push would refuse, a misleading affordance worse
    than none (module docstring).
    """
    _hermeticity_preflight(f"push {branch!r} to the tracking remote", git_cwd, temp_parent)
    settings, urls, partial = _private_route(
        remote, push=True, action="the push", git_cwd=git_cwd, temp_parent=temp_parent
    )

    def _locations() -> tuple[str, ...]:
        # The private path masks what it pushed to, not what the config says now.
        if settings is not None:
            return urls
        return push_locations(remote, git_cwd=git_cwd, temp_parent=temp_parent)

    login = Login()
    if settings is None:
        environment = _destination_git_env(
            remote,
            None if urls else token,
            push=True,
            git_cwd=git_cwd,
            force_trace=verbose,
            temp_parent=temp_parent,
            login=login,
        )
    else:
        environment = contextlib.nullcontext((None, []))
    hook_refused = False
    with environment as (env, options):
        refspec = f"{branch}:{branch}"
        if settings is not None:
            result, said, cause, hook_refused = _push_from_private_repo(
                settings,
                urls,
                remote,
                branch,
                token,
                git_cwd,
                dry_run=dry_run,
                verbose=verbose,
                temp_parent=temp_parent,
                login=login,
                partial=partial,
            )
        else:
            push_cmd = ["git", *options, "push", "--set-upstream"]
            if dry_run:
                push_cmd.append("--dry-run")
            if verbose:
                push_cmd.append("-v")
            push_cmd += ["--", remote, refspec]

            result = subprocess.run(
                push_cmd,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(git_cwd) if git_cwd is not None else None,
            )
            said = cause = result

        if dry_run:
            # DRY-RUN TRANSCRIPT (lr-68039e): surfaced UNCONDITIONALLY,
            # regardless of exit code -- a dry-run's sole purpose is
            # exposing the full transcript (including any "remote: "
            # sideband) on the caller's own identity, whether or not git
            # itself would have accepted the push. Redacted through the
            # SAME choke point every other field in this module uses
            # (push.push_redaction), never a second implementation.
            dry_run_transcript = _redacted_transcript(result, token, _locations())
            print(f"push: --dry-run transcript -- {dry_run_transcript}", file=sys.stderr)

        if result.returncode != 0:
            # Classification runs against the RAW stderr (and, for local-hook
            # detection, RAW stdout -- lr-91bac6 comment #2, case (d): a
            # local pre-push hook's diagnostic can land on either stream,
            # and git does not fold hook stdout into its own stderr): a
            # redacted-token substring could otherwise mask a substring a
            # classifier or extractor keys on. GitPushError.__init__ (not
            # this function) is what redacts every field before it is ever
            # stored on the raised object -- see that class's own docstring.
            sub_cause = _classify_push_failure(cause.stderr, cause.stdout)
            explanation = login.explanation(result.stderr)
            # A declined login hides nothing of a pre-push hook that git runs.
            # Without one, the lines ahead of git's summary are git's own.
            hidden = login.declined and not private_repo.Checkout(
                git_cwd, _env_factory(temp_parent=temp_parent)
            ).has_pre_push_hook()
            if hidden and sub_cause == SUB_CAUSE_LOCAL_HOOK_REJECTED:
                sub_cause = SUB_CAUSE_UNKNOWN
            # Known on the private path, where the hooks are a step of their own:
            # one refused, though it printed nothing to tell by.
            if hook_refused and sub_cause == SUB_CAUSE_UNKNOWN:
                sub_cause = SUB_CAUSE_LOCAL_HOOK_REJECTED

            # A 403 means the host accepted the credential's authentication,
            # so a wrong-platform credential is excluded: no mismatch hint.
            mismatch_hint = ""
            if (
                platform
                and other_platform_label
                and sub_cause != SUB_CAUSE_PERMISSION_DENIED
                and any(marker in result.stderr.lower() for marker in _AUTH_MISMATCH_MARKERS)
            ):
                mismatch_hint = (
                    f" POSSIBLE PLATFORM MISMATCH: pushing to the tracking remote "
                    f"using {platform!r} credentials, but the auth rejection looks "
                    f"like the remote actually expects {other_platform_label!r} "
                    f"credentials (or vice versa). This is NOT necessarily a dead/"
                    f"expired credential. Verify the tracking remote's host with "
                    f"'git remote get-url <remote>' and re-run with the matching "
                    f"platform if the host doesn't match."
                )

            # A server's "remote: " lines and a local hook's lines are free text
            # that can echo a remote location a credential rides in (a hook is
            # handed the remote URL as an argument; a server can repeat the path
            # it received). They are shown, with every remote location replaced
            # whole -- the same rule as the dry-run transcript -- at this one
            # site: the message, the structured fields and the verb's failure
            # envelope all carry these masked copies. GitPushError then masks
            # the token. Known limit: a hook line that echoes a lone piece of a
            # credential-bearing location (not the whole location) is shown.
            locations = _locations()

            def _mask(text: str) -> str:
                return redact_remote_locations(text, locations)

            reject_reason = _parse_reject_reason(result.stderr)
            if reject_reason is not None:
                reject_reason = _mask(reject_reason)
            masked_remote_lines = tuple(_mask(line) for line in _extract_remote_lines(result.stderr))
            masked_local_hook_lines = tuple(
                _mask(line)
                for line in (
                    [] if hidden else _extract_local_hook_lines(said.stderr, said.stdout)
                )
            )
            reached_transport = _has_to_line(result.stderr)

            shown_lines_note = ""
            if masked_remote_lines:
                shown_lines_note += f" remote output: {' | '.join(masked_remote_lines)}."
            if masked_local_hook_lines:
                shown_lines_note += f" local pre-push hook output: {' | '.join(masked_local_hook_lines)}."

            # REPORTING RESOLVED FACTS, NOT GUESSES (module docstring;
            # CLAUDE.md hard rule 4): every field here is something this
            # call OBSERVED -- exit code, byte count, the parsed reason (or
            # its absence), whether transport was reached, the resolved
            # refspec. The remote is
            # deliberately not among them: it can be a URL carrying a
            # credential. Never a
            # narrative claim about why a signal is absent. stderr_bytes is
            # measured on the RAW stderr length -- a byte count is not
            # secret-shaped and redaction can only shrink or replace
            # substrings, never usefully change what this count means
            # diagnostically.
            reason_note = f" reject-reason={reject_reason!r}" if reject_reason else " reject-reason=none"
            facts_note = (
                f" [exit={result.returncode} stderr_bytes={len(result.stderr)}"
                f" reached_transport={reached_transport}"
                f" refspec={refspec!r}{reason_note}]"
            )
            remedy_note = ""
            if hook_refused:
                remedy_note = (
                    f" A pre-push hook refused the push. To push once without the fixed git "
                    f"environment, set {private_repo.ENABLE_ENV_VAR}=0."
                )
            elif sub_cause == SUB_CAUSE_NON_FAST_FORWARD:
                remedy_note = f" {NON_FAST_FORWARD_HINT}"
            elif sub_cause == SUB_CAUSE_PERMISSION_DENIED:
                remedy_note = f" {PERMISSION_DENIED_HINT}"

            # git's own push diagnostics ("To <url>", "fatal: unable to access
            # '<url>'", "failed to push some refs to '<url>'") quote the remote URL,
            # so they are withheld from the message rather than regex-filtered.
            message = (
                f"git push failed (exit {result.returncode}, {sub_cause}); git's own "
                f"output is withheld because it can quote the remote URL."
                f"{' ' + explanation if explanation else ''}"
                f"{shown_lines_note}{mismatch_hint}{remedy_note}{facts_note}"
            )

            raise GitPushError(
                message,
                exit_code=result.returncode,
                sub_cause=sub_cause,
                raw_stderr=result.stderr,
                reject_reason=reject_reason,
                remote_lines=masked_remote_lines,
                local_hook_lines=masked_local_hook_lines,
                reached_transport=reached_transport,
                remote=remote,
                refspec=refspec,
                known_secrets=(token,),
            )

        if dry_run:
            # SUCCESSFUL dry-run: return the same redacted transcript this
            # function already printed above, so a caller that wants the
            # text programmatically (not just on stderr) has it -- never a
            # bare None a real push's own success path still returns.
            return dry_run_transcript
    return None


__all__ = [
    "GitFetchError",
    "GitVersionTooOldError",
    "RepoLocalConfigHazardError",
    "git_fetch_with_token",
    "git_ls_remote_with_token",
    "git_push_with_token",
    "make_askpass_script",
]
