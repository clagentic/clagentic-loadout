# Verbs

This describes the CLI verbs that are actually landed on `main` today. `clagentic:
loadout` is **pre-release** (no tag, no packaged installer yet) — every verb below is
invoked from a source checkout via its `project.scripts` console-script name (see
`pyproject.toml`); see "Live-cast cut-over" below for which verbs are already gating real
deployments vs. still pending cut-over.

## Landed verbs

### `loadout-git-host-api` — authenticated Forgejo REST call

`clagentic_loadout.transport.git_host_api`. Makes one authenticated call
against a Forgejo instance's REST API. `--body-stdin` or `--body-env` is
the body path for every write method (POST/PATCH/PUT/DELETE) — exactly one
is required; no `--body-file` staging, no second free-form content source.
A comment POST requires `--verify-comment` +
`--pr-sha`: a mandatory post-and-verify readback (resolve the caller's own
login, re-fetch the comment thread, confirm a freshly-created comment
matching login + body exists) before the call is considered to have
succeeded. Token is always resolved through the credential-provider seam
(see "Credentials" below) — never read from an inherited environment
variable. Base URL resolution (the `--git-host-base-url` flag, its env
vars, and the config-file tier) is the runtime contract documented in
[docs/integration.md](integration.md). Credentialed requests go to the
configured git host: see
[that section](integration.md#credentialed-requests-go-to-the-configured-git-host)
for the accepted set, the refusal and each verb's exit code. Credentialed GitHub
requests use `https`: an `http` GitHub address is refused before a token is
minted (exit 20). The resolved base can be restricted
to a configured allowlist via `--allowed-host`/`CLAGENTIC_LOADOUT_READ_ALLOWED_HOSTS`
(permissive by default) — see integration.md's "Host restriction
(git-host-api read verb)" section for the full contract and the reasoning
behind the default posture. **`--allowed-host`/the env var are BOTH
caller-settable in the same invocation that also sets `--git-host-base-url`
and therefore do NOT protect against that same caller** — only the
operator-controlled `read_host_guard.allowed_hosts` key in the user-level
`~/.config/clagentic/loadout/config.yaml` can WIDEN the effective allowlist;
once set, the flag/env var can only narrow it. See integration.md's "Host
restriction (git-host-api read verb)" section for the full precedence and
the security rationale.

**Exit `18` — cross-platform URL-shape mistake:** the platform is taken from
the PATH host alone: a full `https://api.github.com/repos/...` URL is GitHub,
a bare `/api/v1/repos/...` path is Forgejo on the resolved base.
`--git-host-base-url` sets a Forgejo base only and never selects GitHub. A
bare `/repos/<owner>/<repo>/...` path (no host, no `/api/v1`) is routed as
Forgejo and exits `18`, and the message names both working forms: the full
GitHub URL `https://api.github.com/repos/<owner>/<repo>/...` for a GitHub
repo, and `<resolved base>/api/v1/repos/<owner>/<repo>/...` for Forgejo.
When the resolved base host is itself a GitHub host, no `/api/v1` form is
suggested on it; the message names the full GitHub URL only.

**GET redirects — one hop, no credential:** a `GET` whose response is a
301, 302, 303, 307 or 308 follows exactly one redirect, and only to an
`https` `Location`. The hop is a new request built from the `Location`
alone: it carries no `Authorization` header, no cookie and none of the first
request's headers, and it goes through the same no-redirect opener, so a
second redirect is refused. The target's status and body are returned as a
direct `GET`'s would be, and a non-JSON body is printed verbatim. A
non-`https`, missing or unparsable `Location`, or a second redirect, exits
`10` with the reason on stderr. The `Location` and its query string are never
printed, because a pre-signed URL carries a signature. A `POST`, `PATCH`,
`PUT` or `DELETE` that receives any redirect is refused (exit `10`) with no
second request. Example, reading a GitHub Actions job log (the logs endpoint
answers `302` to pre-signed storage):

```
loadout-git-host-api --caller <role> GET https://api.github.com/repos/<owner>/<repo>/actions/jobs/<job-id>/logs
```

**Read retry — a transient server failure on a read is retried:** every
git-host REST call that goes through `transport.github_client` or
`transport.git_host_api` (review, merge, push readback, this verb) retries a
`GET` or `HEAD` that fails with HTTP `500`, `502`, `503` or `504`, a
connection reset, or a timeout with no response. The default is 3 retries,
waiting 1, 2 and 4 seconds. Each retry prints one stderr line naming the
method, the path without its query string, the failure and the attempt, for
example `retrying GET /api/v1/repos/o/r/pulls after HTTP 503 (attempt 2, retry
1 of 3, waiting 1s)`. After the last retry the result is the one a single
attempt would have given: the same status and raw body, or the same error
exit. A `POST`, `PATCH`, `PUT` or `DELETE` is never retried, so a merge call is
never repeated; a `3xx` is never retried and the redirect rules above are
unchanged; a refused connection or any other status is not retried.

The bound is a setting: the `CLAGENTIC_LOADOUT_HTTP_READ_RETRIES` environment
variable, else the `http_read_retries` key of the `read_host_guard` section in
the user-level `~/.config/clagentic/loadout/config.yaml`, else 3. `0` disables
the retry. A value that is not a non-negative integer is an error that names
the value and where it came from (the environment variable or the config key);
`loadout-git-host-api` exits `1` for it. A bound above 3 reuses the 4 second
wait.

**`--anonymous-fallback` — read a public GitHub repository outside the
credential provider's reach:** the GitHub read path mints a token scoped to the
target repository, and for a public repository outside the provider's
installation the mint is refused even though the API serves the content
without credentials. With the opt-in flag, a `GET` of an absolute GitHub API
URL whose mint fails is read anonymously instead: the request carries no
`Authorization` header and no credential of any kind, and stderr gets one line
saying the read is anonymous and why. A mint that succeeds is used exactly as
before. The flag is ignored for `POST`/`PATCH`/`PUT`/`DELETE`, for a Forgejo
target and with `--paginate`; those fail on a mint failure as without the
flag, and the failure message for a GitHub `GET` names the flag. If the
anonymous read also fails, exit `10` with the resolved host, the owner/repo,
the mint failure and the anonymous HTTP status. For an `http` GitHub address no
token is minted, because credentialed requests use `https`: with the flag, a
`GET` is read anonymously and stderr says why.

```
loadout-git-host-api --caller <role> --anonymous-fallback GET https://api.github.com/repos/<owner>/<repo>/contents/<path>
```

**`--paginate` — read every comment on a PR or issue:**
a bare `GET` of a comments listing returns only the host's first page; on
GitHub that is the oldest 30 comments, so the newest verdict on a long PR is
missed. `--paginate` reads the whole list through the same comment reader the
merge gate and review verbs use (`transport.comment_paging`) and prints it as
ONE JSON array on stdout (de-duplicated, ordered by comment id, so the last
element is the newest), exit 0.

```
loadout-git-host-api --caller <role> --paginate GET https://api.github.com/repos/<owner>/<repo>/issues/<n>/comments
loadout-git-host-api --caller <role> --paginate GET /api/v1/repos/<owner>/<repo>/issues/<n>/comments
```

- GitHub: pages are requested at 100 per page and the walk ends only on a
  proving signal (an empty page, or a `Link` header with no `rel="next"`).
  An earlier page that advertised a next page followed by a page with no
  `Link` header, a page that adds no new comment, or more than 100 pages all
  fail closed.
- Forgejo: the host returns the whole list in one response, so exactly one
  `GET` is made.
- Fail closed: if completeness cannot be proven (non-200 page, unparseable or
  non-list body, missing proving signal, page cap, network failure) the verb
  exits `22` with the reason on stderr and writes nothing to stdout, so a
  partial array is never mistaken for the whole thread.
- Usage error (exit `1`, before any request): `--paginate` with a method
  other than `GET`, or with a PATH that is not a `.../issues/<n>/comments`
  listing (no query string; `pulls/<n>/comments` review comments and
  single-comment URLs are not listings in this sense).
- Same credential model as any other read: `--caller` is bound to the
  attested identity and the token comes from the credential provider. Without
  `--paginate` the verb behaves exactly as before.

**`--body-env` — body-off-argv-and-pipe:**
see the dedicated section below (shared by `loadout-git-host-api` and
`loadout-review-post`) for the full mechanism and the harness-side staging
contract.

**`--expect-verdict-block <reviewer>` — the reviewer route:**
a reviewer role's merge-gate verdict is a fenced ` ```review-result``` `
block (`merge.verdict`, hard requirement — see `loadout-merge` below). A
shell-argv guard that forbids a backtick in any `--body-stdin` producer
argument cannot tell a markdown fence apart from command substitution — it
has to refuse both, which otherwise leaves a reviewer with no way to post
the fence except hand-authoring it through a shell producer. This flag
moves fence construction INTO the tool: `--body-stdin`'s JSON carries
`{"body": "<prose>", "review_status": "clean"|"blocking"}` — zero
backticks anywhere in the argv or the piped bytes — and this verb appends
the fence itself via `merge.verdict.build_verdict_block` (the same
function `loadout-merge`'s own re-parse uses, so the posting side and the
merge-gate side never author or accept two different fence shapes).
`head_sha` comes from `--pr-sha` (the same value `--verify-comment`'s
pre-check already confirmed against the PR's live head — never a second
SHA to keep in sync) and `pr_number` comes from the POST path itself, so
the fenced `pr_number` can never disagree with the PR actually posted to.
Requires `--body-stdin`, `--verify-comment`, and `--pr-sha`; after the
ordinary `--verify-comment` readback confirms the comment landed, the
verified comment's own body is re-parsed and checked field-for-field
against what was requested — a fence that landed truncated or mangled in
transit is caught here, not later as an opaque merge-gate refusal.
`--body-stdin`'s `'body'` field must NOT already contain a fenced
` ```review-result``` ` block — this verb constructs the one fence itself,
so a pre-embedded fence is refused (`EXIT_VERDICT_BLOCK_USAGE`, before any
network call) rather than silently landing a comment with two. See
"Multi-fence verdict bodies" under `loadout-merge` below for the full
defect this closes and the paired merge-gate consumer-side behavior.

**`--caller-tracking-id <id>` — the general body-transport route:**
the counterpart to `--expect-verdict-block` for any caller (not just a
reviewer) that wants to carry an opaque work-item tracking reference
alongside a comment body. Before this flag, a caller stamping a comment
with its own tracking id (e.g. a task id) had no shell-safe way to do it —
either a hand-authored fence (the same backtick-in-argv trap
`--expect-verdict-block` fixes) or staging a state note via a
`cat >> $TMPDIR/... << EOF` heredoc with a `$VAR`-substituted redirect
target, neither of which a static shell-argv guard can analyze (it fails
closed on both, producing false blocks and manual approval prompts). This
flag moves note construction INTO the tool
exactly like `--expect-verdict-block` moves fence construction in:
`transport.note_compose.build_composed_body` appends a fenced
` ```loadout-note``` ` block (a distinct fence-language tag from
`review-result`, carrying no merge-gate enforcement semantics) to the
`--body-stdin` `body` prose, entirely in-process. Requires a POST to
`issues/<pr>/comments` and `--verify-comment`; composes on top of
`--expect-verdict-block`'s fence when both flags are supplied together —
the tracking-id note always trails the verdict fence. The tracking id
itself is caller-opaque: this tool never interprets it (a lore task id for
a LORE-integrated deployment, or any other deployment's own tracking-id
shape — CLAUDE.md rule 6a).

### `--body-env` — body-off-argv-and-pipe

Shared by `loadout-git-host-api` (mutually exclusive with `--body-stdin`,
exactly one required for a write method) and `loadout-review-post`
(alternative to the default stdin body path).

**The gap this closes:** `--body-stdin` fixed the backtick/heredoc class of
guard-hostile shell (see `--expect-verdict-block` / `--caller-tracking-id`
above), but it did not remove body data from the shell command line
entirely. A caller still has to get JSON bytes into the process's stdin
somehow — `echo '{"body": "..."}' | some-verb ...` puts the varying body
string directly on the shell command line as `echo`'s own argument. The
**Claude Code harness's own static Bash analyzer** — a gate distinct from
this repo's `guard-bash.py`, and one no allowlist entry can ever admit
because the body payload (and therefore the exact brace/quote sequence) is
different on every single call — flags an inline `{`/`"` combination as
"expansion obfuscation" and raises a manual operator Allow/Deny prompt on
every invocation. A `< body.json` redirect or heredoc has the identical
problem whenever the source file name itself varies per call.

**The mechanism:** `--body-env` is a bare, zero-argument switch — supplying
it never changes the invoking argv by even one character across calls. When
set, the verb reads the body from a FIXED, CALLER-NAMESPACED path
(`transport.body_env.resolve_caller_body_path`:
`$TMPDIR/clagentic-loadout/body.<caller>.<binding>.json`, keyed off the
verb's own `--caller` value and the binding it was staged for, TMPDIR-scoped
per CLAUDE.md rule 7) instead of stdin. The binding is `pr<N>` for an
existing PR (`--target-pr`) or `br<digest>` for a create-mode branch
(`--create-branch`; a fixed-length hex digest, so a `/` or any other branch
character never reaches a filename). One caller may therefore stage bodies
for several PRs at once; each post reads only the pair staged for its own
PR, and a post for a PR with nothing staged fails closed, naming the binding
the caller does have staged.
Validation of the read bytes is byte-identical to the `--body-stdin` path —
same `validate_body_stdin_content` / `validate_review_body_stdin_content`
functions, same downstream composition with `--expect-verdict-block`,
`--verdict-review-status`, and `--caller-tracking-id`. See
`transport.body_env`'s module docstring for the full design, including the
explicit trade-off analysis against an envelope-delivered body (the other
candidate this task's scope named) and why this is NOT a revival of the
previously-rejected `--body-file` staging flag (a caller-supplied arbitrary
path, as opposed to a fixed, tool-computed one) — enforced suite-wide by
`tests/test_reviewer_no_disk_staging_or_hand_authored_fence.py`'s
`_DISK_STAGING_FLAG_MARKERS` guard, which `--body-env` does not trip.

**Concurrent same-TMPDIR callers (gate-integrity fix):** the path
is namespaced per `--caller`, not shared — two callers dispatched
concurrently onto the SAME `TMPDIR` (the common case once a deployment sets
`TMPDIR` to one fixed root for every spawn) resolve to two DIFFERENT
physical files and can never collide, structurally, regardless of write/read
timing. A caller whose harness never staged a body under ITS OWN `--caller`
namespace fails closed (`BodyEnvError` / `EXIT_BODY_ENV_UNREADABLE`) rather
than risking a read of a different caller's staged content. The now-legacy
single-shared-path behavior (`resolve_body_path`, `body.json` with no
caller component) is still available at the `transport.body_env` API level
for a caller with no identity to namespace by, but every write-method verb
in this package always resolves and passes `--caller` before reading, so
this is the path every production `--body-env` invocation actually uses.

**Sequential stale-read across invocations (read-and-consume +
identity stamp):** the concurrent-caller fix above closes collision between
two DIFFERENT concurrent callers, but did nothing for a LATER, unrelated
invocation of the SAME caller silently re-reading a leftover staged body
from a prior PR/review (a real foreign-body incident: a stale review body
got re-POSTed onto an unrelated PR). The staged body is now
consumed (unlinked) after a successful read, and bound to an identity
stamp (`target_pr`, optional `head_sha`, `staged_at`, `carries_review_status`
— see "Verdict-intent check" under `loadout-review-post` below) the read
must match — `read_body_bytes(caller=...)` requires `expect_target_pr`; a
mismatch or a second read with no re-staging fails closed (`BodyEnvError`,
`EXIT_BODY_ENV_UNREADABLE`) rather than ever silently posting stale
content. See `transport.body_env`'s module docstring and
`stage_caller_body` for the write-side contract.

**Harness-side local process (the consumer's responsibility):** a
deployment wiring an agent harness at this route must, before invoking a
verb with `--body-env`, stage BOTH the body file and its identity-stamp
sidecar. There is exactly one sanctioned way to do this, for EVERY calling
role (builder or reviewer — no role-specific staging path):

**`loadout-stage-body`, the dedicated stage verb.**
A single console-script invocation writes both files
atomically, through the SAME `transport.body_env.stage_caller_body` API —
so an agent's own Bash permission allowlist only ever needs an entry for
`loadout-stage-body` itself, never a `*.stamp.json` write pattern. This is
the fix for the exact defect that motivated this verb: an agent's allowlist
commonly admits `body.<caller>.<binding>.json` for raw staging but
categorically denies `body.<caller>.<binding>.stamp.json` (a stamp is a platform-computed
provenance value, not something an agent should be able to hand-author
with an arbitrary `target_pr`/`head_sha`), which left `--body-env` reads
failing closed with "no identity stamp staged" for any caller whose
harness only had a raw-printf staging step.

```
echo '{"body":"...", "review_status":"clean"}' | \
  loadout-stage-body --caller <role> --target-pr <pr-number> \
    [--head-sha <sha>]
```

or, from a non-shell harness (e.g. a Write-tool-equivalent that does not go
through a Bash command analyzer at all), redirect a file already staged at
a constant local path — this is still ingest through `loadout-stage-body`'s
own stdin, never a hand-authored stamp:

```
loadout-stage-body --caller <role> --target-pr <pr-number> \
  --head-sha <sha> < /constant/local/path/to/body.json
```

`--caller` and `--target-pr` are mandatory; `--head-sha` is optional (omit
for an ordinary, non-verdict comment with no SHA to bind against). stdin
content is validated identically to `--body-stdin` on every other verb in
this package — empty/malformed content is refused BEFORE anything is
staged to disk. See `transport.stage_body_verb`'s module docstring for the
full contract, including why this is a thin wrapper around
`stage_caller_body` rather than a second implementation of the
stamp shape.

**Retired: hand-writing the staged pair.** A prior revision of this
document also described a "hand-write both files directly" alternative —
composing `body.<caller>.<binding>.json` and its `.stamp.json` sidecar via a raw
shell redirect, for a harness whose allowlist could not yet admit
`loadout-stage-body` for its own calling role. That alternative is
retired: once a deployment's own guard/allowlist layer admits
`loadout-stage-body` for every calling role, there is no longer a role
left for the hand-write path to serve, and it was the exact raw
`printf`/`echo`/redirect improvisation
that produced a recurring family of guard-denial and doc-drift tasks each
time an allowlist and this document's own description of the sanctioned
path came apart. A harness that hits a guard denial invoking
`loadout-stage-body` has an allowlist gap for its role to fix (see
[docs/provisioning.md](provisioning.md)), not a reason to fall back to a
hand-composed stamp.

**Then, for either staging invocation above:** invoke the reading verb
with a CONSTANT argv that includes `--body-env`, the SAME `--caller` value
used to stage above, and no body data of any kind — this is the step that
is genuinely allowlistable, because the same argv shape is issued on every
call regardless of what the body actually contains (the caller identity
itself is not new per-invocation variance: it is the SAME acting role
across a given harness's calls, already present in every `--body-env`
invocation's argv). The staged body and its stamp ARE
consumed (unlinked) by the verb after a successful, provenance-matched read
— a harness never needs its own cleanup step for a body that
was actually read. A RETRIED invocation must RE-STAGE a fresh body+stamp
pair via `loadout-stage-body` again; the staged path is no longer safely
re-readable across invocations (a prior version of this doc said
otherwise — that assumption is exactly what a real foreign-body incident,
a stale leftover body silently re-posted under a later invocation's
identity, proved unsafe). A read whose target PR/SHA does not match the
staged stamp fails closed without consuming anything.

`loadout-push` is the exception to consume-on-read: it validates the staged
body and stamp when it reads them but deletes them only immediately before
its first remote write (the git push on the create path, the PR update on
`--update-pr`). Any refusal before that point (missing `--repo`, platform,
namespace or host guard, title or task-id gate, verification failure, token
failure) leaves the pair in place and says so, so the corrected invocation
needs no re-stage. On the create path the git push itself is covered too:
the pair is claimed just before it, and a push that fails before any ref
reached the remote (a local `pre-push` hook refusal, an unreachable remote,
a hermeticity refusal raised before git runs; `reached_transport` is false)
returns the pair to its slot and the failure message says it was kept. If a
newer pair was staged for the same binding in the meantime, that newer pair
wins untouched and the claimed copy is deleted, and the message says so. A
push that reached the remote transport spends the pair whatever the
outcome, the message says why, and the retry must re-stage. Once a PR call
has been attempted the pair is gone whatever the outcome, and two
invocations cannot both use one staged body. A pair whose bytes changed
between the read and the claim is deleted and the push exits
`EXIT_BODY_ENV_UNAVAILABLE`.

**Abandonment:** the consume-on-read guarantee above only covers a stage
that is later actually read. A stage followed by a crash/kill/guard-denial
before the matching read, or a stamp-mismatch read that correctly left
its pair in place for a different, still-pending invocation that then
never arrives, leaves files behind with no reader left to consume them.
`stage_caller_body` and `read_caller_body_bytes` both opportunistically
sweep the `$TMPDIR/clagentic-loadout/` staging directory on every call,
removing any regular file directly inside it older than one hour — this
runs on ordinary stage/read traffic, not as a separate cron or daemon,
and never fails or changes the calling verb's exit code on a sweep error
(warn-only). This closes the abandonment case as long as SOME
`--body-env`/`loadout-stage-body` traffic (for any caller) continues on
the same `TMPDIR`; a host where no loadout verb in this staging path ever
runs again is not covered — there is nothing outside a verb invocation
that ever sweeps this directory.

A harness whose allowlist genuinely cannot admit `loadout-stage-body` at
all (rather than a role-gap that should be closed per
[docs/provisioning.md](provisioning.md)) should continue to use
`--body-stdin`, piped from a NON-shell-command-line delivery mechanism
where the delivering process is not itself a Bash tool call subject to the
harness's own static analyzer.

**Channel parity note:** the guard/allowlist wiring this section assumes is
shell-command-scoped (`guard.scratch_policy`/`role_allowlist`, see
[docs/guard-policy.md](guard-policy.md)'s "Coverage boundary" section) — a
harness that also grants a non-shell `Write`/`Edit`-equivalent tool must
consult the same containment predicate set on that channel too, or the
staging path documented here is guarded while a sibling channel is not. See
[docs/integration.md](integration.md)'s "Channel parity" section for the
full requirement and its motivating failure shape.

### `loadout-stage-body` — the sanctioned WRITE side for `--body-env`

`clagentic_loadout.transport.stage_body_verb`. Stages a caller-namespaced
body file AND its identity-stamp sidecar atomically, via the SAME
`transport.body_env.stage_caller_body` API `--body-env`'s read side
(`read_caller_body_bytes`) already verifies against. Makes no
network call and mints no credential — this is a pure local filesystem
staging step, host-agnostic by construction (the SAME staged pair is read
by `loadout-git-host-api`'s Forgejo-only `--body-env` route,
`loadout-review-post`'s shared Forgejo+GitHub route, and `loadout-push`'s
own `--body-env` route — see below).

Exactly one of `--target-pr` (existing-PR update/comment path) or
`--create-branch` (push's PR-creation path) is required:

```
echo '{"body":"...", "review_status":"clean"}' | \
  loadout-stage-body --caller <role> --target-pr <pr-number> \
    [--head-sha <sha>]

echo '{"body":"plain PR description text"}' | \
  loadout-stage-body --caller <role> --create-branch <branch-name>
```

Flags: `--caller` (required, the SAME value the later `--body-env` read
invocation's own `--caller` will carry), `--target-pr` (positive int — the
PR this body is staged for) OR `--create-branch` (the git branch that will
open a NEW PR — mutually exclusive with `--target-pr`, exactly one
required), `--head-sha` (optional — bind a verdict post's evaluated SHA).
**Pass `--head-sha` whenever the later read will supply an expected SHA**
(`loadout-review-post --verdict-head-sha`, `loadout-git-host-api --pr-sha`):
the read side now fails closed if the reader expects a SHA but
the staged stamp carries none — an unstamped SHA can no longer silently
satisfy any expected value. Omit `--head-sha` only for a genuinely
SHA-less, non-verdict comment whose later read never supplies an expected
SHA either.
`--body-stdin` (explicit marker for the default stdin-body behavior, kept
only to mirror every other body-ingesting verb's own flag name) — stdin, or
the computed draft below, are the only content sources; **no verb in this package accepts a
caller-supplied filesystem path for PR-body content** (a prior
`--body-file <path>` flag on this verb and on `loadout-push` was removed
after a security audit found the analogous flag on `loadout-push` bypassed
the identity-stamp mechanism entirely — see that verb's own section below).
Body content is validated with the same `validate_body_stdin_content` every
other body-ingesting verb in this package uses, BEFORE anything is staged —
malformed content is refused here, not later at `--body-env` read time.

**The draft form: one literal command, no pipe, redirect or env assignment.**
`--body-draft` takes no value. It stages the body JSON the caller already wrote
to a draft file at a path this verb computes, never one the caller supplies:
`<TMPDIR>/clagentic-loadout/draft.<caller>.<binding>.json`, in the same staging
directory as the staged body (the identity-bound directory when an identity
provider is configured). The binding is the staged body's own key: `pr<N>` for
`--target-pr N`, `br<digest>` for `--create-branch` (a fixed-length digest, so
no branch text reaches a filename). One caller can therefore hold drafts for
several PRs or branches at once without them sharing a file.
`--show-draft-path` takes the same `--target-pr` or `--create-branch` (at most
one), prints that absolute path and exits 0 without touching any file:

```
loadout-stage-body --caller <role> --show-draft-path --target-pr <pr-number>
# /<TMPDIR>/clagentic-loadout/draft.<role>.pr<pr-number>.json   (write {"body":"..."} here)

loadout-stage-body --caller <role> --target-pr <pr-number> [--head-sha <sha>] --body-draft
loadout-stage-body --caller <role> --create-branch <branch-name> --body-draft
```

The staged body and stamp are byte-identical to what `--body-stdin` stages for
the same bytes; stdin is never read. The draft is opened without following
symlinks and must be a regular file whose directory resolves to the computed
staging directory. It is removed after a verified stage, so it is read once; on
any failure it stays in place. Exit `6` — the draft is absent, is a symlink or
not a regular file, sits behind a redirected staging directory, or could not be
removed after the stage; nothing is staged for a read failure. Content that
fails validation exits `2` with the draft left for the caller to fix.
`--body-draft` with `--body-stdin` exits `1`. Code `3` stays retired.

`--show-draft-path` and `--body-draft` both require exactly one of
`--target-pr` / `--create-branch`; without one, `--show-draft-path` exits `1`
and prints no path. Only the binding-keyed draft is read: a file left at the
older caller-only name (`draft.<caller>.json`) is ignored and left in place, so
`--body-draft` with no keyed draft exits `6`.

**Verdict-intent is derived automatically, never a separate flag to set:**
this verb inspects the staged JSON body itself for a top-level
`review_status` field (`"clean"` or `"blocking"`) and records that as the
stamp's `carries_review_status` field — there is no `--intent`/`--verdict`
flag to remember or get out of sync with the body's own content. A caller
staging `{"body": "...", "review_status": "clean"}` is automatically bound
to the verdict route; a caller staging `{"body": "..."}` alone is
automatically bound to the plain route. `loadout-review-post`'s
`--body-env` read compares this signal against whether the READING
invocation actually requests `--verdict-review-status`/`--verdict-findings`
— see "Verdict-intent check on `--body-env`" under `loadout-review-post`
below for the fail-closed, non-consuming contract this enables.

### `loadout-review-post` — post-and-verify a review comment

`clagentic_loadout.review.verb`. Posts exactly one review comment and
verifies it landed, on either Forgejo or GitHub, behind one contract
(`review.contract.ReviewBackend`). `--platform` (`forgejo` | `github`) is
mandatory — resolved by the caller (e.g. from a dispatch envelope's PR
URL), never auto-detected from ambiguous input. The platform guard
(`assert_platform_is_forgejo` / `assert_platform_is_github`) always runs
**before** any credential is minted or any network call is made, in both
directions. `--body-env` (see below) is the DEFAULT body-ingestion route
when neither body-ingestion flag is passed — it reads a body staged ahead
of time via `loadout-stage-body` at a fixed, caller-namespaced path,
so a review body of any shape (multi-line prose, backticks, fenced code
blocks, embedded JSON, quotes) never has to survive a shell argument's own
quoting rules. `--body-stdin` is an explicit opt-in escape hatch for a
caller with its own non-shell way to hand this process raw JSON bytes.
Outside the verdict
route below, this verb does not touch the fenced ` ```review-result``` `
block that the merge gate reads — see `review.contract`'s module
docstring.

**Verdict-intent check on `--body-env` (staged body vs. invocation route,
fail-closed, non-consuming):** a body staged via `loadout-stage-body`
carries a derived, platform-computed `carries_review_status` signal in its
identity stamp — whether the staged JSON itself has a `review_status`
field — recorded at STAGE time, never a second caller-typed assertion. On
read, this verb compares that signal against whether THIS invocation
actually supplies `--verdict-review-status`/`--verdict-findings`. A
mismatch — most commonly, a body staged carrying `review_status` (intended
as a verdict) reaching an invocation that omits both verdict flags — fails
closed with `EXIT_VERDICT_ROUTE_INTENT_MISMATCH` (`13`) **before** any
network call, and leaves BOTH the staged body and its stamp in place: the
caller corrects the invocation (adds or drops the verdict flags) and
retries without re-staging. This closes the repeated seam defect where a
staged verdict body posted through the plain, non-verdict route succeeded
silently with no fence and no warning — the failure only surfaced later, at
the merge gate. A body staged with NO `review_status` field, read by a
plain-route invocation (the ordinary, non-verdict case), matches cleanly
and is completely unaffected — this check only fires on the actual
intent/content mismatch, never on an ordinary plain comment. `--body-stdin`
carries no staged, platform-computed provenance to check against and is
unaffected by this check either way.

**Verdict-required-role check (`review.verdict_required_roles`, BOTH
`--body-env` AND `--body-stdin`, fail-closed, non-consuming):** the
verdict-intent check above only catches a MISMATCH between staged content
and invocation intent — it cannot catch a genuinely prose-only body (no
`review_status` field anywhere) posted with no verdict flags, because
content and route agree ("plain") and the stamp comparison passes cleanly.
A deployment closes that residual gap by declaring
`review.verdict_required_roles` — a list of role/caller-name strings — in
the **user-level** `<config_root>/config.yaml` (the same
`load_user_config_section` loader/config-root convention
`loadout-git-host-api`'s "Host restriction" mechanism (see
integration.md's "Host restriction (git-host-api read verb)" section)
already uses; absent or empty by default — fully non-breaking). When the EFFECTIVE caller
(the attested, caller-bound identity, not a raw `--caller` argv string) is
a member of that list, and the invocation supplies NEITHER
`--verdict-review-status` NOR `--verdict-findings`, this refuses with
`EXIT_VERDICT_ROUTE_INTENT_MISMATCH` (`13`, the SAME code the stamp check
above uses — both mean "this would have posted a fenceless comment where a
verdict was required/intended") **before** any `--body-env` staged file is
read/consumed and **before** any network call — a `--body-env` caller's
staged pair survives untouched, and a corrected retry (adding one of the
two verdict flags, and, if the originally staged content itself was
genuinely prose-only with no `review_status` field, supplying verdict
content via `--body-stdin` instead, since a prose-only body can never
satisfy either verdict route's own content contract without a fresh stage)
needs no restaging of what already exists. Unlike the stamp check, this one
runs identically on `--body-stdin` — a role-declared reviewer's fenceless
post is exactly as wrong there as via `--body-env`, since this check
depends only on the caller's role and the invocation's own flags, never on
staged provenance. A **malformed** config value (not a list of non-empty
strings, or an explicit `verdict_required_roles: null`) is a hard config
error, never silently treated as "no roles declared" — mirrors
`transport.read_host_guard`'s own fail-closed config pattern.

**`--verdict-review-status <clean|blocking>` — MANDATORY, fail-closed
emit-and-verify verdict route, Forgejo AND GitHub parity:**
the sibling of `loadout-git-host-api`'s Forgejo-only
`--expect-verdict-block` — that flag is unchanged and still the
canonical route for a Forgejo-only caller. This route closes the two gaps
that flag leaves open: GitHub had no tool-owned verdict-fence emit-and-verify
at all, and a reviewer role reaching `review-post` directly (rather than
`git-host-api`) had no fence enforcement — a plain `--body-stdin` post with
hand-typed prose was indistinguishable from a real verdict. Requires
`--verdict-head-sha` alongside it (no partial/optional lane). This verb (1)
CONSTRUCTS the fenced block internally via `merge.verdict.build_verdict_block`
— the same fence-authoring source `--expect-verdict-block` and the merge
gate's own re-parse both use — from `--caller` (the `reviewer` field),
`--verdict-review-status`, `--verdict-head-sha`, and the `pr_number`
positional (never re-declared in stdin, so it can never disagree with the PR
actually posted to); (2) posts through the ordinary
`ReviewBackend.post_and_verify()` path for the resolved platform — no second
transport; (3) re-fetches the landed body from the VERIFIED comment/review
(`VerifiedReview.body`, sourced from the backend's own mandatory readback,
never the locally-constructed string) and re-parses it via
`merge.verdict.parse_verdict_block`; (4) asserts every field matches; (5)
returns `EXIT_OK` only on a verified, byte-identical landed fence — any
mismatch, or no fence found at all, fails closed with
`EXIT_VERDICT_BLOCK_MISMATCH`. No model-side retry (locked). Like
`--expect-verdict-block`, `--body-stdin`'s `'body'` field must NOT already
contain a fenced ` ```review-result``` ` block — this route constructs the
fence itself, so a pre-embedded fence is refused (`EXIT_VERDICT_BLOCK_USAGE`)
rather than silently doubled. See "Multi-fence verdict bodies" under
`loadout-merge` below.

**`--verdict-findings` — PRIMARY structured-body-construction route,
Forgejo AND GitHub parity:** supersedes `--verdict-review-status`'s
caller-supplied-prose shape for a reviewer that wants the strongest
guarantee. **The reviewer NEVER hands this tool a free-form body.**
`--body-stdin`'s JSON carries only `{"review_status": "clean"|"blocking",
"findings": [{"file", "line", "rule_id", "message"}, ...]}` — there is no
`body`/prose field on this route at all. This verb constructs the **entire**
comment body — a header line, one bullet per finding, then the tool-owned
fenced block — via `merge.verdict.build_findings_verdict_body` (which itself
calls `build_verdict_block`, not a re-implementation). A foreign reviewer's
narrative cannot appear in the posted body because there is no prose input
for one to hide inside: the good path is the only path (operator reframe —
"enforce good behavior over blocking bad behavior" — removing
the ability to do the wrong thing rather than instructing against it).
Requires `--verdict-head-sha`; mutually exclusive with
`--verdict-review-status` (usage error if both are given).
After the ordinary `post_and_verify` readback, the same per-field re-parse
`--verdict-review-status` performs runs here too.

**Foreign-block backstop, applies to BOTH verdict routes:** the
SECONDARY, fail-closed guard beneath the primary structured-body mechanism.
The per-field re-parse above only inspects `parse_verdict_block`'s
LAST-match result — a body carrying a correctly-tagged block AND a foreign
reviewer's block riding along earlier in the text would still pass that
check alone (a structural self-verify pass — "a correctly-tagged block is
present" — that a foreign reviewer's block could ride along inside
unnoticed). After the per-field re-parse, both routes now also call
`merge.verdict.assert_single_own_verdict_block` on the landed body: it must
carry **exactly one** fenced `review-result` block, tagged with the calling
`--caller`'s own reviewer id. Zero blocks, more than one block, or a block
tagged with a different reviewer all fail closed with
`EXIT_VERDICT_BLOCK_MISMATCH`. This backstop is intentionally secondary — it
exists for `--verdict-review-status`'s still-free-form-prose body shape, and
should shrink/retire as `--verdict-findings` becomes the sole route.

**`--delete-own-comment <COMMENT_ID>` — platform-aware self-delete:**
belt-and-suspenders self-delete of ONE already-posted
comment, routed to the resolved `--platform`'s own backend instead of
posting — `review.github_backend.delete_own_comment` for GitHub,
`review.forgejo_backend` (a thin adapter delegating to `transport.
git_host_api.delete_own_comment` verbatim) for Forgejo. Before this fix,
GitHub had NO self-delete CLI path reachable from `review-post` at all —
only `loadout-git-host-api`'s own `--delete-own-comment` existed, and that
verb is Forgejo-shaped only (its `_ISSUE_COMMENT_ID_RE` and base-URL
resolution assume the Forgejo REST API). A caller on a GitHub PR that needed
to clean up a duplicate/stub comment had no tool-owned route to do so. This
flag closes that gap with ONE entry point for either platform: refuses
unless (a) the comment's author matches the caller's own resolved identity
(cross-author delete is refused unconditionally — no override; human-comment
removal stays an operator action outside this tool entirely) and (b) the
comment body carries no fenced ` ```review-result``` ` verdict block (even
the caller's own — deleting a landed verdict could game the merge gate's
re-read: post clean, get read, delete, repost). Not PR-scoped: takes a bare
comment id, so the `pr_number` positional is optional when this flag is
supplied. Platform guard ordering is identical to the ordinary post route —
`assert_platform_is_github` / `assert_platform_is_forgejo` still run before
any credential is minted.

### `loadout-acquire` — platform-agnostic PR diff/content acquisition

`clagentic_loadout.acquire.verb`. Fetches a PR's diff and changed-file list
from the HOST API, on either Forgejo or GitHub, behind one contract
(`acquire.contract.AcquireBackend`) — **never a local working tree.**
`--platform` (`forgejo` | `github`) is mandatory, resolved the same way
`loadout-review-post` resolves it (e.g. via `platform_detect.resolve_platform`
against the target PR's own remote URL); the platform guard
(`assert_platform_is_forgejo` / `assert_platform_is_github`) always runs
**before** any credential is minted or any network call is made.

This exists because the read-only code-review gate and the security-review
gate each had to source a PR's diff themselves before either was landed —
and two independent failure modes resulted: a
reviewer defaulting to `git diff main..head` against a STALE local `main` ref
produced a bogus, far-too-wide diff; another reviewer's working directory was
a project wrapper (not a git repo itself), and its sandboxed `git` invocation
had no way to reach the actual checkout. Both are symptoms of one gap: diff
**acquisition** had no first-class, platform-agnostic `clagentic: loadout` entrypoint, so
every caller improvised its own (sometimes wrong) fetch. `loadout-acquire`
resolves `base_sha`/`head_sha` from the PR's own metadata as read from the
host API at fetch time — never a caller-supplied guess, never a
locally-resolved git ref — which is what makes wrapper-cwd and
stale-local-`main` non-issues **by construction**, not by convention: there is
no code path here that could reach a local git ref even if one happened to be
present and stale. On Forgejo the host's `base.sha` is the live tip of the base
branch, so for a merged PR (or one whose base has advanced) it is not the PR's
own starting point. The acquired PR therefore carries two bases. `base_sha`, the
range base, is the PR's `merge_base` when the host reports one, else `base.sha`;
the diff, the reported range, the run record and the churn and ratio host
compares read it. `policy_base_sha`, the policy base, is always `base.sha`, the
live tip of the base branch, for open and merged PRs; the review policy
(dispositions, profile, rules), the `post` verdict's policy read and the delta
base-merged check read it, so an author's choice of where to branch never picks
the revision policy is read at. GitHub acquisition is unchanged: both are
`base.sha`.

Without `--stage-scratch`, the JSON result on stdout carries `base_sha`,
`head_sha`, `changed_files` (a plain filename list — the same shape
`merge.diff_scope.check_diff_scope` already expects), and `diff_text` (the
whole-PR unified diff, suitable for a reviewer to read directly).

**`--stage-scratch` — scannable artifacts without a local checkout:** a
security scanner (gitleaks, semgrep, osv-scanner) does not operate on a diff
blob — it walks a directory tree. Without a writable scratch path reachable
from its own sandbox, a security-review caller had previously fallen back to
manual-only review whenever local repo access was blocked (the same
wrapper-cwd/stale-ref class of gap, one layer further downstream). This flag
additionally fetches each changed file's POST-CHANGE content from the host
API's own contents endpoint and stages it — together with the whole-PR diff
text — into a per-spawn `TMPDIR` scratch directory
(`acquire.scratch.write_scratch_content`) a scanner can be pointed at
directly; **never** anywhere in the repo tree (repo `CLAUDE.md` rule 7). The
JSON result additionally carries `scratch_root`, `scratch_diff_path`,
`scratch_files_dir`, and `scratch_written_files` (the repo-relative paths
actually written — a deleted file, a binary file the backend could not
decode, or an acquisition run without this flag contributes nothing here).
**Trade-off named:** scanning only the fetched changed files is narrower than
a real full-tree checkout scan (it misses cross-file context, e.g. a secret
pattern that only resolves against an untouched file elsewhere in the repo) —
accepted because the alternative, when a local checkout is genuinely
unreachable, is no scannable artifact at all. A caller that needs full-tree
scanning and DOES have local repo access should use a real checkout instead;
`repo_config.find_git_top_level_down_hop` is a bounded,
one-level DOWN-hop mirror of the existing UP-hop wrapper-config discovery
(`resolve_repo_config_root`) for a caller that genuinely needs a
LOCAL repo root resolved from a wrapper directory with no `.git` of its own —
lower priority than this verb, since API-based acquisition avoids local git
entirely.

### `loadout-reviewer-login` — the login a reviewer role posts under

`clagentic_loadout.merge.reviewer_login_verb` (also `clagentic-loadout reviewer-login`).

```
loadout-reviewer-login --platform forgejo|github <name> [<name> ...]
```

Prints one login per name, in argument order, one per line on stdout and nothing
else. Names are bare reviewer role names supplied by the caller; the verb has no
built-in names or roster. Resolution is exactly the derivation `loadout-merge`
binds a reviewer verdict to (`merge.reviewer_login.resolve_reviewer_login`): on
`forgejo` the bare name is the login; on `github` it is the deployment's
configured GitHub App slug for that name (`github_app.slugs.<name>`, or the
single global slug) plus `[bot]`. The whole batch is resolved before anything is
printed, so a failure never leaves a partial list.

Read-only and offline: it reads deployment config, mints no credential and makes
no network call, so it takes no `--caller` and has no identity to bind. Exit
codes: **0** resolved, **1** usage (including a `name:login` pair or any name
that is not a bare name), **8** a name has no login configured for the platform
(named on stderr, nothing on stdout).

### `loadout-review` — run a PR review end to end, then post it

`clagentic_loadout.review.cli` (also `clagentic-loadout pr-review`). One verb
with two subcommands, so a reviewer role types one command to produce findings,
judges them, and types one command to post its judgement:

```
loadout-review run  --caller <role> --repo <owner/repo> --pr <n> [--platform github|forgejo]
                    [--profile <name>] [--out <dir>] [--repo-path <dir>]
                    [--prior-findings <path>] [--resolved-findings <path>]
loadout-review stage-inputs --caller <role> --repo <owner/repo> --pr <n> --findings <path>
                    [--dropped <path>] [--scanner-input <path>] [--spec-coverage <path>]
                    [--reject-justification-file <path>] [--state-file <path>]
                    [--resolved-findings <path>]
loadout-review post --caller <role> --repo <owner/repo> --pr <n>
                    [--status clean|blocking] [--head-sha <sha>] [--base-sha <sha>]
                    [--platform ...] [--profile <name>]
loadout-review churn --caller <role> --repo <owner/repo> --pr <n> [--platform ...]
                    [--repo-path <dir>] [--profile <name>] [--spec-hash <sha256>]
loadout-review open --caller <role> --repo <owner/repo> --pr <n> [--platform ...]
                    [--repo-path <dir>]
loadout-review queue
loadout-review queue hold [--label TEXT] [--key TEXT]
```

`post` also takes `--clear <finding-id> <reason>` (repeatable) to clear the role's own
earlier finding at the same head; see [Clearing your own finding](#clearing-your-own-finding).

`--caller` binds to the attested invoking identity before any I/O, exactly like
every other verb, and is accepted before or after the subcommand. `--platform`
is detected from the origin remote of `--repo-path` (default: the current
directory) when omitted. That directory is never used for the diff; it is used
for config and platform detection. Policy is read from the PR's base revision
through the host API. On `run`, an explicit `--repo-path` reads it from that
repository instead, and the base commit must be present there (see
[Computed verdict](#computed-verdict)). `post` reads policy through the host
API only: `--repo-path` is a usage error on `post`.

**`run`** does everything between "a PR exists" and "findings are in hand":

1. **Acquire.** The PR's base and head SHAs and diff come from the host API
   (`loadout-acquire`'s backends) — never the local checkout, never a worktree.
   Both SHAs must be 40 lowercase hex characters and the response must be for
   the requested repo and PR, or the run is blocked at stage `acquired`.
2. **Chunk.** The diff is split deterministically at `chunk_lines` (default
   600): whole files are grouped while they fit, an oversized file splits on
   hunk boundaries, an oversized hunk on line boundaries, every piece repeats
   its file header, and tiny pieces are merged into a neighbour. Lines are split
   on LF only, so form feeds, lone CRs, and Unicode line separators inside
   changed content never alter the diff's structure. File names in `diff --git`
   headers are decoded when git C-quotes them (tabs, quotes, octal-escaped
   non-ASCII). A diff without `diff --git` headers is split at each
   `---`/`+++`/`@@` file header so every file is its own section. Each piece of a split hunk
   starts with a real `@@ -a,b +c,d @@` header whose offsets and counts are
   recomputed for that piece. An empty diff is blocked (`DIFF_EMPTY`) rather than
   reported clean.
3. **Review each chunk.** The prompt is a read-only preamble, the profile's
   rulebook text, the chunk, and — last — the findings output contract. The
   configured **carrier** command runs once per chunk (prompt on stdin, reply on
   stdout, no shell). Bounded retry: a timeout or non-zero exit is retried once
   in the call; a reply that is not a findings array gets one format-only
   re-prompt. An absent carrier (executable missing, or exit 127) hands that
   chunk to the configured **fallback** — for every chunk, not just the first.
   A present but non-executable file is a carrier failure, not an absent engine.
   A failure that comes from the local setup (a missing working directory, a
   file that cannot be executed) is never retried, and exits **20** at once
   rather than **10**: repeating the call cannot change the outcome. A timeout
   kills the carrier's whole process group and reaps the direct child.

   *Failure diagnostics.* A failed call keeps the **end** of its stderr and
   stdout (a short head, an explicit `[N characters elided]` marker, then the
   tail), because an engine that echoes its prompt prints the actual error
   last. The record also carries `stderr_last_line` (the last non-empty stderr
   line, repeated in the blocked result and the stage's `note`) and
   `stderr_file`, a bounded copy (last 256 KiB) of the full stderr under
   `carrier-logs/` in the run directory.

   *Sandbox refusals.* When a failed engine's stderr (its last 20 non-empty
   lines) reports the sandbox refusing a write (`Read-only file system (os error
   30)`) or an outbound connection (a denial naming the connection), the chunk's
   stage line, the chunk record and the blocked result carry `refused_path=<path>`
   or `refused_host=<host[:port]>`, read from the engine's own stderr. A refusal
   that names no path or host reads `none named`; nothing is guessed. Run inside a
   `loadout-session` layer, the fix is declaring that path or host on the review
   profile (`carrier_state_roots`, `carrier_hosts`, and the `fallback_` pair; see
   [session-profile.md](session-profile.md#review-engines-in-a-role-layer)).

   *Quota-exhausted carrier.* A carrier whose stderr ends with a usage-limit
   message (`usage_limit_exceeded` or `hit your usage limit`) is treated as
   unavailable, not as a retriable failure: no retry is spent on it, the chunk
   goes straight to the fallback, and the run's circuit breaker sends every
   remaining chunk there too without calling the carrier again. Only the last
   few non-empty stderr lines are inspected, so a diff that merely contains the
   phrase and is echoed back never trips it. The fallback record also carries
   `carrier_unavailable_stderr_last_line`, `carrier_unavailable_stderr_file` and
   `carrier_unavailable_exit_code`. The breaker is persisted in the run's state
   directory (`engine-breaker.json`) so a resumed invocation does not call the
   carrier again; it expires after 15 minutes and is removed when the run
   completes or blocks, so a fresh run always tries the carrier. Chunks already
   in flight when the limit is first seen still complete their own call. Each
   chunk record names the answering `engine` and
   `carrier_unavailable_reason: usage_limit`; the final result adds `engines`
   (chunks per answering engine) and `carrier_unavailable_reason`.

   *Exhausted carrier attempts.* When a chunk's last permitted attempt
   (`max_attempts`) ends in `CARRIER_FAILED` and a fallback is configured, the
   fallback reviews that chunk. It is never silent: the record has
   `engine: fallback` and `carrier_failure` (`exit_code`, `detail`,
   `stderr_last_line`, `stderr_excerpt`, `stderr_file`), and the stage line
   reads `status=fallback note="carrier failed: <last line>"`. Without a
   configured fallback the chunk blocks as `CARRIER_FAILED` with the stderr
   tail.
4. **Validate.** Each reply must be one JSON array of findings (`file`, `line`
   of 1 or greater, `rule_id`, `message` of at most 200 characters, where a
   longer message is truncated, and a `facts` object drawn from the closed
   vocabulary in [review-evaluator.md](review-evaluator.md)). The reviewer states
   facts and never a severity: a `severity` key in a reply is accepted, its
   value is discarded, and a notice on stderr says so (an older rulebook may
   still ask for one). A finding with no `facts`, or with facts outside the
   vocabulary, is accepted and resolved to the worst case by the evaluator;
   nothing in `run` relaxes that. Prose is never
   treated as "no findings". Reason codes are distinct: `OUTPUT_INVALID`
   (an engine, carrier or fallback, answered badly twice; the reply excerpt is
   kept), `MODEL_UNAVAILABLE`
   (no engine could run), `CHUNK_TIMEOUT` (stalled), `CARRIER_FAILED` (non-zero
   exit).
5. **Merge.** Findings are concatenated in chunk order. A duplicate (same file,
   line, rule and message) that states the same facts is dropped; one that
   states different facts is kept until the evaluator decides which copy
   stands, so a milder copy never hides a blocking one.
6. **Evaluate.** After the merge (and, in delta mode, the accounting of prior
   findings), the evaluator computes each finding's severity and blocking
   status and the verdict outcome; see [Computed verdict](#computed-verdict).
   The merged findings are written to `findings.json` in the run directory with
   per-chunk evidence: engine, nonce, attempts, exit code, files.

Machine status goes to stderr, one line per stage
(`loadout-review: stage=chunk-2 status=ok|fallback|failed ...`), and the final
JSON result goes to stdout. Exit codes: **0** complete, **10** resume, **20**
blocked with the stage and reason named. `1` usage (including any argument
parsing error), `2` token, `3` profile invalid, `4` wrong platform, `5` acquire
failed, `7` caller/attested-identity mismatch.

#### Computed verdict

Severity, blocking and the verdict outcome are computed by the evaluator
(`loadout-review evaluate`, [review-evaluator.md](review-evaluator.md)); no
model-asserted severity or status reaches a posted verdict. Governing rule:
anything that can lower a verdict (a severity, a precondition, a blocking
status) must be positively established from trusted input, and any absent,
unknown, unrecognised or unverifiable value resolves to the worst case.

`run` and `post` assemble the evaluator's inputs the same way:

- **Facts** come from the findings. A finding with none, or with facts outside
  the vocabulary, is worst case: it blocks, and the verdict is DEGRADED naming it.
- **Policy** (dispositions, the repo profile and its posture, CODEOWNERS and the file list) is read at the
  PR's base revision from the host API (the tree and contents endpoints, under the
  same reader credential as the diff), so no local checkout is needed and the
  working directory may be any directory. When `--repo-path` is given to `run`,
  it is read with `git show <base>:<path>` from that repository instead. It is
  never read from a working tree or the head. In a delta run the base is still the
  PR's own base, not the last reviewed head. A failed or truncated read, a
  base revision the source cannot serve, or a policy file that cannot be read or
  parsed is DEGRADED with the reason named; a policy file that is absent is simply
  no policy.
- **Repository visibility** is read from the repository record the host returns
  with the PR metadata, under the same reader credential. It replaces the
  evaluator's `--visibility` input on this path. A record that is absent,
  unreadable or states something unrecognised counts as public (every path
  exposed) and makes the outcome DEGRADED, saying so. One unrecognised signal
  (an unknown `visibility` value, or a `private`/`internal` field that is not
  a Boolean) voids the whole record, whatever its other fields say.
- **Evaluator settings** (`block_at`, `required_scanners`) come from the
  user-level configuration. At `run` no scanner has reported, so a required
  scanner leaves the run's outcome DEGRADED; at `post`, `scanners_run` from
  `--state-file` or `--scanner-input` is what the evaluation sees, and the
  required set is the user-level `required_scanners` plus the repo gate's
  `merge.required_scanners` entry for the posting role, read at the base commit.
  The merge gate uses the same set and the same satisfaction rule; see
  [review-evaluator.md](review-evaluator.md).

`run` writes, per finding in `findings.json` (additive fields): `computed_severity`
(`none|low|medium|high|critical`), `blocking`, `facts_state`, `disposition` (the
base-revision entry that cleared it, else null), `disposition_refused` and
`possible_duplicates`. The legacy `severity` field is derived from the result
(`blocking` when it blocks, otherwise `nit`), never from the reply. Identical
findings are merged into the strongest copy; a finding a disposition clears stays
in the file as advisory, and a possible duplicate is annotated and kept. The
file also records, at the top level, `verdict_outcome`, `verdict_reasons`,
`evaluator_version`, `policy_base_sha` and `repository_visibility`, and the result
printed on stdout carries `verdict_outcome`, `verdict_reasons` and `blocking_count`.
`run` still exits **0** when it completes: the outcome is data for the caller.

`post` recomputes the verdict from the facts in `--findings` and the host's and
the base revision's own records; it does not trust the `verdict_outcome` the file
records. The policy base is the PR's live base, taken from the same host fetch that
checks the head is unmoved, the rule the merge gate applies: the findings file is the
reviewer's, the policy base is not. A bare array needs no `--base-sha`. A
`policy_base_sha` recorded in the file, or a `--base-sha`, that differs from the live
base is not used; `post` prints a notice on stderr naming both, and the fence records
the live base as `policy_base_sha`. `--base-sha` stays accepted for compatibility (a
malformed value is a usage error and exits 1). If the policy cannot be read at the live base the outcome is
DEGRADED naming the cause; the recorded base is never a fallback. `--status` is
optional and kept for compatibility: `clean` over a computed outcome other than
CLEAN is refused naming both, `blocking` over a computed CLEAN is honoured (it can
only be stricter), and when omitted the computed status is posted. The posted
comment is rendered from the outcome: a `verdict:` line, the reasons the outcome is
not CLEAN, then the blocking findings (each with its computed severity and, for
BLOCKED, the exact `dispositions.yaml` entry that would clear it, or the note that
the security floor forbids clearing it as `by_design`), then the advisory findings
(each naming the disposition that cleared it). The Resolved and Dropped sections
and the `range:` and `engine:` lines are unchanged. The fence's `review_status` is
`clean` only for a computed CLEAN, and it gains `verdict_outcome`,
`verdict_reasons`, `evaluator_version` and `policy_base_sha` at
`fence_schema_version` 3. The fence's `findings_open` stays caller-supplied
(`--state-file`); a consumer deriving it from `findings.json` should list only
findings whose `blocking` is true.

**Delta mode.** A re-review of a PR that already has a verdict from this role
need not re-read unchanged lines. Pass the role's own last verdict to `run`:

```
loadout-review run --caller <role> --repo <owner/repo> --pr <n> \
    --prior-findings <findings file of that verdict> [--prior-head-sha <sha>]
```

`--prior-findings` is the findings file the role last posted (a previous `run`
output, whose recorded head is used, or a bare array with `--prior-head-sha`);
`--prior-head-sha` alone reviews a delta with no open findings to answer for.
The range `<prior head>..<current head>` is read from the host API (GitHub's
compare endpoint; on Forgejo the compare API for the relation and the web
compare `.diff` route for the net diff). Each chunk is framed as an incremental
review: report new defects only on lines the delta changes, and judge each
open finding (everything but a praise note with complete no-impact facts) against the new head. Every prior open
finding ends the round as exactly one of three outcomes:

- **carried** — its file is not in the delta at all (so its line is unchanged),
  or it sits past the 50-finding listing cap and was never shown to the reviewer.
  It is carried into the merged findings (`chunk` 0, counted in `carried_count`)
  with its facts, so a delta review never turns clean by not looking. A kept or
  carried finding is judged again by the evaluator under this run's base
  revision and annotated; it is never dropped, and a standing computed in an
  earlier round is not carried over.
- **re-judged** — its file is touched anywhere in the delta, whether or not a
  changed hunk covers its old line. It goes to the reviewer model, in the prompt
  of exactly one chunk: the lowest-index chunk whose hunks cover its prior line,
  else the lowest-index chunk holding that file. It is shown with its **id**
  (`<file>:<line>:<rule_id>`, the line as of the prior head), its prior
  location, the line as it then read (when the delta shows it), where that line
  now is in the new head (or the nearest position when the delta removed it),
  and a bounded excerpt of the new head around there (about 20 lines either
  side, at most 3000 characters; only lines the delta itself shows). The
  reviewer's reply decides its outcome:
  - reported again at a line of the new head: **kept**. The merged finding
    carries `prior_line`, the line it had before. A reported finding is paired
    with a prior one by file and `rule_id` (same message first, then closest
    line; one reported finding per prior finding).
  - its id named in the reply's `resolved` list: **resolved** (listed in
    `resolved` with `by: "reviewer"`, never re-posted as open). Only the chunk
    that was shown the finding can resolve it.
  - neither: it **stays open**, counted in `kept_count`. It is posted as a
    finding at the new head's line when the delta places the old line
    unambiguously (outside every hunk, shifted by the hunks above it; or a
    context line inside one), else at its prior line, with `prior_line` set.
    Silence never resolves a finding, and a chunk that failed or ran out of
    retries never resolves anything (the run does not account until every chunk
    is ok).

  A reported finding is never dropped for resembling a prior one; a duplicate is
  visible instead (the only removal is the existing merge dedupe of identical
  file, line, rule and message). The reply form is internal to the reviewer
  prompt: a bare findings array (resolves nothing), or
  `{"findings": [...], "resolved": ["<id>", ...]}`. An absent or malformed
  `resolved` value (anything but a list of non-empty strings) resolves nothing.
- **resolved by the caller** — the caller ruled it resolved or refuted with
  `--resolved-findings` (below). It is neither shown to the reviewer nor carried.

`prior_open_count` equals `carried_count + kept_count + resolved_count` in every
delta `findings.json`. The findings file records `mode` (`delta`|`full`) and
`since_head`; a delta run has its own run directory (`<head>-since-<prior>`).
Delta mode works the same for every reviewer role and both platforms, each role
keyed on its own last verdict. A range that includes a merge from the base
branch is not reviewed as a delta (`BASE_MERGED`, below): its diff would carry the
base's changes, which are not the PR's own.

The full diff stays the default, and delta mode falls back to it, with a
`delta` stage naming the reason and a line on stderr, when the head has not
moved (`SAME_HEAD`), is not a strict fast-forward of the prior head
(`NON_FAST_FORWARD`, e.g. after a rebase), the base was merged into the branch
since the last review (`BASE_MERGED`: the merge base with the base differs at
the two heads), the range cannot be read or the merge base cannot be told
(`RANGE_UNAVAILABLE`), holds no reviewable change (`DELTA_EMPTY`), or the
transport cannot read a range or tell whether the base was merged in
(`RANGE_UNSUPPORTED`).

**Resume.** A stall (timeout or carrier exit) that survives the in-call retry is
persisted and `run` exits **10**: run the identical command again and only the
unfinished chunks are retried, with their attempt counts carried forward. After
`max_attempts` (default 3) the chunk is exhausted and the run exits **20**.
An engine answering badly twice, or no engine existing, exits **20** at once.
Only chunks that finished ok are cached. Exit 20 is not sticky: the failed
records are discarded, so re-running the identical command gives every non-ok
chunk a fresh attempt budget (for example, an engine that was absent and has
since appeared completes on the next invocation) while finished chunks are
reused without calling the engine again.
The timeout record keeps the carrier's stderr and a bounded excerpt of its
partial stdout, so a stall can be diagnosed. State lives in the run directory,
under a key derived from the chunk text, carrier and fallback argv, and
rulebook, so changing any of them never reuses stale chunks.

**Run directory.** A run directory is bound to (repo, pr, head sha) by a
`run-binding.json` marker. Chunk state is keyed on the head, so an explicit
`--out` that was last used for another head never resumes that head's chunks,
and the merged `findings.json` left by the other binding is removed before the
new run starts. `--out` wins. Otherwise it is
`<run_root>/<owner>__<repo>/pr-<n>/<head sha prefix>`, with `run_root` from
`CLAGENTIC_LOADOUT_REVIEW_RUN_ROOT`, then the user-level `review.run_root`,
then `<user config root>/state/review-runs`. It is deliberately not under a
per-process `TMPDIR`, so a re-dispatched run resumes its finished chunks.
`run` writes nothing outside the run directory. A run directory `run` creates is owner only
(mode `0700`); one that is already there keeps its mode. Upgrading: a set-up in which another
user reads run output makes the directory itself first, with the mode it wants.

**`pr.json`.** The chunk reviewer sees only the diff, so facts about the PR
description are invisible to it. Every `run` invocation (first, resumed, delta,
and one that ends blocked) also writes `pr.json` beside `findings.json`, fetched
from the host at the head being reviewed, so it never describes an older head
than `findings.json` and replaces any stale copy left in `--out`:

```json
{"schema": "loadout.review-pr/1", "platform": "github|forgejo",
 "repo": "<owner>/<repo>", "pr_number": 42, "head_sha": "<40 hex>",
 "title": "...", "body": "...", "body_truncated": false}
```

`title` and `body` are exactly as the host reported them; a null or absent body
is `""`. `body` is capped at 64 KiB (UTF-8 bytes), cut on a character boundary,
and `body_truncated` is `true` when it was cut. The file is written atomically;
`findings.json` is unaffected. A consumer that holds no host credential should
refuse a `pr.json` whose `head_sha` differs from the head it is reviewing.

#### The review queue

Several reviews started at once can overload a host. With a limit set, `run` takes a place in a
first-come host queue before it starts any engine, and waits for it; it is never refused. The queue
is off by default, and then `run` takes no place and writes nothing to the queue directory.

| Setting | Environment variable | User config key (`review.`) | Default |
| --- | --- | --- | --- |
| Runs at once; `0` means no queue | `CLAGENTIC_LOADOUT_REVIEW_MAX_CONCURRENT_RUNS` | `max_concurrent_runs` | `0` |
| Seconds one call stays queued; `0` means until its turn | `CLAGENTIC_LOADOUT_REVIEW_QUEUE_CALL_SECONDS` | `queue_call_seconds` | none |
| Queue directory | `CLAGENTIC_LOADOUT_REVIEW_QUEUE_DIR` | `queue_dir` | `<user config root>/state/review-queue` |

The environment variable wins over the user config (`~/.config/clagentic/loadout/config.yaml`). A
repository cannot set any of them. A malformed number is refused with the value and its source
named, exit `3`: `run` and `queue hold` read both numbers, plain `queue` reads only the limit. The limit is separate from the one for
[full test runs](repo-test.md#concurrent-runs): a suite holds its slot far longer than a review, so a
shared number would make each wait on the other.

**Waiting.** The place is taken after the settings and inputs are checked and before the pull
request is read from the host, so a long wait leaves no stale head or expired token, and it is held
until the run's outcome is known. The wait counts against no limit of the verb or an engine. A
waiting run says on standard error that it is queued, with its position and the holders, again
whenever these change. A holder or waiter that is killed gives its place up with no manual step. If
the queue directory cannot be created or written, the run says so with the path and cause and goes
on without a place.

**A per-call limit.** A caller under a tool time limit that loadout cannot see sets the call limit
below it: a call that is killed loses its place, a call that ends itself keeps it. When the limit
passes, `run` exits `10` with result `resume`, its `position`, the `holders` and `waited_seconds`,
having made no host request. The identical command (same caller, profile, platform, repository,
pull request, run directory setting and delta base) run again within 120 seconds continues at the
same place with its first waiting time; after that the place is given up and the runs behind move
on. A kept place at the head of the queue holds it for up to those 120 seconds.

**`loadout-review queue`** prints one JSON object and changes nothing: `limit`, `limit_source`,
`directory`, `holders` (`run_id`, `repo`, `pull_request` or `label`, `started_at`) and `waiters` in
order (`position`, `run_id`, `repo`, `pull_request` or `label`, `seconds_waited`, `kept`). `limit`
is the one the reading process resolves.

**`loadout-review queue hold`** lets another program on the host use the same queue. It waits for a
place in arrival order with the review runs, prints one JSON line on standard output and holds the
place until its standard input closes. It starts no command; the program does its own work. A
program uses it like this:

1. Start `loadout-review queue hold` with a pipe as its standard input.
2. Wait for the line on its standard output. `{"result": "go", "held": true}` says a place is held.
3. Do the work.
4. Close the pipe. The call gives the place back and exits `0`.

The work's own children must not inherit the pipe: while any process holds its write end open, the
input is not closed and the place stays held until they end too. A program that is killed closes its
pipe, so its place is given back.

With the queue off, or its directory unusable, the line comes at once as `{"result": "go", "held":
false, "reason": "..."}` and the call ends the same way, so a caller needs one code path. `--label`
is the name the read-out shows (default: `hold`); `--key` is what a kept place is found by (default:
the current directory and the label). The call adds no time limit of its own. When the per-call
limit passes it prints the same `resume` object as `run`, which does not say to go on, and exits
`10`; the same call with the same key keeps the place. SIGTERM, SIGHUP and SIGINT end a waiting or
holding call and give the place back.

| Exit code | Meaning |
| --- | --- |
| `0` | the line was printed and the call ended: input closed, or a signal while holding |
| `3` | a queue setting is malformed |
| `10` | still queued when the call limit passed; the place is kept |
| `1` | usage error |
| `128+N` | signal `N` ended a call that was still waiting; no line was printed |

A process in another PID namespace cannot be seen as alive, so its ticket can be dropped and it
then waits without a place in the order; the slot itself is a kernel lock and still holds. Under a
[role layer](session-profile.md) the reviewer and security-reviewer roles are granted the queue
directory.

**Profiles** live in deployment config, keyed by name (default: the `--caller`
role). Loadout never names an agent or a model; the carrier is whatever argv you
configure.

```yaml
# ~/.config/clagentic/loadout/config.yaml
review:
  run_root: /var/lib/loadout/review-runs   # optional
  profiles:
    reviewer:
      carrier: ["my-review-cli", "--read-only"]   # argv list; prompt on stdin
      fallback: ["my-other-cli", "--no-tools"]    # optional
      carrier_model: some-model                   # optional display label
      fallback_model: other-model                 # optional display label
      rulebook: /etc/loadout/rulebook.md          # optional
      chunk_lines: 600
      timeout_seconds: 480
      fallback_timeout_seconds: 400
      max_attempts: 3
      parallel: 4
      escalation_round: 2                         # optional; 0 turns the churn breaker off
      churn_count: pr                             # optional; pr (default) or key (per rule and file)
      defect_class: true                          # optional; false: no defect classes (default true)
      guidance_in_comment: true                   # optional; false: no Class guidance section (default true)
      passes: 1                                   # optional; integer >= 1, independent passes of a full review (default 1)
      carrier_hosts: ["review.example.com:443"]   # optional; hosts the carrier connects to (host or host:port)
      carrier_state_roots: ["/srv/my-review-cli"] # optional; absolute directories the carrier writes
      fallback_hosts: ["other.example.com:443"]   # optional; the same for the fallback
      fallback_state_roots: ["/srv/my-other-cli"] # optional; the same for the fallback
```

The repo-level config (`.clagentic/loadout/config.yaml`, same
`review.profiles.<name>` shape) may override only `chunk_lines`,
`timeout_seconds`, `fallback_timeout_seconds`, `max_attempts`, `parallel`, and a
`rulebook` path that stays inside the repository (a repo-level rulebook is
refused outright when no repository root can be resolved to confine it to; only
a user-level rulebook may be an arbitrary host path, and a repo-level
`rulebook: null` is ignored with a warning rather than dropping the user-level
one). A repo-level `carrier` or
`fallback` is ignored with a warning: those keys name a command this process
executes, and a cloned repository must not choose it (the same goes for the
`carrier_model` and `fallback_model` labels, which are never passed to the
command: they only let a posted verdict name the model that answered). Repo-level numbers are
clamped with a warning: `parallel` at most 16, `max_attempts` at most 10,
`timeout_seconds` and `fallback_timeout_seconds` at most 3600, `chunk_lines` at
least 50. Values in the user-level config are not clamped. A repo-level config
file that cannot be parsed is ignored with a warning on stderr. `escalation_round`
and `churn_count` (see [Churn breaker](#churn-breaker)) are deployment-only: a
repo-level value is ignored with a warning, since a repository under review must not
be able to switch the breaker off or change what it counts. `defect_class` and `guidance_in_comment` (see
[Defect classes and class guidance](#defect-classes-and-class-guidance)) are
deployment-only for the same reason, and so is `passes`. The four engine access keys
(`carrier_hosts`, `carrier_state_roots`, `fallback_hosts`, `fallback_state_roots`) are
deployment-only too: they widen a session's sandbox, so a repo-level value is ignored
with a warning on stderr. `loadout-session` reads them; `loadout-review` itself does not.

**Passes.** `review.profiles.<name>.passes` (an integer of 1 or more, default **1**) is how
many independent passes `run` makes of a full review. Pass 0 is keyed exactly as the single
pass always was, so a cache built before this setting stays valid and a default review is
byte-for-byte what it was; every later pass adds its index to the chunk resume key, so it
keeps its own `state-<key>` directory under the run directory and its chunks are sampled again
rather than replayed from pass 0. The passes run one after another, each chunk of a pass still
running in parallel; the stages of pass N (N above 0) are named `pass-N-chunked` and
`pass-N-chunk-<i>`. The findings of all passes are joined by the same merge that joins the
chunks of one pass (same file, line, rule and message is one finding; copies that state
different facts are all kept for the evaluator), and the verdict is computed once, over the
union. `findings.json` of a multi-pass run gains `passes_total`, `pass_chunks` (the chunk
records of the passes after the first, which `engines` counts), a `stability` block, and on
each finding `passes_seen` and `passes_total`. The stability block says whether every pass
blocked on the same findings and lists those only some passes raised:

```json
"stability": {"passes_total": 2, "stable": false,
              "seen_in_some_passes": [{"file": "a.py", "line": 3, "rule_id": "R1",
                                       "message": "...", "passes_seen": 1}]}
```

`post` carries the block into the fence beside `engines`, each finding's pair into
`evaluated_findings`, and says so in the comment (a `passes:` line, and `raised by N of M
passes` under a finding). Stability is reported, never a merge rule: the merge gate reads the
fence as it always has. A delta review is one pass whatever the setting, since it accounts for
the findings a prior review left open. Such a fence is `fence_schema_version` **9**, stamped
only when `passes_total` is above 1 (see the compatibility table); the review record
(`loadout-record review`) gains `passes_total` and `stability`, and
`passes_seen`/`passes_total` on each evaluated finding, at record `schema_version` 2.

**Staged inputs.** `post` takes no path for any of its input files. Run `stage-inputs`
first, with the file flags the post is built from; `post` then reads those inputs from the
set that step staged and nothing else. Where this document says `post --findings`,
`post --dropped`, `post --scanner-input`, `post --spec-coverage`,
`post --reject-justification-file`, `post --state-file` or `post --resolved-findings`, it
means the input of that name staged by `stage-inputs`. See "Staged review inputs" below.

**`post`** stages the findings and posts them through the existing
`loadout-review-post` structured-findings route (`--verdict-findings`), so the
comment body — header, one bullet per finding, and the `review-result` fence — is
constructed entirely by the tool. There is no free-form body input. `--findings`
is the file `run` wrote (or a bare JSON array of findings plus `--head-sha`); the
agent may edit it to drop findings it judged wrong. `post` refuses before
posting when the PR head is no longer the head the findings were produced for
(exit **31**; the live head is read once up front and again immediately before
the post, on both platforms), when `--status clean` contradicts the computed outcome
(a clean status over a computed BLOCKED, DEGRADED or STALE outcome is refused, naming
both; exit **32**), or when the file is for another PR or malformed or not UTF-8
(exit **32**; a severity outside `blocking|nit|praise` in a hand-edited file is
refused). The verdict that is posted is the computed one, not `--status` and not
anything the findings file says about its own outcome: see
[Computed verdict](#computed-verdict). After the post, the landed comment is read back and its
fence re-parsed field for field; the JSON result carries `verified_by_login` and
`verdict_block_verified`. A failed post exits **30**: the result is reported as
`posted` only when the read-back returned a comment id and
`verdict_block_verified` is true, so an inner post path that exits 0 with an
unparseable result, a null comment id, or an unverified fence is a failure (the
landed comment is unverified). On a non-zero inner exit its output is echoed to
stderr. The head is read once more after the post: because the late re-read
cannot close the GitHub race, a landed verdict whose head has since moved is
reported as `posted_head_moved` (exit **31**, with `current_head_sha`) rather
than `posted`; the comment stays, and the review must be run again. A failed
closing read leaves `posted` with `head_recheck` `unavailable`; otherwise
`head_recheck` is `current`. The result also carries `comment`: `created` when
this call posted a new comment, or `reused` when an earlier comment by the same
identity with an identical body already existed and was returned instead of
posting again (then `reused_from_created_at` holds that comment's `created_at`,
and `verified_id` is the earlier comment's id). `comment` is independent of
`result`: it is present on every path that has a verified comment, including
`posted_head_unconfirmed` and `posted_head_moved`, and `result` and the exit
code are unchanged by it. A Forgejo post always reports `created`. The same
`comment` field is on the `loadout-review-post` result. With a findings file written by `run`, a `--head-sha` that differs from
the file's recorded head is refused (exit **32**).

**Reviewer evidence in the posted comment.** A finding may carry an optional
`failure_sequence` string: the concrete steps that trigger the defect and the
damage that results. The chunk prompt asks for it on blocking findings, `run` keeps it
when it is a non-empty string (cut to 600 characters), and `post` renders it under
the finding's bullet and copies it into the fence as `failure_sequences`. A finding
without it posts exactly as before. `post --dropped <file>` takes the candidates the
reviewer examined and dropped (an array, or an object with a `dropped` array, of
`file`, `line`, `rule_id`, `message`, `reason`, and an optional `read_at`: the
revision the reviewer read the file at) and renders a `Dropped candidates`
section, counted in the header (`clean (0 finding(s), 2 dropped)`) and copied into
the fence as `dropped`; a dropped candidate is never a finding and never changes the
verdict. See "Read-at-head staging and drop proof" below for `read_at` and `proven`. When `--findings` is a `run` output, `post` also states, from the run's own
record, the range (`range: <base>..<head>`, or `range: since <sha>` for a delta
review) and the engine that answered (`engine: carrier`, or
`engine: fallback: <model>, reason usage_limit`, the model coming from the profile's
`fallback_model` label), with machine-readable `range` and `engines` in the fence.
These evidence fields never raise the fence schema version, and the merge gate does
not read them. They are derived, so `--state-file` may not carry them.

**Scanner results.** `post --scanner-input <file>` takes the results of the scanners
that examined the reviewed head (see [scanner-input.md](scanner-input.md)). `post` is
the step that ingests them: it classifies every hit against the diff it reads from the
host at the live head, which it has just confirmed is the reviewed head, so nothing in
a findings file, a `run` output, a dropped file or the scanner file can set the
classification. A hit on a line of a file the diff shows that the change adds becomes a finding
(`file:line:scanner.rule`); so does a hit anywhere the diff does not show (an unlisted
or deleted file). Both block unless listed in `--dropped`. A hit on a line of a shown file
that the change did not add is listed under `Scanner hits outside the changed lines` and
in the fence as `outside_range`, and takes no part in the verdict. Each scanner's status goes into the fence as `scanners_run`.

The `post` result carries `scanner_coverage`: `{"complete": bool, "not_run": [{"scanner",
"status", "reason", "required"}]}`, listing each scanner that did not run (`failed`,
`not_invoked`, or `not_applicable` without a reason) and each required scanner with no report
(status `missing`). The comment header names them on one line, `scanners not run: ...`, and
adds no line when every scanner ran. It is a report: it changes no outcome and no fence field.

#### Clearing your own finding

A reviewer that blocked a pull request can answer its own finding at the same head, for example
once the author has supplied the record it asked for, without a new head and without an
operator ruling.

`loadout-review open` is read-only. It prints the findings the role's own posted fences leave
open at the pull request's current head, one object each: `id` (the value `--clear` takes),
`rule_id`, `fingerprint` when the fence stated one, `head`, `comment_id` (the comment that holds
it open) and, from that fence's `evaluated_findings`, `file`, `line` and `message`. The fences
on the pull request are the store the ids live in; only comments by the role's own login at
this head count, and a finding a later fence of the role cleared is not listed.

`loadout-review post ... --clear <finding-id> <reason>` adds a clearance to the posted fence.
Each request is checked before anything is posted, and a failed check exits **32** with nothing
posted: the id must be open for this role at this head (`open` lists them), the reason must be
non-blank (state the evidence), the id may be named once, and this review must not hold the same
finding open itself. The clearance is written into the fence as a `cleared_claims` entry
(`id`, `head`, `evidence`, and the open finding's `fingerprint` when it had one); like the rest of
the findings state it is rendered by the tool inside the fence, and the merge gate prints it. It is not a `by_design` ruling and it creates no
disposition. A clearance reaches nothing of another reviewer's, nothing at another head and
nothing the role did not hold open.

What a clearance is worth to the merge gate is decided there, from the base branch's repo
profile: see [Reviewer clearance](merge-authority.md#reviewer-clearance).

#### `--resolved-findings` — caller rulings on prior findings

Optional on both `run` and `post`. A caller that knows a prior finding no longer
applies (an orchestrator ruling) passes a file; absent, nothing changes beyond the
re-judging above. The file is opaque caller input; nothing in it names a caller.

**File schema.** Top level: a JSON array (anything else is refused, exit **32**).
Each entry is one of:

| entry | meaning |
| --- | --- |
| `"<ref>"` | shorthand for `{"id": "<ref>"}` |
| `{"id": "<ref>", "reason": "<text>"}` | matches a finding by id **or** fingerprint |
| `{"fingerprint": "<fp>", "reason": "<text>"}` | matches a finding by fingerprint only |

An object has exactly one of `id` and `fingerprint`, plus optional `reason`; any
other field is refused (exit **32**). `id`, `fingerprint` and `reason` are
non-empty single-line strings without fence syntax; a `fingerprint` must be a
well-formed `fp2:<16 hex>` value. `reason` defaults to `resolved by the caller`.

**Matching rule.** Exact string equality. A finding's *id* is its locator,
`<file>:<line>:<rule_id>`, with `line` as the finding was reported (for `run`, its
prior location). A finding's *fingerprint* is its optional `fingerprint` field. An
`id` entry matches either; a `fingerprint` entry matches the fingerprint only.
A fingerprint is a link hint, so one entry resolves every finding that shares it.
When several entries name one finding, the first supplies the `reason` and none of
them is reported unknown.

**Where it applies.** `run` matches against the prior open findings
(`--prior-findings`); a matching finding is not shown to the reviewer, not carried,
and recorded in `resolved` with `by: "caller"`. `post` matches against the
findings in `--findings`: a match is removed from the posted findings (so
`--status clean` is allowed when only it was blocking) and added to `resolved`.
An entry that `run` already applied is not reported unknown by `post`.

**Unknown entries.** An entry that matches no finding is warned about on stderr
(`loadout-review: warning: resolved-findings entry '<ref>' matches no prior
finding; ignored`) and ignored; the exit code is unchanged. `run` also lists the
refs in its stdout result as `unknown_resolved_findings`. A full-diff review has no
prior findings, so every entry is unknown there.

#### Fields added by re-judging and caller rulings (additive only)

No field was removed, renamed or retyped, and no exit code changed.

`findings.json` (the file `run` writes). This verb writes no `judged.json`; a
caller's judged file that copies `findings[]` into a bare array keeps any
`prior_line`, which `post` ignores, and loses the document-level `resolved` list
unless the caller passes it on (`post` reads `resolved` only from a `run`
output). The
four count/list fields below are present only when `mode` is `delta` (a full
review's file is exactly as before); `prior_line` appears only on a kept finding:

| field | type | meaning |
| --- | --- | --- |
| `prior_open_count` | integer | prior open findings (non-praise) this run answered for |
| `kept_count` | integer | re-judged findings still open: restated by the reviewer, or neither restated nor resolved |
| `resolved_count` | integer | length of `resolved` (reviewer plus caller) |
| `resolved` | array of resolved entry | the prior findings closed this round; `[]` when none |
| `findings[].prior_line` | integer, optional | on a kept finding only (restated or left open): the line the prior finding had at the prior head. A finding left open carries `chunk` 0 |

The existing `carried_count` keeps its meaning. A resolved entry (also the item of
the fence's `resolved` list):

| field | type | allowed values |
| --- | --- | --- |
| `file` | string | path of the prior finding |
| `line` | integer >= 1 | its prior location (line at the prior head) |
| `rule_id` | string | rule it was raised under |
| `message` | string | what it claimed |
| `by` | string | `reviewer` (re-judged; its id was named in the reply's `resolved` list) or `caller` (ruled by `--resolved-findings`) |
| `reason` | string | the caller's reason; required when `by` is `caller`, omitted for `reviewer` |
| `fingerprint` | string, optional | the prior finding's fingerprint, when it had one |

```json
{"prior_open_count": 3, "carried_count": 1, "kept_count": 1, "resolved_count": 1,
 "resolved": [
   {"file": "src/sync.py", "line": 86, "rule_id": "R1",
    "message": "unguarded write", "by": "reviewer"}],
 "findings": [
   {"file": "src/a.py", "line": 40, "rule_id": "R2", "severity": "blocking",
    "message": "still wrong", "chunk": 1, "prior_line": 31}]}
```

`run`'s stdout result gains, in a delta run, the same `prior_open_count`,
`kept_count`, `resolved_count` and `resolved`; and, whenever `--resolved-findings`
was given (delta or not), `unknown_resolved_findings` (array of string, `[]` when
every entry matched).

The `review-result` fence (and the machine fields of `loadout-review-post`'s staged
body) gains one optional evidence field, `resolved`: the array of resolved entries
above, validated like `dropped` (unknown fields refused). It never raises
`fence_schema_version`, holds no finding open and the merge gate does not read it.
The posted body shows them in the header count (`blocking (1 finding(s), 2 resolved)`)
and in two sections after the bullets:

```
Resolved (1):
- src/sync.py:86 [R1] unguarded write

Resolved by caller (1):
- src/b.py:12 [R3] stale note (reason: refuted by the owner)
```

```json
"resolved": [
  {"file": "src/sync.py", "line": 86, "rule_id": "R1", "message": "unguarded write", "by": "reviewer"},
  {"file": "src/b.py", "line": 12, "rule_id": "R3", "message": "stale note",
   "by": "caller", "reason": "refuted by the owner"}]
```

`resolved` is derived by `post` from the run record and `--resolved-findings`, so
`--state-file` may not carry it.

**Per-PR rulings.** When a ruling registry is configured, `run` and `post` apply the rulings
recorded for the PR they review, and `post` carries each finding's fingerprint in the
fence's `evaluated_findings` so the merge gate can match the same ruling. `evaluate` takes
`--repo` and `--pr` for the same purpose. See
[review-evaluator.md](review-evaluator.md#per-pr-rulings).

**Class rules evidence.** The repo profile's class rules reach the reviewer as a
"Repository class rules" section of each chunk prompt. The prompt itself is not kept, so
a run records what was sent, additively (no existing field changes; the merge gate, the
evaluator and the verdict do not read it):

| where | field | meaning |
| --- | --- | --- |
| each chunk record, and `chunks[]` in `findings.json` | `class_rules` | present only when the chunk's prompt carried the section: `classes` (array of class names stated, in the order `released-tool`, `internal`), `sha256` (hex digest of the exact section text sent), `chars` (its length). Absent when no section was sent: no profile, a missing, invalid or unreadable profile, or no files |
| `run` stdout | `class_rules` | run summary: `chunks_with_section` (integer) and `classes` (union over chunks, same order); `0` and `[]` when no chunk carried the section. `findings.json` keeps its top-level fields; its `chunks[]` entries carry the per-chunk value above |

The carrier and the fallback engine are handed the same prompt, so either records the
same digest. A delta run records it for each delta chunk. A resumed chunk keeps its
recorded value; the class rules are part of the resume key, so a changed section re-runs
the chunk instead of reusing a stale record. A reused record saved by an earlier release,
before this field existed, takes the value of the section computed for the current run
(the resume key guarantees it is the same text) and is saved back with it.

```json
"chunks": [{"index": 1, "engine": "carrier", "files": ["src/mod.py"],
  "class_rules": {"classes": ["released-tool"], "sha256": "9b1c...e4", "chars": 612}}],
```

and, in the `run` stdout result:

```json
"class_rules": {"chunks_with_section": 1, "classes": ["released-tool"]}
```

A run with no valid profile reports `"class_rules": {"chunks_with_section": 0, "classes": []}`
on stdout and no per-chunk `class_rules`.

**Failure diagnostics.** When no engine can answer a chunk, the blocked result carries
each engine's saved stderr path (`carrier_stderr_file`, `fallback_stderr_file`;
`stderr_file` is the engine tried last), and a fallback that itself fails reports its
own error with the carrier's failure as context. Saved stderr lives in the run
directory's `carrier-logs/`, created at mode 0700 with files at 0600, and an engine's
output is read through a bounded tail, so memory stays flat however much it writes.

#### Churn breaker

A review that blocks round after round is usually a design problem, not a fix
problem, whether it names the same finding each time or a new one each time (a fix
that causes the next finding). The breaker counts those rounds and, from a
configured round, hands the caller a brief for the next attempt; one round later it
asks the caller to stop and offers a choice. It is advisory output: it adds fields to
the `post` result and to the `churn` verb, never refuses a post, and is not read by
`loadout-merge`. The decision is the project lead's; loadout only offers the options.

**Setting.** `review.profiles.<name>.escalation_round`, in the user-level config only
(the profile is `--profile`, default the `--caller` role). An integer from 0 to 10;
default **2**; **0** turns the breaker off. Anything else (a negative number, above
10, a float, a string, a boolean) is a profile error naming the value: `post` exits
**3** before it posts. A repo-level value is ignored with a warning.

`review.profiles.<name>.churn_count`, also user-level only, chooses what a round
count means: `pr` (the default) counts every distinct blocked head the role posted
on the pull request, whichever findings it blocked on; `key` counts, per
`(rule_id, file)`, the consecutive rounds that key stayed blocking. Any other value
is a profile error naming `churn_count` (`post` exits **3** before it posts); a
repo-level value is ignored with a warning.

**Behaviour change.** `pr` is the default, so a deployment that sets
`escalation_round` (or leaves it at its default of 2) now gets the brief and the stop
on PR-wide blocked rounds, not only on a repeated key. The output stays advisory:
nothing is refused and `loadout-merge` does not read it. Set `churn_count: key` for
the previous behaviour.

**Ledger.** The role's own earlier verdict fences on the pull request, read from the
host's comment listing. Only comments whose author is the posting role's login count:
for `post`, the login the host reported for the comment just posted; for `churn`, the
role's login as resolved for the platform (see `loadout-reviewer-login`). A *round*
is one distinct `head_sha`, in post order; several fences at one head count once, as
the last of them. A *key* is `(rule_id, file)`. The fields read from a fence are
`pr_number`, `head_sha`, `review_status`, `findings_open[].id` and `.rule_id`, and
`evaluated_findings[]` / `failure_sequences[]` (`file`, `line`, `rule_id`) to join
each `findings_open` id to its file. A key churns when it is blocking in consecutive
rounds that end in the current one. A round in which it is absent ends the chain,
and so does a fence whose blocking keys cannot be read; a comment with no fence, or
with a fence for another pull request, is not a round. Undercounting is the safe
direction, so every ambiguity reads as "not blocking".

**Levels.** With N the `escalation_round`, the round count is the number of blocked
heads the role posted on the pull request (`churn_count: pr`, the current head
included, which must itself block; a fence that cannot be read is not counted) or the
rounds of the highest-round key (`key`):

| level | when | output |
| --- | --- | --- |
| `none` | N is 0, or the count is below N | no brief, no options |
| `brief` | the count is exactly N | net delta and the 8-step brief |
| `stop` | the count is more than N | the same, led by a stop line, and the options |

Past the stop (a count above N+1) the stop at round N+1 was not taken: `stop_skipped`
is `true` and the stop text gains the line `The stop at round N+1 was not taken. This
is the second instruction to stop.`

**Output.** `post` adds `churn` to its result JSON, and `churn` prints it under
`"churn"` beside `result`, `pr_number`, `reviewer_login` and the `head_sha` of the
role's last fence (null when it has none). Every key below is always present:

```json
"churn": {
  "escalation_round": 2,
  "keys": [{"rule_id": "R1", "file": "src/a.py", "rounds": 2, "heads": ["<sha>", "<sha>"]}],
  "level": "none | brief | stop",
  "net_delta": {"from_head": "<sha>", "to_head": "<sha>",
                "files": [{"path": "src/a.py", "added": 3, "removed": 1}]},
  "brief": "<text>",
  "options": ["simplify", "ship", "continue"]
}
```

At the brief and stop levels the object also carries `rounds`, one entry per blocked
round, oldest first, and `stop_skipped` when it is true:

```json
"rounds": [{"head_sha": "<sha>", "blocking_count": 2,
            "by": {"<defect_class or rule_id>": 1, "<group>": 1},
            "fix_delta": {"added": 3, "removed": 1}}],
"stop_skipped": true
```

`by` counts the round's blocking keys by the finding's `defect_class` when it states
one, else by `rule_id`. `fix_delta` is the change from the previous blocked head to
this one, read from the host's compare; it is null, with `fix_delta_unavailable`
stating why, for the first round and for any pair the host cannot compare. A failed
compare never fails the post. Below the brief level none of these fields is present.

`keys` lists the keys with at least two rounds (one, when N is 1), most rounds first.
`net_delta` is the change from the first head of the deciding key's chain (under
`pr`, the first blocked head) to the current head, per file, read from the host's range diff; `brief` is null and
`options` is `[]` below the brief level, and `options` is `[]` at the brief level.
When the delta cannot be read (the host cannot compare, the read fails, or the
history was rewritten so the current head is not a fast-forward of the chain's first
head) `net_delta` is null and `net_delta_unavailable` states why; the brief is still
given. When the pull request's comments cannot be read, `post` still succeeds and
`churn` is the none-level object with `ledger_unavailable` stating why; the `churn`
verb exits **5**. Nothing about the churn is written into the posted comment or its
fence.

**The brief.** Fixed text. At the stop level it is led by `STOP. Do not start another
fix round yet. The project lead decides what happens next, and chooses one of:` and
the three options (`simplify`: cut the change back to the smallest design that meets
the spec; `ship`: accept the remaining findings as known and merge what is there;
`continue`: make one more attempt, following the brief). Then a line naming the rule,
file and round count, and the eight steps:

1. Restate the brief. With `--spec-hash` on `post` (or on `churn`) this step quotes the
   sealed spec's goal and scope; without one it says no sealed spec was given and
   asks for the task description to be restated.
2. Classify each finding as in-spec, fix-caused (introduced by an earlier fix in this
   change) or out-of-spec.
3. Re-architect rather than patch: a finding that returns after a fix means the design
   is wrong at that point, so change the design instead of adding another guard.
4. Add no new mechanism (flag, layer, retry or special case) without stating what
   requires it that the existing code cannot do.
5. Fix the class once: find every site with the same defect shape and fix them
   together with one shared change. When the deciding key's finding names a class,
   the brief quotes its `defect_class` (and `class_fix`) under this step, labelled
   as the reviewer's own statement to check against the code.
6. Send out-of-spec findings to the roadmap as follow-ups; do not fix them in this
   change.
7. Write test fixtures as rows of one table, not as copies of a test body.
8. Do not call a failure flaky without a reproduction; record the reproduction with
   the claim.

**`churn`** is the same computation on demand, for a caller that did not run the post:
read-only, bound to `--caller` like every verb, and it takes the role's last fence as
the current round. Exit codes: **0** computed, **1** usage, **3** profile invalid or
the role's login not resolvable, **4** wrong platform, **5** comments not readable,
**7** caller/attested-identity mismatch, **33** `--spec-hash` not in the specs store.
The fields and exit codes are additive; no existing field or code changed.

### Read-at-head staging and drop proof

A reviewer that cites a file needs a source for the file at the reviewed head, and a
record of whether each candidate it dropped was read there. Three subcommands of
`loadout-review` provide the source and the check; none refuses a review, gates a
verdict or changes a merge outcome.

**`stage --repo <owner/name> --pr <n> --out <dir>`** reads the PR through the host
API (no checkout, worktree or fetch), pins the head SHA the host reports at the time
of the call, and writes under `<dir>` the head version of every changed file that
exists there, read-only, each at its repository path. `<dir>` must not exist or be an
empty directory; otherwise nothing is written and the exit code is **64**, with the
resolved path in the message. A manifest, `.loadout-review-stage.json`, is written in
`<dir>`:

| Key | Content |
| --- | --- |
| `schema` | `loadout-review-stage/1` |
| `repo`, `pr`, `platform` | the pull request, `repo` as given (a name that starts with a dot, as in an org profile repository, is accepted) |
| `head_sha`, `base_sha` | the head as the host reported it, and the range base |
| `dir` | the resolved directory |
| `files` | `[{path, sha256}]`, the sha256 of each written copy |
| `deleted` | `[{path, reason}]`, files the pull request removes |
| `missing` | `[{path, reason}]`, changed files with no copy: binary content, a failed read, an absolute path or one with a `..` segment (never written outside `<dir>`) |
| `staging_gap` | present only when the host's own changed-file count differs from `files` + `deleted` + `missing`, or when no copy was staged: `{reason, staged, accounted, host}` |

Standard output is one JSON object with `manifest` and `head_sha` (and `staging_gap`
when present). A gap, like a missing file, is reported and the exit code stays **0**;
`5` means the host could not be read. `stage` takes `--caller`, `--platform`,
`--repo-path` and `--git-host-base-url` like `run`. The host's changed-file listing is
one page on both platforms, so a pull request with more files than a page shows a
`staging_gap`.

**`teardown --manifest <path>`** removes the copies the manifest lists, the manifest
and its directory (files in the directory the manifest does not name are left and
listed under `remaining`). A second call exits **0** and reports `already_gone`. A file
that is not a stage manifest, or a manifest whose recorded `dir` is not the directory
that holds it, removes nothing and exits **64**. It is offline and binds no caller.

**`check-drops --manifest <m> --dropped <d> [--findings <f>]`** is a report. For each
entry of the dropped file it says, by position and `file:line:rule_id`, whether the
drop is proven: `read_at` equals the manifest's `head_sha` and the file has a copy or
is in `deleted`. An unproven entry carries one reason: `no read_at`, `read at another
revision (<sha>)` or `no head copy`. `gaps` lists the manifest's `missing` files and
every dropped or finding file the manifest neither holds nor records as deleted. The
exit code is **0** whatever the outcome; **64** only for an unreadable or malformed
manifest, dropped file or findings file (the message names the resolved path and the
parse error). It is offline and binds no caller.

**`post` and `read_at`.** `post --dropped` records, on every dropped entry in the
fence, `read_at` (the string given, or null) and `proven` (true only when `read_at`
equals the reviewed head; computed by `post`, a `proven` in the file is replaced). A
`read_at` that is not a full SHA is recorded as given and is unproven. The comment
marks an unproven drop (`[unproven: read at <value>]` or `[unproven: no read_at]`)
and stderr names it by `file:line:rule_id`. The drop is kept, the verdict and the exit
code are those of the same post with every drop proven. A fence whose dropped entries
carry either key is `fence_schema_version` **10**, a superset of version 9 (a reader
below it refuses the unknown keys); a fence whose entries carry neither keeps the
version it had.

**`loadout-merge` and unproven drops.** For each reviewer fence it checks, the merge
prints a `NOTICE` for every dropped entry whose `proven` is false (reviewer,
`file:line:rule_id`, the revision it was read at or `no read_at recorded`), repeats
them as `unproven_drops` in its result and as an `Unproven drops` row of the
merge-completion attestation. An entry from a fence written before these keys existed
has no `proven` key and is not reported. No gate outcome depends on any of it.

### Applying drops and keeping evidence

Two more offline subcommands of `loadout-review` carry a reviewer's judgement to
`post` and keep a review's files. Neither reads a host or binds a caller, and neither
refuses a review or a verdict: the only refusal is exit **64** for an unusable input,
with nothing written.

**`apply-drops --findings <f> [--records <r> | --record <text> ...] [--records-out <p>]
--judged-out <p> --dropped-out <p> [--scanner-input <s>] [--manifest <m>]
[--coverage-out <p> --reject-reason-out <p>] [--withheld-out <p>]`**
reads the findings document `run` wrote and the records, given as a records file (UTF-8
text with one record per line, blank lines ignored) or inline, one record per repeatable
`--record <text>` argument in the same grammar:

| Record | Meaning |
| --- | --- |
| `drop <id> <reason>` | drop a finding (`<id>` is its zero-based position in the `findings` array) or a scanner hit (`sN`, the 1-based number of the hit in `--scanner-input`: scanners in file order, hits in each scanner's order) |
| `withhold <id> <dropped\|open> <reason>` | keep a candidate out of the posted comment (`<id>` as for `drop`). See "Withholding a candidate" below |
| `add <file>:<line> <rule_id> <facts> <message>` | add a finding the run did not raise. See "Adding a finding" below |
| `tag <n> <in-spec\|out-of-spec\|fix-caused>` | spec mode: the tag of kept finding `<n>`, or of added finding `aN` |
| `cover <criterion-id> <met\|unmet>` | spec mode: the coverage of one criterion |
| `reject <text>` | spec mode: reject the docs-only justification, in one line (the check `post --reject-justification` applies) |

Only the leading fields are split off. The rest of the line is stored as a string, byte
for byte, and never reaches a shell, `eval` or a template, so a reason may hold quotes,
braces, `$(...)` or backticks. No records is valid, whether an empty records file or
neither flag: the run writes the judged findings unchanged and lists the scanner hits
with their `sN` ids.

The inline form needs no file written beforehand, and a `--record` value is argv of one
command, never read by a shell. A blank `--record` is ignored as a blank line is. A
`--record` value holding a newline or a carriage return is unusable (exit **64**, naming
the argument number): give each record as its own argument. `--records` together with
`--record` is a usage error (exit **1**, naming both flags). `--records-out <p>` writes
the records used, atomically: the records file's text byte for byte, or the inline
records one per line. It is written only when every input is usable, so a refusal creates
or changes nothing. The file form is unchanged.

The reason of a `--record 'withhold ...'` is an argument of the command: other local users can
read it while the command runs, and a shell may keep it in its history. Write there no text of
the candidate, only a short reason or where the ruling is recorded. The records file form
(`--records`) keeps it off the command line.

`--coverage-out` turns spec mode on and is given together with `--reject-reason-out`
(else exit 1). In spec mode every kept finding needs exactly one `tag`, at least one
`cover` record is required (`post` checks the criterion ids against the spec), and a
`tag`, `cover` or `reject` record outside spec mode is refused.

Outputs, each replacing an earlier file at its path atomically:

- **judged** (`--judged-out`): the findings document with the dropped and withheld findings
  removed and every other key unchanged, the added findings after the kept ones, plus `spec_tag`
  on each kept or added finding in spec mode. Give it to `post --findings`.
- **dropped** (`--dropped-out`): `[{file, line, rule_id, message, reason}]` for each
  dropped finding and hit, in record order, the message collapsed to one line, plus
  `read_at` (the manifest's `head_sha`) on every entry when `--manifest` is given. Give it
  to `post --dropped`.
- **withheld** (`--withheld-out`, required with a `withhold` record): an array of the withheld
  candidates, each with every field it had, its `state` and `reason`, `scanner` for a hit, and
  `read_at` when `--manifest` is given; empty when there are none. A withheld candidate is
  never in the dropped entries. The file is readable by its owner only (mode `0600`), and so
  is the `--records-out` file when the records hold a `withhold`. With at least one withheld,
  the judged findings also carry `withheld_digest`, the sha256 of the withheld file as
  written; with none that document has no such key.
- **coverage** (`--coverage-out`): `[{criterion, status}]` in record order, the file
  `post --spec-coverage` takes.
- **reject reason** (`--reject-reason-out`): the `reject` text, for `post
  --reject-justification-file`. A file left at that path by an earlier run is removed
  when the records hold no `reject` record.

Standard output is one JSON object: `result` (`written`), the output paths, the drop counts,
`withheld_counts` (`dropped` and `open`), `withheld` (the entries in full), `added` (each added
finding with its `aN` id, and `withheld: true` on one withheld), `read_at` (or null)
and `hits`, every scanner hit with its `sN` id, `scanner`, `file`, `line` and `rule_id`. Exit
**64** names the line number (or the path, or for an inline record the `--record` argument
number) of an unreadable or malformed file, an unknown record, an id that names no finding or
hit, an id dropped or withheld twice (or both), a `withhold` without its state or reason,
without `--withheld-out` or on a bare findings array, a tag on a dropped or withheld finding,
a kept or added finding with no tag, or a spec record outside spec mode. The refusals of an
`add` record are under "Adding a finding". A findings document that states `withheld_digest`
takes no further pass, with records or without, so that the withheld file is never emptied.

**Adding a finding.** A defect the reviewer finds by reading the code, which the run did not
raise, is added with `add`. It states facts, not a severity: the verdict is computed from them,
here and again at the merge gate.

```
add src/orders.py:12 RULE-1 category=correctness,reachable=yes,attacker_precondition=none,confidentiality=none,integrity=partial,availability=none,durability=durable the total is lost when the call is retried
```

`<file>:<line>` is split at the last colon and the line is 1 or more. A path that holds
whitespace cannot be named in this grammar. The message is the rest of the line and is not
blank. `<facts>` is one word without whitespace, `name=value` pairs joined by commas:

| Name | Values |
| --- | --- |
| `category` (required) | `injection`, `authn_authz`, `secrets_exposure`, `crypto`, `deserialization`, `ssrf`, `path_traversal`, `input_validation`, `supply_chain`, `ci_workflow`, `data_exposure`, `resource_exhaustion`, `concurrency`, `error_handling`, `correctness`, `api_contract`, `performance`, `maintainability`, `test_gap`, `other` |
| `reachable` | `yes`, `no`, `unknown` |
| `attacker_precondition` | `none`, `can_open_pr`, `can_merge`, `has_host_access`, `unknown` |
| `confidentiality`, `integrity`, `availability` | `none`, `partial`, `full`, `unknown` |
| `durability` | `durable`, `ephemeral`, `unknown` |
| `cwe` (optional) | like `CWE-79` |

A fact left out, other than `category` and `cwe`, is stored as `unknown` and scored as the worst
case, so leaving one out never makes a finding milder. The added findings are `a1`, `a2`, ... in
record order; `tag a1 <tag>` and `withhold a1 open <reason>` take those ids. Each enters the
judged findings with `reviewer_added: true`, no severity and no fingerprint. A bare findings
array takes an `add` too.

`apply-drops` refuses (exit **64**) an `add` without `category`, with a name or value outside the
table or a name twice, without a line or with a blank message; one with the same file, line,
rule id and message (runs of whitespace counted as one space) as any candidate of the run, kept
ones included (the run already raised it: to state other facts, drop that candidate and add it
in other words), or as another `add`; one at the file, line and rule id of a hit in `--scanner-input`
(its finding would stand in its place: judge the hit itself); `drop aN` and
`withhold aN dropped` (leave the `add` out instead); and an `aN` that names no `add`.

`post` checks the line against the diff the host serves for the reviewed head: it must be one
the diff shows on the new side inside a hunk, added or unchanged, which is what a review run
gives its engine. Otherwise, or when the diff does not list the file, nothing is posted (exit
**32**, naming the file and line); a diff that cannot be read stops the post too. A defect
caused by a deleted line is pointed at by a shown line next to it. `post` computes the
fingerprint from the text of the line, ignoring one written into the findings file, and from
then on the finding is treated like one of the run. The comment prints `added by the reviewer`
under it, and its `evaluated_findings` entry carries `reviewer_added: true`
(`fence_schema_version` 12, stamped only then). Neither the evaluator nor the merge gate reads
the mark.

Limits: a `--resolved-findings` entry matches an added finding of the same post by
`file:line:rule_id`, not by fingerprint, which is computed later. A judged findings file that
holds an added finding cannot be given to `run --prior-findings`, which needs a severity on
every finding; a delta review takes the previous verdict's head with `--prior-head-sha`.

A finding whose detail must stay private: when its place may be public, give it a neutral
message; when it may not, add it and withhold it as open in one call (`add ...` with
`withhold a1 open <reason>`). Its place is then not checked against the diff, because nothing of
it is posted, and everything under "Withholding a candidate" applies to it. An inline `--record`
can be read by other local users while the command runs, so the text of a private one goes in by
the records file (`--records`).

**Withholding a candidate.** Three records remove a candidate from the findings; they differ
in what the public comment says.

| Use | When | The comment shows | The verdict |
| --- | --- | --- | --- |
| `drop <id> <reason>` | ruled out, and both the candidate and the reason may be public | the candidate and the reason, under `Dropped candidates` | unchanged |
| `withhold <id> dropped <reason>` | ruled out, and its text must not be posted | a number | unchanged |
| `withhold <id> open <reason>` | held to be a real defect that must not be shown | a number and a random id | never CLEAN |

The tool does not decide what is private: the reviewer does, by choosing the record. `post`
reads the withheld file as one more staged input (`stage-inputs --withheld <path>`) and takes
each withheld candidate, matched by `file:line:rule_id` and message, out of everything the
comment is built from: the findings, the scanner hits it reads again (as findings and in the
outside-range list), failure sequences, spec tags, open and evaluated findings, class
guidance, and the run's dropped, resolved and pass-stability entries. The comment header adds
`N withheld`, the body one line, `Withheld candidates: N (D dropped, O open); not shown
here.`, and the fence a `withheld` object with those two counts and random ids and nothing
else (`fence_schema_version` 11, or 12 with an added finding). A `post` result carries `withheld_counts` and `withheld` in
full, and so does the private companion of the [review record](#review-records). What the
comment still shows: another candidate at the same place that was not withheld, and text the
caller supplies as such (a scanner's status reason, a clearance's evidence, the docs-only
rejection).

**A `post` that cannot leave them out is refused before any host call.** The judged findings
state the digest of the withheld file under `withheld_digest`, which never reaches the comment
or its fence. A staged withheld input that is missing or is not that file is exit **34**. A
withheld scanner hit that the staged scanner input does not hold (by the same matching), or
with no scanner input staged, is exit **32**, naming its position in the withheld input.
Neither names the candidate's text. `apply-drops` refuses a `withhold` record on a bare
findings array, which cannot state the digest, and any record on a document that already states
one: every record goes on the findings document `run` wrote, in one step. The withheld file is
taken as `apply-drops` wrote it: a scanner hit is recognised by its `scanner` key.

When an entry that is not withheld still shows the file and line of a withheld candidate,
whatever its rule, `post` prints one notice for that candidate on stderr and posts.

With one or more withheld as open the outcome is BLOCKED (DEGRADED and STALE keep theirs), the
reasons start with `N candidate(s) withheld as open`, and `post --status clean` is refused with
exit 32 before anything is posted. The merge gate refuses on the number itself (see
[merge-authority.md](merge-authority.md#computed-verdicts-at-the-gate)).

**Settling an open one.** `post` gives each candidate withheld as open a random id (`wh-` and
twelve hex digits), computed from nothing about the candidate. The fence states the ids; the
result and the local record say which candidate each stands for; `loadout-review open` lists
those still open, with the candidate when this user can read the private record and a note when
not. The same reviewer settles one at the same head with a later `post --settle-withheld <id>
<reason>`, repeatable. An id that is not one of its own open ones at this head, an id named
twice or a blank reason is refused before the post (exit 32), naming the open ids. The later
comment and fence carry the settled ids and `Settled: N candidate(s) withheld as open earlier
at this head.`; the reason and the candidate go to the result (`settled`) and the local record
only. A later verdict that withholds the same candidate again gets a new id and blocks by
itself.

The reason of `--settle-withheld` is an argument of the command: other local users can read it
while the command runs, and a shell may keep it in its history. Write there no text of the
candidate, only a short reason or where the ruling is recorded.

A reviewer does not settle one on its own judgement: only after the caller's ruling, and the
reason names where that ruling is recorded. This is a matter of procedure that the tool does
not check. It lets the reviewer alone end a withheld security finding, which it cannot do for a
shown one: a shown one needs an entry on the base branch, and such an entry would publish the
place. The merge gate prints the number and ids of what was settled.

**`keep-evidence --caller <role> [--identity-dir <path>] --repo <owner/name> --pr <n>
--head-sha <sha> [--role <role>] [--comment-id <id>] --file <path> [--file <path> ...]`**
copies each file, byte for byte, to `<review evidence root>/<head sha>/<comment id>/<file name>`.
It binds `--caller` to the attested identity before any file or store is touched, as `post`
does (`--identity-dir` is the argument form of `CLAGENTIC_IDENTITY_DIR`; a mismatch exits
**7**), and keeps evidence only for a review that caller posted: the comment id is always on
one of the bound caller's own [review records](#review-records) at `--head-sha` for the
repository and pull request. Without `--comment-id` it is the newest such record
(`comment_id_source` is then `review record`, else `argument`); with none it exits **64**
naming the root, repo, pr, caller and head. A `--comment-id` that is not on one of those
records exits **64**, and no other caller's evidence is touched. `--role` is kept for
compatibility: when given it must equal the bound caller (else exit **64** naming both),
and when omitted it is the bound caller. It is not a gate-store verb: it stays inside the shell
sandbox, because it copies caller-named file bytes into a store the sandbox can read. A missing or unreadable `--file`, or two `--file` values with one file
name, exits **64** before anything is written. Run again for the same comment it replaces
the whole earlier copy, and the earlier copy survives any failure of the replacement.
Standard output is one JSON object: `result` (`kept`), `directory`, `comment_id`,
`comment_id_source` and each file's `name`, `bytes` and `sha256`. A repository name that
starts with a dot is accepted; `.` and `..` are not names.

**`stage-evidence --caller <role> [--identity-dir <path>] --repo <owner/name> --pr <n>
--head-sha <sha> --file <path> [--file <path> ...]`** is how a reviewer whose shell sandbox grants
no write root on the evidence store keeps its evidence. It binds `--caller` as `keep-evidence`
does (a mismatch exits **7**, before any file is read), copies each file, byte for byte, into a
staged-evidence directory it computes from the bound caller, repository, pull request and head
(never a path the caller chooses; mode `0700`, files `0600`) beside the staged review body, and
writes nothing under the evidence store. A staged set replaces any earlier one for the same key as
a whole. A missing or unreadable `--file`, two `--file` values with one file name, or an unusable
`--repo`, `--pr` or `--head-sha` exits **64** before anything is staged. Standard output is one
JSON object: `result` (`staged`), `directory` and each file's `name`, `bytes` and `sha256`. It is
not a gate-store verb and stays inside the shell sandbox. The next `post` for the same caller,
repository, pull request and head moves the staged set into the evidence store under the id of the
comment it has verified, and the result of `post` gains an `evidence` key: `kept` (`directory`,
`comment_id`, each file's `name` and `bytes`, `staged_removed`), `none_staged`, or `not_kept` with
the `entry` and the `check` it failed, in which case nothing is kept and the staged set is left in
place. `post` opens only the computed directory (no symlink followed; owned by the effective user,
not group- or other-writable) and takes each entry from one opened descriptor that is a regular
file with a single link and owned by the effective user, checked before any byte is read. The
verified comment cannot be taken back, so the evidence outcome never changes `post`'s exit code.

**Where evidence lives.** The root is, in order: `CLAGENTIC_LOADOUT_REVIEW_EVIDENCE_DIR`,
the user-level `review_evidence.dir` setting, then `<user config root>/state/review-evidence`;
the permission rule is that of the review records store. Nothing prunes the store.
**Who can read what.** When the review withheld or settled a candidate, every file of the kept
set is mode `0600` from its creation, also when it replaces an earlier set, so only the user
that wrote it can read it. The same holds when the files themselves hold withheld text (a
findings document that states `withheld_digest`, or a list with a withheld entry), whatever the
present post or the newest record says, as after an earlier post that failed. The set of any
other review is mode `0644`. `keep-evidence` applies both rules in the same way.

**Reject reason file.** The staged `reject_justification` input (`stage-inputs
--reject-justification-file <path>`) is read as UTF-8, one trailing newline is removed, and
`post` then behaves exactly as `--reject-justification` with that text. Giving both the
staged input and `--reject-justification`, or a file that cannot be read when it is staged,
is refused before any host call (exit **1** and **64**).

### Staged review inputs

**`stage-inputs --caller <role> [--identity-dir <path>] --repo <owner/name> --pr <n> --findings
<path> [--dropped <path>] [--scanner-input <path>] [--spec-coverage <path>]
[--reject-justification-file <path>] [--state-file <path>] [--resolved-findings <path>]
[--withheld <path>]`** is how
the files a `post` is built from reach it. `post` is a gate-store verb that runs outside the shell
sandbox, so it reads no path a caller names; `stage-inputs` stays inside the sandbox, where the
sandbox's read bounds apply to what it can copy. It binds `--caller` as `post` does (a mismatch
exits **7**, before any file is read), copies each named file, byte for byte, under a fixed name
(`findings`, `dropped`, `scanner_input`, `spec_coverage`, `reject_justification`, `state`,
`resolved_findings`, `withheld`) into a directory it computes from the bound caller, repository and pull
request (mode `0700`, files `0600`, beside the staged review body), and writes a `manifest.json`
holding each copy's size and sha256. A staged set replaces any earlier one for the same key as a
whole. A missing or unreadable file, a file that is not a regular file, no `--findings`, or an
unusable `--repo` or `--pr` exits **64** before anything is staged. Standard output is one JSON
object: `result` (`staged`), `directory` and each file's `name`, `bytes` and `sha256`.

`post` opens only that computed directory (no symlink followed; owned by the effective user, not
group- or other-writable), takes each entry from one opened descriptor that is a regular file with
a single link and owned by the effective user, and checks the bytes of every entry against the
manifest before it reads any of them. It refuses before posting, with exit **34**, when nothing is
staged, an input is missing, is not listed in the manifest, is listed but not staged, or does not
match its manifest entry, naming the input and the staging step. A path given to `post` for any of
these inputs is not read: `post` exits **1**, naming the flags and `stage-inputs`. A post that
lands removes the staged set; a post that does not keeps it.

Exit codes of the two subcommands: **0** done, **64** unusable input (`apply-drops` also
**1** for a spec-mode flag given without its pair, or `--records` given with `--record`).

### The review procedure

**`procedure --role <role> --repo <owner/name> --pr <n> --out <dir> [--spec-hash <hash>]
[--scanner-input <path>] [--platform <p>] [--git-host-base-url <url>]`** prints the steps of
one review as finished command lines. It reads the pull request through the host API and pins
and stages the head exactly as `stage` does (`--caller` binds that read; `--out` follows
`stage`'s rule, exit **64** for a path that exists and is not an empty directory), writes the
head copies and manifest under `<dir>/head`, creates `<dir>/work` owner only (mode `0700`;
`<dir>` itself keeps the mode it had or was made with) (it creates no records file),
and prints one JSON object: `result` (`procedure`), `role`, `repo`, `pr`, `platform`, `head_sha`,
`manifest`, `work_dir`, `spec_hash` (or null), `staging_gap` (only when the stage has one, also
named on stderr), `files` (every path the lines read and write), `records_input` (`step`: the
line that takes records, `flag`: `--record`, `rule`: append one shell-quoted `--record` argument
per record to that line; with no records the line runs as printed) and `lines`, an ordered list
of `{step, line}`:

| `step` | Line | Present |
| --- | --- | --- |
| `criteria` | `loadout-spec show <hash> --field acceptance_criteria` | with `--spec-hash` |
| `run` | `run --caller <role> ... --out <work>/run` (with `--spec-hash`) | always |
| `hits` | `apply-drops` with no records and its own outputs, listing the numbered scanner hits | with `--scanner-input` |
| `apply` | `apply-drops` to `judged.json`, `dropped.json` and `withheld.json` (`--withheld-out`), with `--records-out <work>/records.txt` (the records come from `--record` arguments appended to the line; see `records_input`) (with `--manifest`, so every drop carries `read_at`; with the scanner input, the coverage and the reject-reason file under a spec) | always |
| `check` | `check-drops` against the manifest | always |
| `stage_evidence` | `stage-evidence --caller <role> --file ...` for the findings, judged, dropped, withheld and records files, the coverage file under a spec and the scanner input; the post that lands keeps them | always |
| `stage_inputs` | `stage-inputs --caller <role> --repo <repo> --pr <n> --findings <judged file> --dropped <dropped file> --withheld <withheld file>`, with the scanner input and, under a spec, `--spec-coverage <coverage file>`; the post that follows reads only these | always |
| `post_clean`, `post_blocking` | `post --caller <role> ... --status clean` and `--status blocking` (with `--spec-hash`, under a spec); no input file is named | always |
| `stage_inputs_reject` | the `stage_inputs` line plus `--reject-justification-file <reject-reason file>`, run before the reject posts | with `--spec-hash` |
| `post_clean_reject`, `post_blocking_reject` | the same post lines, run after `stage_inputs_reject` | with `--spec-hash` |
| `teardown` | `teardown --manifest <manifest>` | always |

Every line is one physical line that runs as written: no placeholder, heredoc or shell
variable, and every value shell-quoted (a repository whose name starts with a dot is carried
as given). The reviewer's judgement enters as `--record` arguments appended to the `apply` line, which
writes `<work>/records.txt` for `stage_evidence`; no file is written between `run` and `apply`. `--git-host-base-url` is carried by `run` and the post lines of a Forgejo
procedure when given, else by none. `--role` is an opaque word printed into the lines; `--caller`
is the invoking identity that reads the host, and no behaviour depends on either. The
`--scanner-input` path is where the role's scanner input will be written; it is not read when
the procedure prints, and a file name equal to another kept file's (`findings.json`,
`judged.json`, `dropped.json`, `withheld.json`, `records.txt`, `coverage.json`) is a usage error. Nothing is
staged for a refused input. Exit codes: **0** printed, **1** usage (a malformed `--spec-hash`, a
control character in a value, a clashing scanner file name), **5** host unreadable, **7** caller
mismatch, **33** the spec is not in the store, **64** `--out` unusable. The procedure runs
nothing and applies no rule; `teardown` removes `<dir>/head`, and `<dir>/work` is the caller's.

### Defect classes and class guidance

A finding may carry two optional keys: `defect_class`, a short name for the recurring
class of defect it is an instance of, and `class_fix`, the structural change that
removes the whole class. They are the reviewer's own words, to be checked against the
code. They never change a severity and are never grounds to add, drop or escalate a
finding: the evaluator does not read them, and neither does the merge gate.

- **Reply contract.** The prompt describes both keys, says not to invent a class
  (an isolated finding is a complete answer, with null for both), and states that they
  never change severity. `run` keeps each as a string of at most 200 characters, one
  line, with control characters stripped and backticks replaced; a value that is
  missing, null or not a string is null, and the finding is kept.
- **Fence.** `evaluated_findings` entries carry the two keys when the finding stated
  them. A fence that carries any is `fence_schema_version` **8**, a superset of
  version 7; a fence whose findings state none keeps the version it had. Readers
  accept 7 and 8 (`loadout-merge`, `loadout-review churn` and the prior-findings
  readers); a reader that predates version 8 refuses a fence that carries them, so
  every reader of a deployment must be at this release before the keys are switched on.
- **Guidance.** `post` adds `guidance` to its result and `churn` prints it beside
  `churn`:

  ```json
  "guidance": {
    "classes": [{"defect_class": "...", "class_fix": "...", "findings": ["a.py:3:R1"]}],
    "more": 0,
    "class_repeated": false,
    "text": "<fixed guidance text>",
    "tests": ["a.py: Cover the fix as one row in the area's existing test table, ..."]
  }
  ```

  `classes` groups the open and advisory findings by `defect_class` (case and spacing
  ignored), most findings first, at most 5; `more` counts the classes left out
  (rendered as `and N more`). `class_repeated` is true when one class is on two
  findings (a kept prior finding is one of the findings). `text` is fixed product text:
  fix the class once at the shared primitive, list every site first, add one guard row
  to the area's existing test table; when repeated it adds the stop-patching line. It is
  empty when no finding states a class. For `churn` the findings are those the role's
  last fence carries; with the breaker off `churn` reads no comments, so it prints no
  `guidance`.
- **Test guidance.** `tests` holds one static line for each file that has a blocking
  finding and one `NIT:` line when any finding is a nit; it is empty when there is
  neither. The lines are fixed product text and never name a test to write beyond "one
  row in the area's existing test table". The same rule, `TEST_RULE`, is what
  `loadout-profile brief --role builder` returns under `guidance.tests` (beside
  `guidance.classes`, the class guidance text) and what the reviewer prompt carries in a
  `Tests` section after the class rules and before the diff, with the output contract
  still last. The gate-class brief is unchanged. The prompt also says a nit gets no
  prescribed test, and that a one-off test where a row would do, a test duplicating
  existing coverage, or one test per variant is reportable as a maintainability defect
  only under a rule id the deployment's rulebook provides. loadout ships no rulebook rule
  and no rulebook content. A sample statement for a deployment's rulebook: "A new test
  function or file where the area has a test table, a test that repeats existing coverage,
  or a test per variant, is a maintainability defect; report it under this rule id."
- **Comment.** When `classes` or `tests` is not empty, the posted comment has a `Class
  guidance` section after the findings (when there are classes) and a `Test guidance`
  section, worded by the tool from the same text. The staged body
  carries only the structure (`class_guidance`: class names, fixes, finding ids), never
  prose.
- **Settings.** `review.profiles.<name>.defect_class` (boolean, default **true**): false
  removes the keys from the prompt, drops them from findings, and leaves the guidance
  and the fence version as they were before the keys existed. `guidance_in_comment`
  (boolean, default **true**): false keeps `guidance` (including `tests`) in the result and
  leaves both sections out of the comment. Both are in the user-level config only; a repo-level value
  is ignored with a warning, and a value that is not a boolean is a profile error naming
  the key (exit **3**).

### `loadout-ruling` — record and list per-PR rulings on kept findings

```
loadout-ruling [--role ROLE] record --platform github|forgejo --repo OWNER/REPO --pr N \
  --fence-comment ID --fingerprint FP --kind KIND --rationale TEXT \
  --requested-by CALLER --source-ref REF [--expires DATE] [--reference ITEM] [--head SHA] \
  [--required-reviewer ROLE]... [--repo-path DIR] [--git-host-base-url URL]
loadout-ruling list [--repo OWNER/REPO] [--pr N]
```

`record` writes a ruling to the ruling registry, a file the pull request under review cannot
write; the evaluator and the merge gate read it. The caller's `--role` must match its
attested identity, and the role must hold the `ruling` verb. No caller-controlled input decides
that: the authority comes only from an injected `AuthorityProvider`, else from the effective
role-to-verb mapping: the `roles:` mapping in the trusted user-level config file when present
(it replaces the default), else the built-in default, which grants `ruling` to `merger`. There
is no `--authorized-role` flag, and no checkout, repository or environment variable
contributes. The mapping affects only this verb; see
[review-evaluator.md](review-evaluator.md#who-may-record-a-ruling). The finding is identified
from the reviewer's posted verdict fence (`--fence-comment`), read through the host API with the
caller's own role credential and accepted only when a required reviewer's login posted it for
this pull request at its current head (or `--head`); see
[review-evaluator.md](review-evaluator.md#where-the-finding-comes-from). The required reviewer
roles are the ones `loadout-merge` enforces, resolved by the same function: the roles the tracked
gate file declares at the pull request's base commit, plus each bare role given as
`--required-reviewer` (the merge's own flag). In a repository with no tracked gate file the flags
alone decide. The flag adds roles and never removes one, takes no `name:login` pair (exit 1), and
widens only whose comment counts as a role's verdict, never who may record. A security-floor finding
is refused (exit 50), as is a fingerprint the fence does not hold (51), a comment that is not an
acceptable fence (32), an untrusted registry location (52), no configured registry (53) and a
duplicate (54). `list` is read-only, needs no role and makes no network call. Full semantics,
registry format and exit codes:
[review-evaluator.md](review-evaluator.md#per-pr-rulings).

### `loadout-profile` — validate a repo profile, draft one, or brief a role

```
loadout-profile check [--repo-path DIR] [--ref REV]
loadout-profile init  [--repo-path DIR] [--ref REV] [--force] [--stdout]
loadout-profile brief --role ROLE [--step STEP] [--repo-path DIR] [--ref REV] [--repo NAME]
                      [--groups-file FILE] [--spec HASH [--spec-form document|reference]] [--out FILE]
```

The repo profile (`.clagentic/loadout/profile.yaml`) states a repository's class,
`released-tool` or `internal`, and optional per-path overrides. `check` validates it with the
loader the review uses (working tree by default, a revision with `--ref`) and prints its class,
rules and overrides as JSON. `init` drafts a profile from the file tree for a repository that
has none and never overwrites without `--force`. Both are local, need no credential and bind no
caller. Exit codes: `0` ok, `1` usage, `60` no profile, `61` invalid, `62` unreadable or
unwritable, `63` already exists, `64` (`brief --spec`) the sealed spec cannot be read. The file format, the findings `loadout-review run` states from
it, and the deployment's denial list: [repo-profile.md](repo-profile.md).

`brief` hands an author the rules it writes under before it writes, shaped by the **class** of
`--role` (see [Roles and classes](#roles-and-classes)); the role word may be a final role, a
legacy alias, or a role the deployment gave a class. It prints one JSON object whose
`shaped_for` says which shape:

| role class | `shaped_for` | content |
|---|---|---|
| `scope` (planner, project orchestrator) | `acceptance-criteria` | `class`, `class_rules`, `paths`, `tests`, and `acceptance_criteria_candidates`: each class rule (`source: class:<name>`), each group rule that applies to the repository (`source: group:<id>`, with its `rule` id and groups `file`), the number of denied values by kind (never the values), and the declared test commands |
| `build` (builder) | `envelope` | `class`, `class_rules`, `paths`, the full `deny` lists, `tool_packages`, `tests`, `guidance`, and `push_verify` |
| `gate` (reviewers, release manager) | `gate` | nothing from the profile: `gate_read` states that a gate reads the repository policy from the merge base by its own path and that this brief is not an input to any gate. No profile is read, so none is needed |
| `coordinate`, `inform`, `host` | `context` | `class`, `class_rules`, `paths` |

**`push_verify` (build class only).** The verification a `loadout-push` runs before it opens or
updates a PR, summarised so a builder can set its push's own timeout from a fact:
`{timeout_seconds, entries, source}`. It is read from the `push.verify` block of the repo's loadout
config in the `--repo-path` working tree, through the reader `loadout-push` uses; `--ref` does not
apply to it, because the brief reports what the push will read. `entries` lists `{name,
timeout_seconds}` in config order (an entry that omits `timeout_seconds` shows the default, 600).
Entries run in order and stop at the first failure, so `timeout_seconds` is the **sum** of the
entries' timeouts: the most the push's verification may take, excluding the push itself. A builder
sets the background timeout of its push above that value with a margin. With no `push.verify`
configured, `timeout_seconds` is `null`, `entries` is empty and `note` is `none configured`. With a
malformed `push.verify`, `timeout_seconds` is `null` and `problem` carries the error text; the brief
still prints and exits `0`, and nothing is refused. A `detached_recorded` entry is listed as
`{name, detached_recorded: true}`, is left out of the sum (the push does not wait for it), and `note` says
so. Scope, gate and context briefs have no
`push_verify` key.

Risk posture (exposure, data class, visibility, merge control, confirmation time and their
`_source` companions) is read only by gates from the merge base and is **never** part of a
brief; every brief is filtered for those keys before it is printed. Group rules come from the
groups file `loadout-rules` reads (`--groups-file`, else the environment variable or config
setting named in [`loadout-rules`](#loadout-rules--the-group-rules-for-a-repository)); the
repository name is `--repo`, else the name of the origin of `--repo-path`. With no groups file
the brief says why in `group_rules_note`. Exit codes of `brief`: `0` ok, `1` usage, `60` no
profile, `61` invalid profile, `62` the repository, revision, groups file or `--out` file could
not be read or written, `64` the sealed spec named by `--spec` could not be read. The verb is
read-only (apart from `--out`) and is not an input to any gate.

**The `spec` section (`--spec HASH`).** With `--spec`, a brief of any class gains a `spec` key,
so the text a project orchestrator hands a builder is one document. `HASH` is a sealed spec (see
[`loadout-spec`](#loadout-spec-the-standard-spec)), 64 lowercase hex digits (anything else is a
usage error, exit `1`, naming the value). It is read through the store loader `loadout-spec show`
uses, which recomputes the hash, from the specs root resolved as for `loadout-spec`. The section
holds `spec_hash`, `head_sha`, `sealed_at`, `role` (the author's), `supersedes` and `document`,
the sealed spec exactly as stored, parsed. A spec that is not found, does not verify, or sits
under a specs root that cannot be used, or that is inside the repository at `--repo-path` (refused as `loadout-spec show` refuses it), exits `64` with a message naming the specs root and the
hash; no profile output is printed. When `--ref` resolves to a commit other than the spec's
`head_sha`, the section carries a `note` naming both commits; the exit code is unchanged. No
role, class or step is refused because a spec was named, and without `--spec` the output is
unchanged.

**The reference form (`--spec-form reference`).** `--spec-form` is `document` (the default, and
the output described above, unchanged) or `reference`; given without `--spec` it is a usage error
(exit `1`). The reference form replaces `document` with an index, so the text handed to a
builder does not grow with the spec: the section holds `spec_hash`, `head_sha`, `sealed_at`,
`role`, `supersedes`, the head `note` when `--ref` differs, `show` (the line `loadout-spec show
HASH`) and `fields`, one entry per top-level field of the sealed document other than those keys
and `schema_version`, in document order: `name`, `bytes` (the UTF-8 length of the field's JSON
encoding) and `show` (`loadout-spec show HASH --field NAME`, which prints that field). The
builder reads the fields it needs with those lines.

**The file form (`--out FILE`).** The whole brief is written to a new file and standard output
carries one line, `{"result": "written", "path": FILE}`; the exit code is what it would be
without `--out`. An existing file is never replaced (exit `62`). A brief that carries a large
spec is read from the file.

**The `rules` section.** Every brief, of every class including `gate`, carries `rules`: the group
rules that apply to the repository (selected by jurisdiction exactly as `loadout-rules` selects
them), narrowed to `--role` and the optional `--step`. `rules.items` lists each rule with its `id`,
its `statement` as stored, `source`, `kind` (null when the record has none), `group`, `file`, any
of `roles`, `steps`, `said_at` and `relayed` the record carries, and `not_understood`.
`rules.applies_to` echoes the role and step and whether each is declared; `rules.note` says why
there are no rules when the groups file is missing; `rules.notes` carries the role and step
reports. The gate brief still carries no profile and no posture key.

- A record without `roles` applies to every role; with `roles` it applies when the word asked, or
  the role it resolves to, is listed.
- A record without `steps` applies to every step; with `steps` it applies when `--step` is listed.
  Without `--step` the steps are not filtered.
- A role no vocabulary declares is reported in `rules.notes` (naming the known roles) and the brief
  is shaped as `context` with `role_class` null; only records without `roles` are listed. It exits
  `0`; it used to exit `1`.
- Seven steps are declared by default: `file`, `direct`, `scope`, `dispatch`, `review`, `merge`
  and `hand-off`. The `rules.steps` list of the user-level config file (`rules: {steps: [<step
  name>, ...]}`) adds to them, the way `role_classes` adds to the role vocabulary: the declared
  steps are the built-in list, then each `rules.steps` entry not already in it. A `rules.steps`
  that is not a list of non-empty strings is named in `rules.notes` and the built-in steps stay
  declared.
- `rules.declared_steps` lists every declared step with its `source` (`default` for a built-in
  step, `deployment` for one added by `rules.steps`), and `rules.applies_to.step_source` is the
  source of the `--step` asked (null when it is not declared or no step was asked). An undeclared
  `--step` is reported in `rules.notes`; only records without `steps` are listed. It exits `0`.
- Nothing in the brief refuses, gates or changes the exit code because of a rule, its `kind`, a
  role or a step.

The brief and spec role vocabulary (the table under [Roles and classes](#roles-and-classes)) is
not the credential-role list that `--caller`, the `roles:` config and merge authority use
(`builder`, `reviewer`, `security`, `merger`, `lead`); `lead` appears in both, and in the first it
is a legacy alias of `project-orchestrator`.

### `loadout-rules` — the group rules for a repository

```
loadout-rules --repo NAME [--repo-path DIR] [--groups-file FILE]
```

Groups are rules a deployment keeps outside any repository, in a groups file. `loadout-rules`
resolves the groups that apply to `NAME` (a bare repository name; `owner/name` is matched on its
name part) and prints, as one JSON object, each group rule with its `group`, its `source` and the
`file` it came from.

**Where the groups file is.** In order: `--groups-file`; the `CLAGENTIC_LOADOUT_GROUPS_FILE`
environment variable; the `rules.groups_file` setting of the user-level config file
(`~/.config/clagentic/loadout/config.yaml`), which `scripts/install.sh --groups-file PATH` seeds
(an existing value is replaced only when the option is given; a path that does not exist yet is
written with a notice, and `--no-seed-config` skips it). Nothing is read from the repository under work. With
none of them set, or no file at the configured path, the result is
`{"result": "empty", "groups": [], "reason": ...}` with exit `0`: the reason says which. A file that
exists and cannot be parsed exits `80` and names the resolved path.

**The file.**

```yaml
schema_version: 1
classes:                              # optional: which repositories hold which class
  <class>:
    repos: [<repository name>, ...]
    source: <where the assignment is recorded>   # or: note: <text>
groups:
  - id: <group id>
    description: <text>
    jurisdiction: [<glob over bare repository names>, ...]   # or:
    jurisdiction_class: <class>
    rules:
      - {id: <rule id>, statement: <text>, source: <text>,
         roles: [<role word>, ...], steps: [<step name>, ...],     # optional
         kind: constraint | judgment, said_at: <text>, relayed: <text>}   # optional
    note: <text>                      # shown when the group has no rules
```

A rule record may carry the optional keys `roles`, `steps`, `kind` (`constraint` or `judgment`),
`said_at` and `relayed`; `loadout-rules` prints each that is present, unchanged, and does not
filter on them (the role and step narrowing is `loadout-profile brief`). A key the reader does not
know, a `kind` outside the two, or a value of the wrong shape is never an error: it is named in
the rule's `not_understood` list and the record is otherwise read as if it were absent.

**Selection.** A group with `jurisdiction` applies when a glob matches the bare name
(case-insensitive). A group with `jurisdiction_class` applies when the repository's **profile**
class equals it; the class is read from the working tree at `--repo-path` (default the current
directory) only when that tree is the named repository (its origin names it, else its directory
name does). With no profile the repository matches no class-selected group, and the output says so
in `notes` ("no profile, no class-selected group") rather than returning silently fewer groups.

**Classes the profile schema does not admit.** The groups file is configuration and may lead the
profile schema. A class in it that the schema does not admit is printed, never refused:
`assigned_classes` lists each class the file assigns the repository with its `file`, whether the
profile schema admits it, a `note` when it does not, and the groups that select on it with their
rules and whether each `applied`. Such groups do not apply, because a group applies only through
the profile class. A repository whose profile class disagrees with the class the file assigns it
is reported by [`loadout-doctor`](#loadout-doctor--deployment-conformance-check-suite) as an
advisory; it never refuses a merge.

Exit codes: `0` ok (including the empty result), `1` usage, `80` groups file unreadable or
malformed, `81` the repo profile at `--repo-path` is invalid. The verb is read-only, binds no
caller and mints no credential.

### `loadout-interface` — a repo's declared interface and its consumers

```
loadout-interface diff      --base REV --head REV [--repo-path DIR]
loadout-interface consumers [--repo NAME] [--repo-path DIR] [--consumers-file FILE]
                            [--element NAME]... [--path GLOB]... [--base REV --head REV]
```

`diff` reads `.clagentic/loadout/interface.yaml` at two revisions and prints whether the change
is breaking, with the removed, changed and added elements. `consumers` prints who consumes the
named elements, from the consumer map, whose location resolves like the groups file's
(`--consumers-file`, `CLAGENTIC_LOADOUT_CONSUMERS_FILE`, then `rules.consumers_file`, which
`scripts/install.sh --consumers-file PATH` seeds; a `PATH` not yet present is written with a
notice, not refused). Both only
report: a breaking change and an unavailable map exit `0`. Exit codes: `0` ok, `1` usage, `90` a
revision or the repository could not be read, `91` an interface file is not valid. The file
schema, the consumer map schema and the report-only notices at push, merge and in
`loadout-doctor` are in [interface.md](interface.md).

### Roles and classes

`clagentic_loadout.role_vocabulary` holds the role words loadout knows and the class each belongs
to, as data. A feature keys on the **class** where behaviour is shared and on the **role** where
it is not, and never on an agent name: agent names live in a deployment's own registry.

| role | class |
|---|---|
| `coordinator` | `coordinate` |
| `project-orchestrator` | `scope` |
| `planner` | `scope` |
| `builder` | `build` |
| `reviewer` | `gate` |
| `security-reviewer` | `gate` |
| `release-manager` | `gate` |
| `troubleshooter` | `inform` |
| `observer` | `inform` |
| `researcher` | `inform` |
| `sysadmin` | `host` |

Nothing was renamed. Every word loadout already accepted in role config and in `--caller`/`--role`
resolution still works, and resolves to its role as an alias:

| legacy word | role |
|---|---|
| `security` | `security-reviewer` |
| `merger` | `release-manager` |
| `lead` | `project-orchestrator` |
| `analysis` | `troubleshooter` (the observer shares its checker) |
| `research` | `researcher` |
| `planning_reader` | `planner` |
| `infra` | `sysadmin` |

`builder` and `reviewer` are in both vocabularies unchanged. The `roles:` section (role to verb
set) keeps its meaning and its words.

Two role lists exist, and they are different things. The **credential roles** (`builder`,
`reviewer`, `security`, `merger`, `lead`) are what `--caller`, the `roles:` config, provisioning
and merge authority take. The **brief and spec vocabulary** is the table above
(`project-orchestrator`, `planner`, `builder`, ...), which `loadout-profile brief --role` and
`loadout-spec new --role` read; in it `lead` is a legacy alias of `project-orchestrator`, while in
the credential list `lead` remains a role of its own. No identifier is renamed.

A deployment declares the steps a brief can be narrowed to in the `rules:` section of the same
user-level config file, beside `groups_file`:

```yaml
rules:
  steps: [<step name>, ...]
```

The product ships no step names; an empty or absent `steps` declares none.

A deployment overrides a class, and gives a role of its own a class, in the `role_classes:` section
of the **user-level** config file, never the repository's (a repository's own file must not steer
what its roles may do):

```yaml
role_classes:
  <role word>: <class>      # coordinate | scope | build | gate | inform | host
```

An entry wins over the default for that word, and an override for a final role reaches its legacy
aliases. A value that is not a mapping of bare word to a known class is an error that names it;
`loadout-doctor` reports it.

### `loadout-push` — bot-attributed commit push + PR open/update

`clagentic_loadout.push.verb`. Pushes a branch's commits (re-authored to
a configured bot identity via `push.identity`), links an issue trailer
(`push.issue_link`, fails closed before any network call if the trailer
is missing/malformed when `--issue` is supplied), and opens or updates a
PR (`--update-pr`). Never merges, never pushes to a protected branch
(`HEAD`/`main`/`master`) — merge authority lives entirely in the merge
verb. Platform is auto-detected from the git remote
(`clagentic_loadout.platform_detect`) or supplied explicitly. Credential
injection uses `GIT_ASKPASS` with an isolated `HOME`; no token ever
appears in an argv, a log line, or a shell string.

A login prompt is answered only when it names an approved address; see
[integration.md](integration.md#token-destination-push). A failure says when a
proxy or another host asked for a login and got none, or when a proxy wants its
password; `loadout-merge` looks for either before it merges. Upgrading: a remote
whose host sends git to another name or port needs the new address; a proxy that
wants a login needs its password; a proxy without a password in the main checkout
is used for its submodules too; a proxy in a checkout's config with a user name,
no password and the git host's own address is no longer accepted.

**`--identity-dir PATH`** gives the identity delivery directory as an argument,
an alternative to the `CLAGENTIC_IDENTITY_DIR` environment variable (see
[identity.md](identity.md)). It is folded in before any identity resolution or
credential mint; a value that differs from a set variable refuses before any
mint, and the directory is checked exactly as the variable's is. A configured
token command runs with the folded value as `CLAGENTIC_IDENTITY_DIR`, so the
token is minted for the attested caller. `loadout-review post` and
`loadout-review-post` take the same argument with the same behaviour.

#### Issue link (`issue_lookup`): optional, off unless set

A pull request for a work item that has an issue names that issue with a closing word. The
verbs can ask for the issue, through a command you name in the **user-level** config file:

```yaml
issue_lookup:
  command: [work-items, show, "{task_id}", --json]   # run without a shell
  field: item.issue                                  # dotted path in the JSON it prints
  timeout_seconds: 10                                # default 10, at most 60
```

- **Only the user-level file is read.** A section in a repository's own config file is never
  run; the verbs warn about it. No environment variable or option names a command. Whoever can
  write the user-level file can already run a command in the verbs' name.
- **The command** is a list of strings, one of which (not the first) is exactly `{task_id}` and
  is replaced by the work item. It runs in an empty temporary directory, with no input, without any variable
  that holds the git-host token the verb resolved, and its output is limited to 1 MiB.
- **The answer** is a JSON object. The field holds a number, `#n`, `owner/repo#n`, any of those
  after `github:` or `forgejo:`, or the address of an issue. A number has at most 12 digits, here
  and in `--issue`. `null` or an empty string means
  there is no issue. A missing field is a failed lookup. Only the parsed number is ever written.
  An issue of another repository or host is not written, and is not named.
- **The work item** is `--issue-task`, else `--task-id`, else the `Task:` line of the pull
  request body (not one in code or an HTML comment). `--issue-task` is written nowhere. A value with a leading hyphen, a blank, a
  character outside letters, digits, `.`, `_`, `-`, `#`, `/`, or longer than 128 is not handed
  to the command and counts as none.
- **Turning it off and on.** `clagentic-loadout config set issue_lookup=null` (or
  `'issue_lookup={}'`) turns it off. Turn it on again by setting the whole section in one value:
  `clagentic-loadout config set 'issue_lookup={command: [work-items, show, "{task_id}"], field: item.issue}'`.
  Any other value that is not a mapping is an unusable setting, not "off". A config file that
  does not parse is unusable only when a line of it starts with `issue_lookup` (quoted or not);
  otherwise, and when it cannot be read at all, the lookup is off.

**What counts as the link.** `close`, `closes`, `closed`, `fix`, `fixes`, `fixed`, `resolve`,
`resolves` or `resolved`, in any case, with or without a colon, before `#n`, `owner/repo#n` or
the issue's address in this repository, anywhere in the body outside code and HTML comments.
The push, the merge, the merge-completion comment and `loadout-release-dispatch` read it the
same way, whether the lookup is on or not. What is not certainly text is not read: indented and
quoted lines, code, comments, and everything after a line that leaves open where code ends. So
the usual error is a second link.

**At the push.** `Closes #n` is added on a line of its own where no such link stands: to the body
the pull request is opened with, to a body `--update-pr` writes or to the current one when it
changes the title only, and to an open pull request pushed onto. The rest of the body is
unchanged. A failed lookup, no work item or a link that cannot be written refuses nothing: the
exit code is the usual one, and stderr and the JSON result (`issue_link`: `status`, `issue`,
`reason`) say what happened, without the command's arguments or output. `status` is `added`,
`present`, `no_issue`, `other_repository`, `no_work_item`, `lookup_failed` or `not_written`.
With `--issue <n>` no lookup is made. `--dry-run` makes none.

**Upgrading.** With no `issue_lookup` section nothing is looked up and nothing new is refused.
One difference applies anyway: more closing words and places are now read as the link.

**Supplying the PR body:** two mutually-exclusive paths,
exactly one required to create a PR:

- **`--body-env`** (RECOMMENDED) — a bare switch, no caller-supplied
  filesystem path anywhere. Reads a body already staged via
  `loadout-stage-body`'s identity-stamped API
  (`transport.body_env.stage_caller_body` / `read_caller_body_bytes`).
  On the create path, stage first with `--create-branch`, binding to the
  branch that will open the new PR:
  ```
  echo '{"body":"plain PR description text"}' | \
    loadout-stage-body --caller builder --create-branch $(git rev-parse --abbrev-ref HEAD)
  push --caller builder --title 'feat: add x' --body-env
  ```
  This verb resolves its OWN current branch (`push.git_coords.
  current_branch`) and requires the staged stamp's `create_branch` to
  match — a caller never types a branch name into this verb's own argv.
  On `--update-pr`, stage via `--target-pr <n>` instead (the same binding
  `loadout-git-host-api`/`loadout-review-post` already use); this verb then
  checks the stamp against `--pr`. A missing stage or a binding mismatch
  exits `EXIT_BODY_ENV_UNAVAILABLE`. **On `--update-pr`, supplying a body
  ALSO requires an explicit body mode — see `--replace-body`/`--append-body`
  below.**

  **The staged content is the `{"body": "..."}` JSON envelope, and this
  verb unwraps it — the PR body is the caller's original prose, never the
  wrapper.** `loadout-stage-body` always stages that envelope (the same
  shape `--body-stdin` requires); `--body-env`'s read side parses it and
  extracts the `body` field before opening/updating the PR, exactly as
  `--body-stdin` does, with no content-sniffing (malformed staged content
  fails closed with the same `BodyEmptyError` refusal `--body-stdin` uses,
  never a silent pass-through of unparseable bytes). A prior revision of
  this verb read the staged bytes verbatim instead — the resulting PR body
  rendered as the literal JSON wrapper (escaped newlines, braces and all);
  fixed to match every other `--body-env` reader's contract.

  **Why not a caller-supplied `--body-file <path>`:** an earlier version of
  this fix added exactly that flag (plain-text content, validated against
  a `$TMPDIR` scratch-boundary allowlist at read time). A security
  audit and an explicit operator correction rejected it: a validated
  arbitrary path still ACCEPTS a location parameter, and every containment
  check is one canonicalization edge case, one symlink race, one future
  refactor away from a bypass. The fix that shipped instead extends the
  ALREADY-SANCTIONED `--body-env` mechanism (which reviewer roles already
  use for the update/comment path) to also cover PR creation — the caller
  supplies body CONTENT (via `loadout-stage-body`'s own stdin), never a
  filesystem LOCATION, in either mode.
- **`--body-stdin`** — JSON (`{"body": "<PR description>"}`) read from
  stdin, for a caller that already has the body JSON-wrapped. An invalid-
  JSON `--body-stdin` error names `--body-env` directly, with the
  `loadout-stage-body --create-branch` invocation spelled out, as the
  RECOMMENDED next step — a caller that still prefers stdin directly is
  pointed at re-checking its own JSON shape, never at a raw
  `printf`/`echo`-redirect staging alternative (retired; see
  [docs/integration.md](integration.md)'s "Retired: hand-writing the
  staged pair" section for why).

`loadout-stage-body --create-branch` is now the sanctioned
mechanism for this verb's create path too: a PR-open call has no
`--target-pr` yet by definition, so it binds to the git branch that will
open the new PR instead — the SAME identity-stamped write API
(`--target-pr`) reviewer roles already use for the update/comment path,
extended rather than duplicated.

**`--update-pr` never carries a `head_sha` field — the create path is the
sole source of that value.** `--update-pr` is metadata-only by
construction (title/body PATCH; no push, no re-authoring) and its success
envelope now reports `pr_number`, `pr_url`, `owner`, `repo`, and an
explicit `"pushed": false` — no SHA field of any kind. A prior version of
this verb also emitted `head_sha` on the `--update-pr` path, computed via a
LOCAL `git rev-parse HEAD` in the caller's own working tree — formatted
identically to the create path's genuinely-pushed value, even though
`--update-pr` never touches the remote's git state at all. A caller
reading that field reasonably believed a SHA had landed on the remote when
this call never pushed anything (observed live: a PR's title/body updated
successfully while an unrelated local commit sat entirely unpushed, and the
envelope gave no signal). The fix removes the field rather than performing
a remote readback of a value this call did not itself produce — a readback
here would still misleadingly imply this call caused that remote state.
As a best-effort diagnostic, `--update-pr` also warns on stderr when the
local branch is ahead of its own remote-tracking ref — the exact situation
a caller is most likely to misread as "the metadata call also pushed my
commits."

**`--update-pr` with a body now requires an explicit mode — there is no
default.** Supplying `--body-stdin`/`--body-env` on `--update-pr` without
ALSO supplying exactly one of `--replace-body` / `--append-body` is a usage
error, refused before any token resolution or network call. A prior
version of this verb replaced the PR's ENTIRE existing body unconditionally
whenever a body was supplied — the only semantic it had — which silently
destroyed an existing PR body when a caller intended to append a short
follow-up note (observed live: a full measurement writeup replaced by a
two-sentence update). Per an explicit operator directive, the fix does not
pick a safer default (e.g. "append by default") either — only the caller
knows whether an edit is a deliberate revision or an addition, so any
default is the tool guessing at intent it does not have.

- **`--replace-body`** — REPLACE the PR's existing body wholesale with the
  supplied content. Destructive: the prior body is gone. This is the
  ORIGINAL (and, before this fix, only) behavior, now opt-in rather than
  automatic.
- **`--append-body`** — GET the PR's CURRENT body immediately before the
  update PATCH (`push.forgejo_backend.get_pr_body` /
  `push.github_backend.get_pr_body`) and concatenate the supplied content
  onto it with a blank-line separator, rather than replacing it.
  `update_pr()` itself on both backends is unchanged — still a single
  unambiguous whole-field PATCH; append is composed at the call site, not
  threaded into either backend as a mode parameter.

Omitting a body entirely on `--update-pr` (a title-only update) is
unchanged: the existing body is left untouched, and neither body-mode flag
is required — there is nothing ambiguous about a call that supplies no
body at all.

**Authoritative post-push remote readback (ADDITIVE — see
[docs/integration.md](integration.md#authoritative-post-push-remote-state)
for the full design writeup):** on the create-PR path (never `--update-pr`,
which performs no push), the success envelope now ALSO carries:

- `remote_head_sha` — the branch's HEAD SHA read back FROM THE REMOTE via
  `git ls-remote`, immediately after `git push` returns success. This is a
  genuine round-trip to the remote, never a re-read of the local working
  tree — unlike the pre-existing `head_sha` field (still present, unchanged
  on the create path, computed via a LOCAL `git rev-parse HEAD`), a caller
  cannot get a `remote_head_sha` value for a push that was never actually
  invoked; there is nothing to read back.
- `remote_head_sha_source` — always the literal `"git_ls_remote"` when the
  readback succeeded, `null` when it could not be performed (see below).
  A downstream consumer keys provenance validation off this field's
  PRESENCE, not off `remote_head_sha` alone — a bare SHA-shaped string is
  not enough to prove where it came from.
- `authorship_checked` / `authorship_matches` — present ONLY when a bot
  identity was in effect for this push (`--bot-name`/`--bot-email`, or the
  `builder_identity:` config below). A readback that only confirms the ref
  advanced would pass cleanly even if the landed commit carries the WRONG
  author (re-authoring is flag-contingent — see `push.identity`'s own
  module docstring); this checks the actual author of the commit the
  remote just confirmed it holds.

**Failure is never a new hard failure for an existing caller:** a
transient failure of this diagnostic re-read (e.g. a network blip in the
seconds after a successful push) does NOT fail an otherwise-successful
push+PR-open — `remote_head_sha`/`remote_head_sha_source` are `null` in
the envelope and a `WARNING` line is printed to stderr, but the process
still exits `EXIT_OK`. This is deliberate, additive-only scope: shipping a
verb that FAILS on a readback mismatch is a separate, config-gated
follow-up, so no existing external consumer of this verb sees a new
failure mode from this change alone.

**`builder_identity:` config wiring (closes a previously dead config
surface):** `push.identity_config.load_builder_identity` (a
USER-LEVEL `~/.config/clagentic/loadout/config.yaml` `builder_identity:`
section — see that module's own docstring) was, before this change,
validated ONLY by `loadout-doctor` and never actually consulted by this
verb — an operator could configure it, have doctor report the deployment
healthy, and still get operator-attributed commits, because nothing
downstream ever read the config doctor was checking. This verb now
consults it as a FALLBACK when `--bot-name`/`--bot-email` are both
omitted from the invocation's own argv (an explicit per-call flag pair
still always wins). OPT-IN: a deployment with no `builder_identity:`
section configured sees no change in behavior. A PRESENT-but-malformed
section fails closed (`EXIT_AUTHOR_MISMATCH`) rather than silently
falling back to no identity — a malformed config an operator believes is
active must fail loud, not produce false assurance.

**Caller-derived commit identity, unconditional for a recognized agent
caller on GitHub (no `builder_identity:` needed):** ahead of the
`builder_identity:` fallback above, this verb derives a bot commit
identity directly from the deployment's existing `github_app:` section
(`push.agent_identity`) for a `--caller` present in `github_app.callers`,
pushing to GitHub — see
[docs/provisioning.md](provisioning.md#derived-commit-identity-for-a-recognized-agent-caller-github-only)
for the full contract, the precedence order (`--bot-name`/`--bot-email` >
caller-derived > `builder_identity:` config > none), the deliberate
bot-badge-binding limitation and why it is a settled trade-off rather than
a gap, and why a recognized caller with an unresolvable identity FAILS
CLOSED (`EXIT_AUTHOR_MISMATCH`) rather than falling back to ambient git
config. Forgejo is unaffected by this tier — see that same section for
why.

**Fold form — pushing new commits to a branch whose PR is already open.** With no
`--title` (and no `--update-pr`), the verb looks up the open PRs from the current branch to
`--base` right after the token mint and before anything moves a ref. If there is exactly
one, it pushes, makes no create call, reports that PR with `pre_existing: true` in the JSON
envelope, and exits 0. If there is none (or several, or the lookup fails), it exits
`EXIT_USAGE` before pushing, with a message naming both forms: `--title` (plus a body) to
create, or a branch with an open PR to fold. `--body-env`/`--body-stdin` are optional on the
fold form; a supplied body is not applied. `--pr` is not used by the fold form (the PR is
derived from the branch); it applies only with `--update-pr`.

**A redundant PR-create is the same success.** If the PR-create call returns HTTP 409/422
after the push landed, the verb runs one read-only lookup for open PRs from this branch to
`--base`. Exactly one match: exit 0 with the existing PR's number and URL and
`pre_existing: true`; the output says the push landed and that the title/body were not
applied (use `--update-pr --pr <n>` to edit them). No match, several matches, a lookup
error, or any other create failure (401, 403, 500, network): exit `EXIT_PR_FAILED` with the
error message, which states the push landed (naming the confirmed `remote_head_sha` when the
post-push readback obtained one) and, for 409/422, that the status may mean a redundant
create.

**The push never forces.** The verb sends neither `--force` nor `--force-with-lease`, and
prints `push: does not force (plain push; history rewritten=<bool>)` to stderr before every
push. `history rewritten` is true only when bot-identity re-authoring actually moved the
branch ref. Before re-authoring, the verb refreshes the pushed branch's remote-tracking
ref (same credentialed envelope as the push; a failed fetch, or a branch the remote does
not have yet, only prints a warning) and excludes every commit already on that ref from
the rewrite, so already-pushed commits keep their SHAs and an ordinary push is a
fast-forward. A genuine non-fast-forward is git's own rejection: it is reported with
sub-cause `non-fast-forward` and the remedy to open a superseding branch from the current
base and push that instead. No refusal is added by the verb itself.

**`--no-force-with-lease`** is accepted as a no-op, kept so existing callers keep working;
it behaves exactly as passing no flag. **`--force-with-lease` has been removed** and now
fails as an unrecognized argument (breaking change). See
[push-failure-reporting.md](push-failure-reporting.md) for the full failure-reporting
contract this pairs with, including the reject-reason parser that replaced the earlier
substring classifier and the `--verbose`/`--trace` flag below (the discoverable form of the
opt-in `CLAGENTIC_LOADOUT_PUSH_GIT_TRACE` passthrough).

**On a `git push` failure (`EXIT_PUSH_FAILED`), a caller gets the same evidence on TWO
channels, both on stderr — never only the coarse classification:** the
human-readable `push: git push failed (exit N, <sub_cause>): ...` line (which carries the
text of the extracted `remote: `-prefixed and local pre-push hook lines, each remote location
replaced and the token masked), immediately followed by a single JSON line — the structured
fields documented in [push-failure-reporting.md](push-failure-reporting.md) (`sub_cause`,
`exit_code`, `reached_transport`, `reject_reason`, `remote_line_count`,
`local_hook_line_count`, and the masked line arrays `remote_lines` and `local_hook_lines`) —
for a caller that parses JSON instead of scraping text. Known limit: a hook that echoes a lone
piece of a credential-bearing remote URL (not the whole location) shows that piece. Both channels are redacted through the identical
choke point (see [push-failure-reporting.md](push-failure-reporting.md#the-redaction-guarantee)).
This JSON line is stderr-only, never stdout — stdout carries JSON only on a successful push
(the `_run_create_pr`/`_run_update_pr` envelopes below), so a caller reading stdout-as-JSON
on success is never confused by a failure-path line appearing there too.

**`--dry-run` — a sanctioned diagnostic affordance, through the SAME minted credential
path:** performs a read-only `git push --dry-run` through the identical minted per-caller
credential resolution, the identical hermeticity pre-flight (`check_git_version`,
`check_repo_local_config_hazards`), and the SAME single git-push call site
(`push.git_push.git_push_with_token`, test-locked at
`tests/test_push_shared_git_push_entrypoint.py`) a real push uses — a dry-run that used a
second call site or skipped pre-flight could report success where a real push would refuse,
which is a misleading affordance, worse than none. **No ref is updated on the remote.** The
transcript is printed to stderr under the caller's own identity. **Output of the repository's
pre-push hook is withheld from it**, because a hook can echo the remote it is handed, whole or
in pieces, in a form no filter can mask reliably. Git's own lines (`To ...`, ref-status lines,
`error:`/`fatal:`/`hint:` lines) and any `remote: `-prefixed sideband are kept, with each
remote location (raw, percent-decoded, and with its userinfo removed) replaced and the token
masked. The hook still runs, so the dry run still proves what a real push would do. Known
limit: a hook line that exactly mimics one of git's own line shapes and carries a lone piece
of the remote (not a whole location) is kept, because the tool cannot tell repo-owned hook
text from git's text by content. This is the
sanctioned substitute for an agent shelling out to raw git under an ambient credential when
a push fails opaquely and the classified failure message alone isn't enough. `--dry-run`
skips PR creation/update and the post-push remote readback (nothing was actually pushed to
read back) and exits `EXIT_OK` once the dry-run attempt itself completes; a dry-run push
that would ITSELF be rejected still raises `GitPushError`/exits `EXIT_PUSH_FAILED` exactly
like a real push would, after the transcript is printed — proving what a real push would do
is the point. Ignored (has no effect) on `--update-pr`, which never pushes at all.

**`--verbose` / `--trace` — the discoverable form of `GIT_TRACE`:** enables git's own
verbose push output (`git push -v`) plus the GIT_TRACE packet/hook/transport trace, so a
failed push's phase — local hook / transport / remote negotiation / server hook — is
distinguishable without server-side log access. `--trace` is a synonym for `--verbose` (the
same flag, same destination), not a second mechanism. The `CLAGENTIC_LOADOUT_PUSH_GIT_TRACE`
environment variable keeps working as a compat alias — either one enables the identical
passthrough — but was, before this flag existed, absent from `--help` entirely, which was
the actual usability defect: an agent with a failing push and no discoverable verbosity
control had no sanctioned way to get phase-level detail short of reaching around this verb.
Every byte either flag surfaces passes through the SAME redaction choke point
(`push.push_redaction.redact_push_secrets`) every other push-failure field already uses —
see [push-failure-reporting.md](push-failure-reporting.md#the-redaction-guarantee) for
exactly what is and is not redacted.

**Hermeticity pre-flight — fails closed, exit `EXIT_HERMETICITY_FAILED` (32):** before any
credentialed git subprocess runs, this verb (via `push.git_hermeticity`) verifies the
resolved `git` version meets a minimum floor and inspects the config the checkout pulls in
(`.git/config`, the files it includes and the worktree's own config) for a hermeticity hazard
(a `credential.*` entry, an `http.extraheader` or `http.<url>.extraheader` entry, an
`includeIf.*` directive, or a `url.*.insteadOf`/`pushInsteadOf` redirect rule) that
ambient-credential neutralization cannot suppress by environment isolation alone. A config git
cannot read is refused too. The way out is to remove the entry from the file the refusal
names; there is no override flag. A config git cannot read is refused before any credential is
resolved. An entry of the kinds above is refused before git is given the credential or talks
to the remote — see
[push-hermeticity.md](push-hermeticity.md) for the full security contract: what ambient
credential machinery is neutralized on every credentialed call (including the
`$XDG_CONFIG_HOME/git/config` fallback global-config path), what cannot be neutralized and
is validated instead, and why.

#### Fixed git environment — optional, default off

With this setting on, git runs in the push use a fixed hook and config environment. Turn
it on with `CLAGENTIC_LOADOUT_FIXED_GIT_ENV=1`, or in the user-level config file
(`~/.config/clagentic/loadout/config.yaml`):

```yaml
fixed_git_env:
  enabled: true
  proxy: http://proxy.example.com:3128   # optional
  ca_file: /path/to/ca.pem               # optional, an absolute path
```

The environment variable (`1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`) wins over the
file. A repository's own config cannot turn the setting on or off. Any other value of
`enabled` or of the variable is refused. `ca_file` is an absolute path, after `~` is
expanded. With the setting on, the verb says on stderr which path each network operation
took; no such line means the setting is off. A `proxy` with a user name needs a password
too: git cannot ask for one here.

What it does, for `loadout-push` and for the fetches of `loadout-merge` and
`loadout-post-merge`:

- each network git command runs from a private bare repository that is created for the
  call and removed afterwards, to the address the destination check approved;
- fetched objects, the tracking ref and the upstream are written to the checkout by
  separate git commands;
- the repository's `pre-push` hooks run as their own step, with the arguments, standard
  input, directory and environment `git push` gives them. A non-zero exit of any of them
  stops the push before anything is sent and is reported as `local-hook-rejected`, and the
  message names `CLAGENTIC_LOADOUT_FIXED_GIT_ENV=0` as the way to push once without the
  setting;
- with git 2.54 or newer, git runs that step (`git hook run`): first the `pre-push` hooks
  the checkout's config defines (`hook.<name>.event`), in its order, then the hook file. A
  hook switched off there does not run. An older git runs no hook of a config, and neither
  does this step;
- a partial clone is served: the private repository fetches missing objects from the
  approved fetch address, and what a fetch brings is written into the checkout as a partial
  clone keeps it;
- a local path or `file://` destination is handled as with the setting off.

What differs with it on:

- a `pre-push` hook that itself talks to the remote, such as the Git LFS one, needs its
  own sign-in. It is not asked for a login: without one it fails and the push is refused;
- no other hook of the checkout runs during these git commands, neither a hook file nor a
  hook of the config; a hook of the config whose name holds an equals sign cannot be
  switched off, so it is refused with nothing sent;
- with git 2.54 or newer, what the `pre-push` hooks print on stdout and stderr is reported
  together;
- submodules are never pushed or fetched along;
- a fetch does not bring tags;
- `FETCH_HEAD` names the private repository's path instead of the remote's URL;
- proxy and certificate settings in the checkout's config are not used (a note says so).
  Use `proxy` and `ca_file` above, or the proxy and certificate environment variables git
  reads;
- other settings in the checkout's config for these network commands are not read either, such as `push.gpgSign`, `push.followTags`, `push.pushOption` or `http.postBuffer`;
- a partial clone is refused with nothing sent when it cannot be served: its fetch address
  is not an http(s) address; another promisor remote of it is on another host, uses a helper
  or a transport that is not allowed, or is not configured; its filter is not one of
  `blob:none`, `blob:limit=<size>`, `tree:<depth>` and `object:type=<type>`; or it holds
  promisor packs and no filter in its config. The message names the cause and the way out;
- git 2.32 or newer is needed.

Upgrading, with the setting on: `pre-push` hooks of the checkout's config now run with git
2.54 or newer, and a partial clone is served; neither is refused any more.

**Working-tree contention check — OPTIONAL, DEFAULT OFF, `push.contention_check`:** a
pre-flight READ, on the create-PR path only, that refuses when the checked-out branch
looks like another unit of work is already in flight in **this** checkout. Absent config,
or `push: contention_check: false` (the default): behavior is byte-identical to today —
the check never reads any git state at all.

Enable per-repo in `.clagentic/loadout/config.yaml`:

```yaml
push:
  contention_check: true
  # in_flight_branch_pattern: "^(feat|fix|chore|build|ci|docs|perf|refactor|style|test)/"
```

- `contention_check` (bool, default `false`) — the explicit opt-in switch.
- `in_flight_branch_pattern` (regex string, optional) — the pattern a checked-out branch
  name must match to count as in-flight work. Defaults to a Conventional-Commits-style
  `feat/`, `fix/`, `chore/`, etc. prefix.

**Why this exists, and why it looks like a stateless read instead of a lock:** a
stateful advisory lock built for this same problem in a prior design failed in
production within a day, in three specific ways this design avoids: (1) it acquired on one hook and released on another; the release did not always
fire, so a NORMAL successful dispatch could self-block until a 2-hour TTL expired — this
check holds **no state between invocations**, no lock file, no TTL, no release step, no
janitor; every invocation recomputes its verdict fresh from live git state. (2) it had no
operator-reachable override, which produced a circular dead end an entire follow-up task
failed to escape — `--override-contention-check` (below) is the **required** escape
hatch this design guarantees exists. (3) it only ever saw dispatcher-launched callers (a
dispatch-hook enforcement point is blind to direct operator use) — this check is wired
into the verb itself, so every caller goes through it.

**The dirtiness rule (adjudicated explicitly, per an operator directive that this
decision be stated plainly rather than left implicit):** the checked-out **branch name**
is the primary signal. Working-tree **dirtiness is a weaker, secondary signal, and is
never consulted independently** — it is only ever consulted (to add detail to a refusal,
never to trigger one on its own) once the branch name has already matched
`in_flight_branch_pattern`. On the default/protected branch, or any branch that does not
match the pattern, this check proceeds regardless of how dirty the tree is. This closes a
verified counter-example: a tree sitting on the default branch with several files still
showing modified — stale residue from a PR that had already merged hours earlier — is
correctly **not** treated as contention. A naive "dirty implies busy" rule would have
refused a legitimate write in exactly that state.

**The branch being pushed is never "other work".** A push always operates on the
checked-out branch, so that branch matches `in_flight_branch_pattern` on every call. It
(and its remote-tracking spellings) is excluded from the match; only a **different**
matching branch holding the tree counts as other work in flight.

**`--override-contention-check` — the required operator escape hatch:** when this check
refuses (`EXIT_WORKING_TREE_CONTENTION`, 34), pass `--override-contention-check` to
proceed anyway. The refusal and the override are both printed to stderr — an override
that fired leaves a visible trace, never a silent bypass. Use this when you know the
refusal is wrong: e.g. a stale feature branch nobody is actively working from.

**Known bounded gap — accepted, not closed:** a build agent that has not yet created its
own feature branch (still sitting on the default branch, about to start work) is
invisible to this check, because it keys entirely on the checked-out branch name. A
stateful lock covered exactly this window; a stateless read structurally cannot, without
reintroducing the state this check exists to avoid (see "Why this exists" above). This is
an accepted limitation, not a defect — a deployment that needs tighter coverage of that
specific window should not expect this check to provide it.

**Scope — `push.verb`'s create-PR path only:** `--update-pr` performs no working-tree
mutation at all (a metadata-only PATCH; see this section's own "`--update-pr` never
carries a `head_sha`" note above) and is never gated by this check — there is nothing for
it to protect there. `loadout-merge`'s own working-tree mutation (`merge.tree_sync`,
advancing a `--repo-path` checkout to the merged SHA) is a **separate** contention source,
tracked independently and out of scope for this check.

**Task-id guard — `push.task_id_guard_pattern`, DEFAULT BLOCK once configured:** an
OPTIONAL, deployment-configured regex checked against `--title` and every branch commit
subject before push, to keep an internal work-item identifier from reaching a PR title or
a non-squash branch commit subject — both become **permanent public history** the moment
they land, and neither is a Python string this package's own `src/`-scoped anonymization
guard (`tests/test_anonymization_guard.py`) can see (a PR title lives on the git host, a
commit subject lives in git metadata). **On a fresh install, with no pattern configured,
this guard is a strict no-op** — nothing is inspected, nothing is blocked, behavior is
byte-identical to before this feature existed. **The moment a repo configures a pattern,
the default enforcement mode is `block`** — this is a deliberate, operator-pinned default,
defensible specifically *because* the guard is otherwise inert: block-by-default only ever
affects a deployment that has already opted in by supplying a pattern of its own. **To turn
it off (or weaken it to a warning) for a repo that already configured a pattern, set
`push.task_id_guard_mode` right alongside the pattern** — see the example below.

```yaml
push:
  task_id_guard_pattern: "\\bJIRA-\\d+\\b"   # example only -- no pattern ships by default
  # task_id_guard_mode: block   # off | warn | block -- default once a pattern is set: block
```

- `task_id_guard_pattern` (regex string, optional, **absent by default — no pattern ships
  with this package**) — the deployment's own internal work-item-identifier shape. Reuses
  the SAME configurable "opaque `task_id`" concept this package already uses elsewhere
  (never a fixed prefix, or any other single tracker's convention, baked into product
  code) — a deployment on Jira, Linear, or any other tracker supplies its own pattern.
  **Absent: the guard never runs at all**, on either surface, regardless of
  `task_id_guard_mode`.
- `task_id_guard_mode` (`off` | `warn` | `block`, optional) — enforcement mode, consulted
  ONLY once `task_id_guard_pattern` is set. `off`: pattern recorded but this surface stays
  inert (a legitimate configuration for a deployment that wants the pattern available for
  a future surface without enforcing it here yet). `warn`: a match prints a warning naming
  the offending field, the matched value, and this config key, and the push proceeds.
  `block` (**the default once a pattern is configured**): the same match refuses the push,
  exit `EXIT_TASK_ID_GUARD_VIOLATION` (35).

**What is checked, and what is deliberately exempt:** `--title` (both PR-open and
`--update-pr`), and every commit subject (first line only) in `<fetched --base>..HEAD` —
regardless of `--merge-method`, since a squash/rebase-merge repo still carries the branch
commit in its own history even though the final merge commit's subject is rewritten from
the title. The PR body's `Task: <id>` trailer (`--task-id`) is **never** inspected by this
guard — it is the sanctioned, provenance-carrying home for a work-item reference and is out
of scope by construction (this guard never reads a PR body at all). The trailing
`(#NN)` Conventional Commits PR-reference form is unaffected — this guard only ever
matches the caller-configured pattern verbatim, with no additional stripping.

**The refusal names the config key that enabled it**, so the message itself is a pointer
back to this section — no need to already know this doc exists to find your way here from
a live refusal.

**Dependency this default relies on, recorded so a future change surfaces it:**
block-by-default is defensible *only* because the guard is inert with no pattern
configured. If a built-in default pattern is ever shipped, or the guard is ever made active
without explicit configuration, this default must be revisited — see
`clagentic_loadout.task_id_guard`'s own module docstring for the same note colocated with
the code.

**Repo-declared verification — `push.verify`, DEFAULT NO-OP:** a repo can declare the
commands that prove a change works, and `loadout-push` runs them as part of pushing, so
"it was actually run" does not depend on the builder remembering. No `push.verify` key
means behavior is byte-identical to a build without this feature.

```yaml
# .clagentic/loadout/config.yaml
push:
  verify:
    - name: unit tests
      argv: ["python3", "-m", "pytest", "-q"]
      timeout_seconds: 900     # optional, default 600
```

- `name` (non-empty string, unique) — shown in the PR body and in a refusal.
- `argv` (non-empty list of strings) — an argument list, executed with **no shell**: no
  expansion, pipes, or redirection. Wrap a shell pipeline in an explicit
  `["sh", "-c", "..."]` entry if you need one.
- `timeout_seconds` (finite positive number, optional; `.nan` and `.inf` are rejected) — on expiry the command's whole process
  group is killed and the check fails as a timeout.
- `detached_recorded` (boolean, optional, default `false`) — see below. Valid only for an
  entry whose `argv` is a `clagentic-loadout test run ...` command and names neither
  `--detach` nor `--expect-head`; any other entry with it is a config error naming the entry,
  exit `EXIT_VERIFY_CONFIG_INVALID` (39).
- `env_passthrough` (list of environment variable names, optional) — variables copied from
  the pushing process into this check's environment on top of the built-in allowlist.
- `network` (boolean, optional, default `false`) — declares that the command needs the network.
- `cache_env` (list of upper-case environment variable names, optional) — toolchain cache
  variables (for example `[GOCACHE]`) that the launcher sets to fresh directories inside the
  sandbox's one writable directory, overriding the caller's value. The cache is cold on every run
  and removed with it; there is no persistent cache, because an earlier run of a change under test
  could poison it for a later gate run. A path, a value with `=`, a lowercase name, `TMPDIR`,
  `PATH`, `HOME` or any `LD_*` name is refused naming the key and the value. It has no effect on
  an entry that is itself a gate-store verb (below), which applies its own repository's profile.

Each entry runs inside the child sandbox
([session-profile.md](session-profile.md#gate-store-verbs-and-the-child-sandbox)): filesystem
read-only, a fresh private `TMPDIR`, no network unless `network: true` (the Verification section
then says so). A host that cannot build the sandbox gives a check that could not start, so the
push is refused with the reason. An entry that is itself a gate-store verb
(`clagentic-loadout test run`, `lint run`, `build run`, `push`, `loadout-push`, written with the
bare command name) sandboxes its own command and runs as written.

**When it runs.** On the create-PR path, in the pushing checkout at the head being
pushed (after bot-identity re-authoring settles it), before any ref moves and before the
PR is created. Entries run in order and stop at the first failure. On `--update-pr` it
runs whenever the update could carry new work: a body is being written, or the checkout
has commits ahead of its upstream (or the upstream cannot be determined) — and only when
the checkout's HEAD equals the PR's live head SHA, read from the host before anything
runs. `--update-pr` never pushes, so a checkout on any other commit would verify code the
PR does not contain; in that case nothing runs, no `## Verification` section is appended,
and one stderr line names both SHAs (checkout HEAD and PR head). If the PR head cannot be
read, verification is skipped the same way (never run against an unconfirmed SHA). Commit
SHAs may be 40-hex (SHA-1) or 64-hex (SHA-256 object format). On `--update-pr` a checkout
with uncommitted changes (tracked, staged or unstaged, untracked non-ignored files, or a
changed submodule, whatever the repository's own submodule ignore settings say) is
treated the same way: nothing runs, no section is appended, and one stderr line gives the
number of dirty entries as `git status --short --ignore-submodules=none` shows them (an
untracked directory is one entry), labels the tree `untracked-only` when every entry is untracked, and lists the first
five entries with an `and M more` tail. The create path is unchanged by this gate. With no
body supplied, the `## Verification` section (or the skip notice) is still written: it is
appended to the PR's existing body, never replacing it, whatever body-mode flag was given.
A metadata-only update provably without new commits skips, and it says so on stderr.
`--dry-run` pushes nothing and does not run it.

**Reusing a passed run.** When a passed verdict record already exists for every declared
check, in this repository (`owner/name`), at the exact head, and its tree matches the head's
tree, the checks are not run again; the section names each reused record instead
(see [Verdict records](#verdict-records)). Two entry points use it: `--update-pr` when the
checkout is the PR head, clean, and has no commits ahead of its upstream; and the create
path when the branch is already on the remote at the checkout's head (read with
`git ls-remote`) and the checkout is clean. A missing, failed or other-repository record, a
record at another head or tree, one declared check without a record, a dirty tree, or commits
not yet on the remote all run the checks as before. `--skip-verify` is unchanged. Reuse
writes no new record.

Known limitations of the `--update-pr` gate:

- HEAD and tree state are read once before the run, so a change to a shared checkout
  during the run is not detected (the write-verb contention check covers concurrent work).
- Git-ignored files do not count as dirty.
- A repo whose per-repo config is untracked and not ignored reads as dirty and always
  skips (a safe skip, stated on stderr).

**What it records.** On success a `## Verification` section is appended to the PR body:
each check's name, exit status, and the bounded tail (last 2000 characters) of its stdout
and stderr, passed through the same redaction as other push output. On `--update-pr` the
section also starts with a `Tested commit: <sha>` line naming the commit the checks ran
against. The section sits in a marked block, so a later `--update-pr` replaces it in place
instead of adding a second one.

**Result field.** The `--update-pr` JSON result carries an additive `verification` field:
`ran`, `skipped_not_pr_head` (the checkout is not the PR head, or the PR head was
unreadable), `skipped_dirty_tree` (the checkout has uncommitted changes),
`skipped_no_new_commits`, `skipped_flag` (`--skip-verify`), or `none` (nothing
configured), or `reused` (no check ran; `reused_records` lists the record ids relied on and
`verification_sha` the head). When it is `ran`, `verification_sha` holds the commit the checks
ran against. The create-path result carries `verification: "reused"` and `reused_records`
only when a passed run was reused; otherwise it is unchanged.

**Failure.** A non-zero exit, a timeout, or a command that cannot start refuses the
push, exit `EXIT_VERIFY_FAILED` (38), naming the check and printing its output tail. The
message shows the executable and how many arguments were hidden, never the arguments.
A malformed `push.verify` value exits `EXIT_VERIFY_CONFIG_INVALID` (39); that includes an
explicit `verify: null` (only an absent key means "not configured"). Output is captured
incrementally and only the bounded tail is kept, so memory stays flat however much a
check prints.

**Ending a check.** A check that times out, or is ended by an interrupt or a termination
signal sent to the push, is ended with everything it started, including a process in a
session of its own (a `clagentic-loadout test` check starts its test command that way), so
no process of the check is left running. While a check runs, the line the test verb prints
when it starts a run (`clagentic-loadout test: run <run id> started: ...`) is passed on to
the push's stderr as it appears, so a check that is later ended still leaves the run id to
read with `clagentic-loadout test report`. No other output of a check is passed on; the PR
body keeps the same bounded, redacted tail as before.

**Recorded detached form (`detached_recorded: true`).** `timeout_seconds` is wall time around
the whole check, so a `test run` that queues on the host test lock has its wait counted and the
push has to stay open for all of it. An opted-in entry is not waited for. The first
`loadout-push` (create path or `--update-pr`) appends `--detach --expect-head <head>` to the
entry's argv, so the run queues and is bounded by its own `--timeout` and lock-wait budget,
records a pointer to the run, and exits `EXIT_VERIFY_PENDING` (40), pushing nothing. It prints
one JSON line on stderr: `{"result": "pending", "verification": "pending", "head_sha": ...,
"checks": [{"entry": ..., "run_id": ..., "state": "started"}]}`. Call `loadout-push` again with
the same arguments (`clagentic-loadout test report <run id> --wait` waits for the run). The
passed-record reuse (above) is consulted first, so a head whose every entry already has a
passed record starts nothing. The pointer is keyed by repository, checkout path, head, the head's tree and the
entry's name and argv (each checkout has its own), and is kept under
`CLAGENTIC_LOADOUT_DETACHED_VERIFY_DIR` (else the user-level `push.detached_verify_dir`, else
`<user config root>/state/detached-verify`), never in the checkout. A call holds an `flock` on the
key's `.lock` file beside the pointer while it reads, starts and retires, so concurrent calls
start one run; the kernel releases it when the call ends or dies, and the run does not hold it.
A call that cannot take the lock within 135 seconds exits `38` and says so. The lock file is left
in place. A call at another head, tree or entry starts a fresh run.

A dirty checkout starts no run, because a run of it would record a dirty tree and never be
accepted. What the call does depends on its path:

- **Create path.** With a bot identity resolved, unstaged changes to tracked files stop the push
  before any check, exit `36`. Otherwise an entry with no run recorded for the key exits `38`. An
  entry that has one reads it as below: that run is of the head being pushed.
- **`--update-pr`.** Every `push.verify` check is skipped on a dirty checkout, detached entries
  included; no run is started or read, the skip is stated, and the update goes on.

The run is started, and its store read, with the entry's child environment (`env_passthrough`
applies), so name `CLAGENTIC_LOADOUT_TEST_REPORTS_DIR` there when it is overridden. The start also
gets `CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE`, `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`, each
only when set, so that the run is [placed](repo-test.md#starting-a-detached-supervisor-in-its-own-scope)
as for any other `--detach`. An entry with `--isolated-home` keeps the last two from the
[test command](repo-test.md#per-run-home-and-environment); the start still gets them.

The next call reads the run through the test store:

| The run is | The call |
| --- | --- |
| queued or running | `EXIT_VERIFY_PENDING` (40) again, same run id, no second run |
| complete, 0 failed, command exit 0, clean tree, same head and checkout | the check passed: the push goes on, the PR body's Verification section names the run id, and the `push.verify:<name>` verdict record is written by the push's usual record step (create path: after the remote readback; `--update-pr`: after the check) |
| complete with failing tests | `EXIT_VERIFY_FAILED` (38), as an in-call failure: the check is named with the run id and the failure, and `--update-pr` leaves the same failing verdict record (exit 70). The pointer is retired |
| stopped, interrupted, timed out, not started, unrunnable, unreadable, or recorded at another head, checkout, tree state or mode (tier, files) | `EXIT_VERIFY_FAILED` (38) naming the run, its state and why; the pointer is retired so the next call starts a fresh run. No verdict record is written, so a stopped or interrupted run never displaces a completed pass |

`timeout_seconds` is not used by a detached entry. Entries without the key run in the call as
before; in a mixed list the detached ones are started or read first, and the push goes on only
when every entry has passed.

**`--skip-verify`** bypasses the run. It is never silent: it is logged to stderr and a
`## Verification` section stating the checks were SKIPPED (with their names) is written
into the PR body. With no `push.verify` configured it does nothing.

#### New public symbols with no caller and no test

Beside the breaking-interface report (see [interface.md](interface.md#at-push)), the verification
step reports the public symbols the branch adds that nothing at `HEAD` calls or tests. It runs
under the same condition (a base ref that resolves, the merge base with it, and `HEAD`), before any
check, and writes to standard error only: it never changes the exit code, the PR body or the
verification outcome, and no gate reads it. One line per symbol:

```
push: new public symbol with no caller and no test at <head sha>: <path>::<name>
```

An added public symbol is a top-level `def` or `class` whose name does not start with `_`, in a
non-test `.py` file, or a name a non-test JavaScript file (`.js .jsx .mjs .cjs`) exports, present at
`HEAD` and absent from the same file at the merge base. The JavaScript export forms are
`export function|class|const|let|var NAME` (only the first declarator of a `const`, `let` or `var`
statement is discovered, so `export const a = 1, b = 2` adds `a` alone; a destructuring pattern such as
`export const { a, b } = o` is not read and adds no name), `export { a, b as c }` (a re-export from another module
is not an addition), `export default function|class NAME`, `module.exports = { a, b: c }` (the keys),
`module.exports.NAME = ...` and `exports.NAME = ...`. A caller is an identifier reference to the name
in any file of the same language at `HEAD`, other than the symbol's own definition and its own export
statement; a test is such a reference in a test file (see [The impact section](#the-impact-section)).
A string, a comment or a Python `__all__` entry is not a reference, so a name that appears only in
`__all__` is reported. Calls made by `getattr`, by index or by a string are not resolved, so a symbol
used only that way is reported too. A file that cannot be read or parsed is skipped. At most 25
symbols are listed (the constant `push.uncalled_report.REPORT_CAP`) and the rest are counted in one
line. A base that does not resolve prints nothing; a tree that cannot be read prints one
`push: new public symbols not computed: ...` line.

#### Removed behaviour

Under the same condition, the step also reports the test cases, public symbols and command-line
verbs the branch removes between the merge base and `HEAD` (what an item is, the languages covered
and what is not computed are in [The removal ledger](#the-removal-ledger)). One line per item on
standard error, never changing the exit code, the PR body or the verification outcome:

```
push: removed at <head sha>: <item> (<kind>)
```

At most 25 are listed (`push.removed_report.REPORT_CAP`) and the rest counted in one `push: and N more
removed at <head sha>` line. A base that does not resolve prints nothing; a tree that cannot be read
prints one `push: removed behaviour not computed: <reason>` line.

**Trust model.** Like the review carrier above, `push.verify` names commands this
process executes, but the repo-level placement is deliberate and differs from the
carrier rule: a review carrier runs where a cloned, untrusted repository could pick the
command, whereas these commands run in the pushing checkout, as the pushing user, against
that same checkout's own content — the person who can edit this file can already run
code there (a Makefile, a git hook, a test file). No credential-minting or cross-repo
surface is involved, so it stays repo-local rather than user-level-only. Do not run
`loadout-push` from a checkout you do not trust. The child runs with an allowlisted
environment, not the caller's own: `PATH`, `HOME`, `TMPDIR` and the locale variables (`LANG`, `LANGUAGE`, `LC_ALL`,
`LC_CTYPE`, `LC_COLLATE`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NUMERIC`, `LC_TIME`, `LC_ADDRESS`,
`LC_IDENTIFICATION`, `LC_MEASUREMENT`, `LC_NAME`, `LC_PAPER`, `LC_TELEPHONE`) only, so
tokens and API keys in the pushing process are not inherited, and the minted push
credential is never added. An entry that needs more names them in `env_passthrough`.

### Verdict records

A **verdict record** is what one gate measured of one exact commit. The steps that
already measure a commit each write one, and `loadout-merge` reads them back for
the head it is about to merge. A gate that did not run has no record, and the
merge reads that absence as a refusal. Absence is never a pass.

**The record.** The published contract is
[`verdict-record.schema.json`](../src/clagentic_loadout/schemas/verdict-record.schema.json)
(`schema_version` 2; readers accept 1 and 2). Fields:

| field | meaning |
| --- | --- |
| `schema_version` | version of this shape: `2` for a record that carries `docs_only`, `1` for every other record |
| `id` | `YYYYMMDDTHHMMSSZ-<8 hex>`; the handle `loadout-record show` reads by |
| `gate` | which gate measured: `reviewer:<role>`, `pre_check:<label>`, `push.verify:<entry name>`, or the bare `ci` |
| `head_sha` | the exact commit measured (40 or 64 hex digits). For a push, the head read back from the remote after the push |
| `tree_sha` | the tree of `head_sha`, when known (null otherwise) |
| `repo` | `owner/repo`, when known. A record naming another repository does not count |
| `spec_hash` | hash of the acceptance specification measured against; **null until a specification is attached to the change** (the slot exists, nothing writes it yet) |
| `tool` | what measured (`loadout-push`, `loadout-review-post`, `loadout-merge`, or `verdict-fence`) |
| `exit` | `0` passes; anything else is a failed measurement |
| `started`, `finished` | UTC timestamps, to the second |
| `evidence_ref` | where the evidence lives (`comment:<id>` for a posted verdict), or null |
| `waiver` | reserved for the merge record: a stated reason a gate was waived. Null; nothing writes it yet |
| `docs_only` | version 2 only, on a review record: the docs-only object (classification, allowlist source, justification, spec hash, accepted, rejection reason) of a review that took the lighter docs-only path or rejected its justification. See [Docs-only review](#docs-only-review). Absent otherwise |

Gate names come from configuration the caller already holds: reviewer roles from
`merge.required_reviewer_roles` and `--required-reviewer`, pre-check labels from
`merge.pre_checks` (the step's `description`, else its command), entry names from
`push.verify`. No role or check is listed in the code.

**Where each record is written.**

| gate | written by | when | `head_sha` |
| --- | --- | --- | --- |
| `push.verify:<name>` | `loadout-push` | create path: after the post-push remote readback, only when the remote head read back equals the commit the checks ran against. `--update-pr`: after the checks run at a checkout proven to be the PR head, pass or fail | the head the remote holds / the PR head |
| `reviewer:<role>` | `loadout-review-post` (and so `loadout-review post`) | after a verdict post whose landed fence read back byte-identical | the `--verdict-head-sha` |
| `pre_check:<label>`, `ci` | `loadout-merge` itself | at merge time, after the check passed, for the head about to be merged; `--report-only` writes them too | the PR's live head |

A `push.verify` run that produced no test result leaves no record, so it never
displaces a completed one at the same head: a command ended by a signal (a negative
exit), or the test verb (`clagentic-loadout test run`) exiting `73` (its lock wait ran
out, it passed its own timeout, or it left no report). `loadout-push` names the run on
stderr; with no other record the gate reads as not measured and the re-measure path
applies. A check that passed its own `timeout_seconds` is still recorded as a failure.
Records an older release wrote with a negative exit stay failing records.

A step that cannot leave a record (the store is unwritable, the remote head could
not be read back) says so on stderr and does not undo the work it already did;
the gate then reads as not measured. `loadout-push` never records against a head
it could not confirm: a run that completed but whose pushed head cannot be read
back leaves no record. A create-path run that fails its checks pushes nothing and
records nothing; an `--update-pr` run that fails its checks records the failure
and refuses.

**Where records live.** One file per record, `<root>/<head sha>/<id>.json`, written
atomically and readable by every user on the host (the identities that measure are
not one process). The root is, in order: `CLAGENTIC_LOADOUT_VERDICT_RECORDS_DIR`,
the user-level `verdict_records.dir` setting, then
`<user config root>/state/verdict-records`, so an unconfigured deployment writes
and reads records with no setup. A deployment whose identities do not share one
home directory points all of them at one shared location with the variable or the
setting. A spawner that filters the child environment must pass
`CLAGENTIC_LOADOUT_VERDICT_RECORDS_DIR` through, or give each identity the same user
config root; otherwise each identity resolves a different default root and one
identity does not find the records another wrote. A root the tool creates itself is
mode 0755, so only its creator can write (single-user by design). A head directory
created under an existing root takes that root's permission bits, setgid included:
a multi-user deployment pre-creates the root once with a shared group (for example
mode 2775) and every identity in that group can write. `loadout-record show` exits 3
when the root cannot be read and 41 when a record is invalid. A root inside the checkout under review is refused, since the pull request
could write it; code running as the same user as the reader can still write the
root (the optional pre-checks sandbox, `merge.pre_checks_sandbox`, is the control).

**How the merge reads them.** For the head it is merging, and for each required
gate, `loadout-merge` reads the records filed under exactly that head (a record at
any other head says nothing about this one). The newest record by finish time
decides, per evidence comment: a record that cites a comment is keyed by it, and the
merge's own ruling-applied evaluation of that comment's fence replaces the stored
record for it. Across comments the verdict is a union, so a failing record that no
ruling, base disposition or [reviewer clearance](merge-authority.md#reviewer-clearance)
covers blocks, whatever was finished later. Passing is
measured, anything else is a failed gate, and no record at all
is **not measured**. The refusal names every such gate, the head expected and the
head of the record found (or `none`):

```
not-measured: 1 required gate(s) have no passing verdict record at the exact head <sha> being merged. ...
  - gate 'reviewer:some-reviewer': expected a record at head <sha>, record found for head <older sha>
```

The refusal uses the merge verb's existing gate-refusal exit code,
`EXIT_GATE_RESULT_BLOCKED` (`24`). No flag was added, removed or renamed, and no
exit code changed. The existing fence checks are not weakened: a reviewer role
still needs a passing verdict fence at the head, and the record is additional.

**What is required** is exactly what the merge configuration already requires:

- one record per required reviewer role (the union of `--required-reviewer` and the
  repository's declared roles; roles lifted by `--ignore-repo-gate` are not required);
- one per configured pre-merge check, unless `--skip-pre-checks` was given;
- the CI read;
- one per `push.verify` entry, when the repository configures `push.verify` in the
  config file under `--repo-path`. A `push.verify` declaration that cannot be read
  refuses the merge: the gates the repository requires cannot be known.

**Upgrading with pull requests in flight.**

- *Reviewer roles.* A verdict fence posted by an earlier release that the fence
  checks already accept, and whose head is exactly the PR head, is read as that
  role's record (`tool` is `verdict-fence`, `evidence_ref` is the comment). It goes
  through the same reader as a stored record; it is not stored. A fence for another
  head stays not measured, and the refusal names the gate and both heads. A role
  with no fence at the head is refused as before, with the not-measured line added.
- *Pre-merge checks and the CI read.* `loadout-merge` writes these itself at merge
  time, so a pull request whose other gates ran under an earlier release needs
  nothing for them.
- *`push.verify`.* A pull request pushed before the upgrade has no verification
  record, and a repository that configures `push.verify` now requires one. It can
  be re-measured at the same head, with no new commit, through an existing path:
  from a clean checkout of exactly the PR head run
  `loadout-push --update-pr --pr <n> --append-body` (with a staged body), which
  re-runs the configured commands and leaves their records. The refusal message
  says so.

**Reading a record.** `loadout-record` (also `clagentic-loadout record`) is read-only:
records are written by the steps that measure, never by hand.

```
loadout-record show RECORD_ID
loadout-record list --head SHA [--gate GATE]
```

`show` prints one record by id; `list` prints the records filed under one commit,
and names any file in that directory that did not read as a valid record. Exit
codes: `0` ok, `1` usage, `3` the records root cannot be used, `40` no record has
that id, `41` the record exists but is not valid. `loadout-record review` reads a
different store; see [Review records](#review-records).

### Review records

A **review record** keeps what one posted review judged, keyed by the id of the
comment it landed as, so a later audit can compare two reviews of the same commit
finding by finding and see where each was cut into chunks. The comment fence holds
the findings but not the chunk boundaries.

**When it is written.** `loadout-review post` writes one record after the posted
comment was read back with its verdict block verified, whatever happens after that
(a head that has since moved included). A post whose comment was not verified writes
no record, and its result says so in `record.reason`. A record that cannot be
written does not change the post: the review stands, the exit code is the one the
post would have returned, and the result carries `record: {"written": false,
"reason": ...}` (the reason is also printed on stderr). A successful write reports
`record: {"written": true, "comment_id": ..., "path": ...}`. Posting again to a
comment that was reused rewrites the same record.

**Schema.** The record's shape is the published
[`review-record.schema.json`](../src/clagentic_loadout/schemas/review-record.schema.json).
`post` validates a record against it before writing, and a record that fails is not
written and is reported as a write failure above; `loadout-record review` validates
every file it loads against the same schema and exits `41`, naming the failing field
path and the file.

**Fields** (`schema_version` 1):

| field | meaning |
| --- | --- |
| `comment_id` | the verified comment's id, as a string of digits |
| `repo`, `pr`, `head_sha` | the pull request and the exact commit reviewed |
| `role` | the reviewer role that posted |
| `policy_base_sha` | the base revision policy was read from, or null |
| `spec_hash` | the spec the review was measured against, or null when none was given |
| `engines` | the engines that answered the run's chunks, as stated in the fence (empty for a findings file with no run record) |
| `recorded_at` | UTC time the record was written, required; the reader picks the newest of several heads by it |
| `findings.evaluated` | every finding as the evaluator saw it |
| `findings.open` | the findings the computed verdict blocks on and holds open |
| `findings.advisory` | findings kept out of judgment on the lighter docs-only path |
| `dropped` | the candidates dropped by the caller, each with its `reason` |
| `withheld` | only when the review withheld or settled candidates (`schema_version` 3): `dropped` and `open` counts, `open_ids`, `settled_ids`, and `companion` (`written`, and `reason` when not). Nothing of a candidate |
| `chunks` | one entry per chunk: `index`, `files`, and `hunks`, the spans each hunk covers (`file`, `first`, `last` in the new numbering, `old_first`, `old_last` in the old). `hunks` is null when the findings file predates span recording, and `chunks` is null when the findings file carries no chunk record (a bare findings array) |

`loadout-review run` writes the same spans into each `chunks[]` entry of
`findings.json`, additively; a reader that does not know `hunks` ignores it.

**The private companion, and who can read what.** A record is readable by every user of the
host, so it holds nothing of a withheld candidate. The candidates in full (each open one with
its `withheld_id`) and the reasons for settling are in a second file beside it,
`<root>/<head sha>/<comment id>.private.json`, mode `0600` from its creation, also when it
replaces one: the user that wrote it can read it and no other. An identical body is not posted
twice, so a second post can be written for the same comment: the entries already in the file
stay and the new ones that differ are added, and a file that cannot be read is not overwritten.
It is written with the store's
own writer and refusals, and no listing or lookup of records takes it for a record. A companion
that cannot be written is reported in the `post` result (`companion`) and on stderr, changes no
exit code, and the record says so; the `post` result holds the full text in any case.
`loadout-review open` reads it, and without it, or without the right to read it, lists the id
and says why. The files the review evidence store keeps for such a review are owner-only too
(see "Where evidence lives" above).

**Where records live.** One file per record, `<root>/<head sha>/<comment id>.json`,
in the shared head-keyed store: written atomically, readable by every user on the
host, a root inside the checkout under review refused, and the same permission rule
for a multi-user deployment as the verdict records store. The root is, in order:
`CLAGENTIC_LOADOUT_REVIEW_RECORDS_DIR`, the user-level `review_records.dir`
setting, then `<user config root>/state/review-records`. A spawner that filters the
child environment must pass the variable through, or give each identity the same
user config root. Nothing prunes the store.

**Reading one.**

```
loadout-record review COMMENT_ID [--head SHA]
```

prints the record as JSON. It is read-only and needs no credential. A comment id
can be reused after the head moves, which leaves one record per head. Without
`--head` the record with the newest `recorded_at` is printed (equal times break on
the head sha) and stderr names the other heads that hold the id. `--head` takes a
full commit sha and prints exactly that head's record; with none there it exits
`40`. Exit codes: `0` ok, `1` the id is not decimal digits or `--head` is not a
full sha, `3` the root cannot be read, `40` no record for that comment id (or at
that head; the message names the resolved root), `41` a file is not a valid record:
a missing or mistyped field, a chunk whose `files` are not all strings, or `hunks`
that are not null or a list of spans. The message names the field.

### `loadout-merge` — the merge gate

`clagentic_loadout.merge.verb`. **This is the load-bearing release gate**
— the code that decides whether a PR actually lands. `--platform`
(`forgejo` | `github`, mandatory) selects only which backend fetches gate
facts and executes the merge call; the gate chain itself runs identically
on both platforms:

1. Namespace guard (config-driven allowed-namespace set; refuses before
   any credential mint or network call).
2. Merge-authority check (`merge.authority` — a fail-closed
   `AuthorityProvider` seam; see
   [docs/merge-authority.md](merge-authority.md) for the full
   identity-binding model, the fail-closed guarantee, how to configure your
   own attestation source, what the built-in fallback grants, and the
   git-host attestation mark posted after a successful merge).
3. Platform guard (both directions, fail-closed) → credential resolution.
4. Stale-head-SHA refusal (`--expected-head-sha` vs. the PR's live current
   head, read fresh from the resolved platform's own API).
5. Reviewer-verdict fences (`merge.verdict`) — for each
   `--required-reviewer name:login`, locate that login's latest PR
   comment, parse the fenced ` ```review-result``` ` block, refuse on
   missing/malformed/stale/blocking. **Multi-fence refusal, enforced by
   default:** see "Multi-fence verdict bodies" below.
6. Diff-scope cap (`merge.diff_scope`) — refuse a PR whose changed-file
   count exceeds `--max-changed-files`.
7. PR-title gate (`merge.title_gate`, Conventional Commits grammar; a
   logged `--skip-title-check` bypass exists).
8. **CI-status gate (`merge.ci_status`).**
   Reads CI evidence at the PR's HEAD from the resolved platform (Forgejo:
   combined commit status + `/actions/tasks` runner-activity evidence;
   GitHub: combined commit status + `check-runs`). **An EMPTY result (zero
   commit-status entries AND zero check/workflow runs) is an EXPLICIT
   PASS, not a missing gate** — many repos have no CI
   runner wired up **by design** ("runner explicitly out of scope
   -> deletion not stub"), and so has a pull request of this repository that does not
   change the push code (its one workflow runs for those that do). A gate that failed closed on "no CI data"
   would falsely refuse every merge in such a case. Observed directly on
   this repo's own history at a real PR's head commit: the combined-status
   endpoint returned an empty state and `/actions/tasks` reported
   `total_count: 0` — expected, not a red. A **non-empty** result gates on
   the real combined state: `"success"` passes; `"failure"` / `"error"` /
   `"pending"` / any other non-empty value refuses, reporting the actual
   state and evidence counts seen. Unreachable/non-200 from either endpoint
   is a `GateFactUnavailableError` exactly like every other gate-fact fetch
   here — a read failure is never conflated with the genuine empty-CI pass
   case. See `merge.ci_status`'s module docstring for the full decision.
8d. **Verdict records.** A gate output is a record or a refusal. For the exact
   head about to be merged, every gate the configuration requires must have a
   passing record: each required reviewer role, each configured pre-merge
   check, the CI read, and each `push.verify` entry when the repository
   configures it. A gate with no record at that head is **not measured** and
   refuses with `EXIT_GATE_RESULT_BLOCKED` (`24`), the existing gate-refusal
   exit code. See "Verdict records" below for the schema, where each record
   is written and how this step reads them.
9. Only if every gate above passes: execute the merge via the resolved
   platform's `merge_pr` (Forgejo or GitHub, both through the
   redirect-hardened shared transport).

**Merge-path fetch destination.** Before the merge path runs a git fetch of the
base branch, the base branch's tracking remote must be a configured remote whose
fetch destination is an http(s) URL with the scheme, host and port of the platform, or a local path
or `file://` URL. ssh, scp-style, `git://` and remote-helper destinations are
refused. A refusal exits `1` before any git network call, with a message that
names only the category of the refusal. An anchored (http(s)) fetch authenticates
with the minted merger credential and never with an ambient credential: the fetch
reads no global or system git config, so a user-level `url.insteadOf` or
`safe.directory` does not apply to it. A local fetch carries no credential.

Any gate failure refuses and exits non-zero; the merge is never attempted
on a partial pass. Both the Forgejo backend (`merge.forgejo_backend`) and
the GitHub backend (`merge.github_backend`) are landed and CLI-reachable
via `--platform`.

**`--merge-method` actually controls the merge:**
`--merge-method` (default `"merge"`) is forwarded verbatim to the resolved
backend's `merge_pr` — GitHub's own `merge_method` field, or Forgejo's `Do`
field. The flag also gates the branch commit-subject check (step 7b above):
that check's no-op-on-non-merge logic depends on the SHAPE that was actually
requested, so both the merge-method forwarding and the commit-subject gate's
own condition are derived from the same resolved value, never allowed to
silently diverge from one another.

**Commit types.** The title gate, this check and `loadout-push`'s own two checks read one list:
`feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `style`.

**Accepting single commits — `--accept-commit-subject <commit id>=<reason>`:** for a commit whose
subject cannot be changed (for example because other work is built on its id), name it by its full
40-character lowercase-hex id and give a reason: one line, not blank, everything after the first `=`
(so it may hold commas and further `=` signs). Repeatable. Only the named commits are left out of the
grammar check; every other commit is still checked, and the task-id guard below still sees all of
them. Each accepted commit is printed with its subject and reason on stderr (and on stdout under
`--report-only`) and listed in the result's `accepted_commit_subjects` as `{sha, subject, reason}`; the
key is absent when nothing was accepted. A name that is not a commit of the pull request, whose
subject is valid anyway, or given when the check does not run, is said on stderr and changes nothing.
The merge-completion attestation gains an `Accepted commit subjects` row holding each accepted commit's
id, subject and reason; a merge that accepted none has no such row.
A malformed value, or one id given twice, exits `1` before any call to the host.
`--skip-commit-check` still turns the whole check off.

**The whole commit list or none.** On GitHub the compare is read page by page
(its [documentation](https://docs.github.com/rest/commits/commits#compare-two-commits): at most 250
commits without paging parameters); Forgejo's compare route declares no paging parameters and answers
with every commit. Fewer commits than the host's `total_commits`, or no usable `total_commits`, is an
unreadable gate fact (exit `27`), with both numbers named.

**Task-id guard on branch commit subjects — `push.task_id_guard_pattern`, DEFAULT BLOCK
once configured:** on the SAME `--merge-method='merge'` (real, non-squash) condition as the
commit-subject grammar gate above, `loadout-merge` also checks each branch commit subject
against the deployment's own configured `push.task_id_guard_pattern` — the identical
config key and shared enforcement module (`clagentic_loadout.task_id_guard`)
`loadout-push`'s own pre-push check already applies (see that verb's own "Task-id guard"
section above for the full key reference, the no-op-on-fresh-install behavior, and the
adjacent opt-out). **With no pattern configured, this is a strict no-op**, identical to the
push-time surface; once configured, the default mode is `block`, exit
`EXIT_TASK_ID_GUARD_VIOLATION` (36). Read from the SAME `--repo-path` config root every
other repo-tier gate key in this section resolves through. This is the merge-time backstop
for the same defect the push-time check catches earlier and more cheaply — a task-id-bearing
subject on a real merge lands on the base branch **verbatim**, so this gate exists even
though the push-time check should normally have caught it first.

Forgejo's `Do` field accepts `merge` / `squash` / `rebase` (the same three
caller-facing tokens GitHub's `merge_method` accepts — requesting the same
`--merge-method` value produces IDENTICAL semantics on either platform) plus
two Forgejo-only shapes with no GitHub equivalent: `rebase-merge` (a rebase
that keeps a trailing merge commit) and `manually-merged` (an out-of-band
"someone already merged this, just record it" marker). An unrecognized
value is refused BEFORE any HTTP call, naming the value and the full valid
set (`merge.forgejo_backend.VALID_DO_VALUES`).

**Requested-vs-actual merge-shape check (`merge.merge_shape`):** without
this check, a requested squash/rebase that silently landed as a real merge
commit (or vice versa) would be undetectable from inside the tool — the only
way to find out would be a manual `git merge-base` run out-of-band, after
the fact. Whenever `--repo-path` is given (see "Working-tree
sync after merge" below), immediately after step 10's tree-sync advances the
local tree onto the verified merged SHA, `loadout-merge` reads back that
landed commit's ACTUAL parent count (`git log -1 --format=%P`, against the
already-fetched local object database — no extra network round-trip) and
compares it against what the requested `--merge-method` predicts: `merge` /
`rebase-merge` predict >= 2 parents (a genuine merge commit); `squash` /
`rebase` predict exactly 1. `manually-merged` and any unrecognized value
carry no shape prediction at all and are silently skipped (never a false
mismatch report).

A mismatch is **logged to stderr by default, never a hard failure** — see
the trade-off named explicitly in `merge.merge_shape`'s own module
docstring: hard-failing by default, in the SAME release that finally makes
`--merge-method` actually work, would turn "the flag now finally works" into
"the flag now finally works, or your merge starts refusing," for every
existing caller that has (unknowingly, per this exact defect) been getting a
different shape than requested. A repo opts into the stricter behavior via
`merge: enforce_merge_shape: true` in its own
`.clagentic/loadout/config.yaml` (default `false`) — see
`merge.post_merge_config.resolve_enforce_merge_shape`. When enforcement is
on, a mismatch is `EXIT_MERGE_SHAPE_MISMATCH`. The check itself never runs
at all for a bare API-only merge (`--no-post-merge-tree` / `--skip-post-merge`
with no `--repo-path`) — there is no local object database to read a parent
count from without a synced tree, and this check deliberately does not add a
second platform-API round trip to cover that case (see `merge.merge_shape`'s
own docstring, "SCOPE").

**Multi-fence verdict bodies (`merge.verdict`, `merge.post_merge_config`):**
a reviewer-verdict comment body is expected to carry exactly one fenced
` ```review-result``` ` block. Both TOOL-OWNED emitters now REFUSE to
construct a body that would carry two: `transport.git_host_api`'s
`--expect-verdict-block` (`build_expected_verdict_body`) and
`review.verb`'s `--verdict-review-status` route both reject a `--body-stdin`
`'body'` field that already contains a pre-embedded fence, rather than
silently appending a second one on top — a caller-input-shape usage error
(`EXIT_VERDICT_BLOCK_USAGE`), fired before any network call. This closes the
PRODUCER side of a defect where a caller that had already hand-embedded its
own fence in `'body'` ended up with a comment carrying two identical fences,
which the pre-existing last-fence-wins parse (`merge.verdict.
parse_verdict_block`) validated cleanly — including via `--verify-comment`'s
own self-check.

On the CONSUMER side — `loadout-merge`'s own reviewer-verdict gate
(`merge.verdict.read_reviewer_verdict`) — a multi-fence body is now **a
hard refusal by default**: a selected reviewer comment carrying more than
one fenced block raises `VerdictMalformedError` → `EXIT_GATE_RESULT_BLOCKED`,
via `merge.verdict.assert_verdict_block_count_at_most_one`, checked BEFORE
the ordinary parse. THE EVIDENCE FOR THIS DEFAULT: under the pre-existing
last-fence-wins parse, a comment body carrying a `blocking` fence followed
by a `clean` fence resolves to `clean` — a gate-bypass primitive, not a
benign ambiguity, sitting at the gate that decides what lands on `main`.
This is deliberately the INVERSE of `enforce_merge_shape`'s
WARN-BY-DEFAULT trade-off, not a copy of it: `enforce_merge_shape` guards a
flag every existing caller had been silently getting wrong regardless of
what they requested, so hard-failing by default would have turned "the
flag now finally works" into "the flag now finally works, or your merge
starts refusing," for callers with no way to have seen it coming. Here,
both known tool-owned producers of a reviewer-verdict body
(`--expect-verdict-block` and `--verdict-review-status`, above) now REFUSE
to construct a multi-fence body in the first place — there is no known-good
caller left for a permissive default to protect, and a caller who is
*still* somehow producing one has been getting a silently mis-parsed
verdict every time, which is strictly worse than a loud failure with a
one-line documented opt-out.

A repo carrying legacy multi-fence comments it cannot immediately clean up
sets `merge: enforce_single_verdict_fence: false` in its own
`.clagentic/loadout/config.yaml` to opt OUT and restore the unconditional
last-fence-wins parse — see
`merge.post_merge_config.resolve_enforce_single_verdict_fence`. This key is
an **escape hatch for legacy comments**, not a safety toggle a caller must
remember to switch on: omitting it entirely gets the safe (enforced)
behavior, exactly like every repo that has never heard of this key.

`merge.verdict.assert_single_own_verdict_block` (the pre-existing
foreign-block backstop `review.verb`'s `--verdict-findings` /
`--verdict-review-status` emit-and-verify routes already call on their OWN
freshly-posted comment — see "Foreign-block backstop" above) now delegates
its count check to the same `assert_verdict_block_count_at_most_one`
primitive — one count implementation, two call sites (the emit-and-verify
backstop, and the enforced-by-default merge-gate consumer check above).

**Second-order: no self-correction path for an already-malformed
comment.** An agent cannot delete a verdict-bearing PR comment
(`--delete-own-comment` refuses unconditionally whenever the target body
carries a fenced block, by design — see "Self-delete-own-comment" below);
a comment that already landed with two fences before this fix shipped stays
on the PR permanently, superseded by a later, well-formed re-post but not
removable. This task's scope is the producer refusal and the enforced-by-
default consumer refusal above — a recovery mechanism for an ALREADY-malformed
comment (e.g. a same-author/same-SHA replacement exception, or preferring
the latest well-formed fence from a given reviewer over the first) is
explicitly OUT OF SCOPE here: it is a distinct, security-sensitive design
fork in its own right (any relaxation of the delete-refusal or the
comment-selection rule touches the exact anti-merge-gate-gaming property
`--delete-own-comment` and `read_reviewer_verdict`'s created_at-ordering
both exist to protect) and deserves its own dedicated review rather than
being folded in as a second concern alongside the fence-count fix. With the
producer refusal now shipped, the malformed shape is unreachable from either
tool-owned posting path going forward, which narrows this gap to
already-landed comments and any non-loadout-owned posting path — not
eliminated, but significantly smaller than before this task.

**Findings state in the verdict fence.** A fence may carry optional,
tool-rendered state (`fence_schema_version` 2): `findings_open` (id, rule_id,
head), `supersedes` (comment id), `cleared_claims` (id, head, evidence) and
`scanners_run` (scanner, status of `ran`, `not_applicable`, `not_invoked` or
`failed`, plus a reason). `review-post` accepts them as JSON fields next to
`review_status` on `--verdict-findings` and `--verdict-review-status`, and
`loadout-review post` takes them from `--state-file`; they are validated and
rendered inside the fence, never as body text, and a fence that lands without
them fails the readback. A hand-authored fence is refused as it always was.
At the gate, the reviewer's earlier fences are walked in order: a finding an
earlier fence held open that the current verdict neither clears at its own
head (with evidence) nor re-raises does not refuse the merge: the role's fences at
this head decide, and the merge prints a NOTICE naming each such finding id.
A finding the role's own fence, at or after the one that held it open (the
current fence included), lists under `resolved` is not named; the match is on
the finding's file, line and rule. A later CLEAN fence that lists nothing does
not clear it. The notice is output only: the gate's decision never reads it.
A required role's verdict at the PR head is the union of every fence the role
posted at that head: each runs the full chain and each must pass, whatever
order they were posted in, so a CLEAN fence never overrides a BLOCKED one at
the same head and a later BLOCKED one is never ignored. Another fence dropping
a finding never covers one a fence kept; only a disposition on the base branch
does, or the same reviewer's clearance under the base branch's policy
([Reviewer clearance](merge-authority.md#reviewer-clearance)). A required
scanner that failed or was not recorded in one fence may be supplied by another
fence of the role that is complete by itself, ran that scanner and states the
same full range, when nothing else stands against the first
([Supplied scanner results](merge-authority.md#supplied-scanner-results)). The
range is the one of the review, stated in the findings file and not measured;
what a scan itself left out stays unproven, as with a single complete verdict.
A fence for
another head is skipped and does not end the evaluation; a role whose newest
fence is for another head is still refused as stale. With one
fence at the head the result and output are the single-fence ones; with
several, the merge prints a NOTICE naming the comments and each fence's
notices carry its comment id. A clean verdict that itself lists `findings_open` still refuses. A
clean verdict reporting a required scanner as `failed` (or with any status
that is not a usable result) refuses, as does one that records no scanner
outcomes for a role that has required scanners; a scanner name listed twice in
a fence is malformed. The required set is the role's `merge.required_scanners`
entry plus the user-level `review.evaluator.required_scanners`, the same set
the evaluator uses. A required scanner reported `not_invoked` does not refuse:
the merge prints a warning naming it. Each
earlier comment with a fence is classified once, and that one classification
feeds both the carry-forward and the `supersedes` check. An earlier fence that
cannot be read (JSON that does not parse into an object, a schema error, a
repeated scanner, more than one fence in the comment, or a malformed
`head_sha` or finding/claim head) refuses the merge, naming the comment, when
it carries findings state: any state key present (an explicit `null` counts),
`fence_schema_version` 2, or, for text that does not parse, a state key name
anywhere in it. The same defect in a fence with no findings state asserts
nothing and clears nothing, so it is ignored with a warning naming the
comment, as is a fence naming another reviewer or another PR. The newest
fence stays strict. An explicit `null` for a state
field is malformed input, never "not supplied"; so is any non-object state value. Only an absent state, or an empty
object, means "no state". A version 1 fence, with no state, asserts nothing and is never an
error. Free text in the tool-built body and fence (a finding's message,
notes, failure sequence, the string values in facts, a dropped candidate's
message and reason) is escaped, never refused: the body's prose carries a
backslash before each character of a run of three or more backticks or tildes
anywhere in the text (a container prefix such as `- `, `> ` or `1. ` moves a
tilde fence off the first column, so there is no line-start condition), and the
fence payload writes every backtick
and tilde as a JSON unicode escape, so the text parses back exactly and cannot
open or close a block. Structural and hand-typed fields (file, rule id,
reviewer, evidence, scanner fields, resolution and rejection-reason text) are
refused when they are fence syntax: a run of three or more backticks or three
or more tildes anywhere. One or two of either are ordinary. The plain word `review-result` is ordinary text, so a path such as
`schemas/review-result.schema.json` posts normally. A verdict at a stale head never authorizes a merge; when the same
reviewer commented afterwards without posting a verdict, the refusal says so.

**Computed verdict in the fence (`fence_schema_version` 3).** A fence posted by
`loadout-review post` also records the verdict the evaluator computed:
`verdict_outcome` (`CLEAN`, `BLOCKED`, `DEGRADED` or `STALE`), `verdict_reasons`
(one line per reason the outcome is not CLEAN), `evaluator_version` and, when it
was known, `policy_base_sha`. They are present together (the base revision
aside), validated, never typed by the reviewer, and a `--state-file` may not
carry them. They raise the version to 3 and nothing else about findings state:
a version 3 fence is stateful only if it carries a state key. A fence below
version 3, or one without these fields, reads as **not evaluated**
(`FindingsState.evaluated` is false), never as clean; its `review_status` was
asserted by whoever posted it. The merge gate does not act on `verdict_outcome`
in this version.

**Repo-config homes for the gate DECLARATION (see
[docs/provisioning.md](provisioning.md)'s "Merge-gate config homes"
section):** `required_reviewer_roles` is enforced as a floor beneath
`--required-reviewer` (with `--ignore-repo-gate` as the logged escape hatch;
see [docs/merge-authority.md](merge-authority.md)), read from the tracked
`.clagentic/loadout/gate.yaml` at the PR's base commit, never the working
tree. `--authorized-role` and
`--max-changed-files` above are still CLI flags with no repo-config
default — a caller (a dispatch/lead layer) re-supplies them on every
invocation. `merge.pre_checks_config` and `merge.gate_config` now give a
repo a `.clagentic/loadout/config.yaml` `merge:` section home for that
same declaration (`required_reviewer_roles`,
`authorized_roles`) plus the pre-merge-check gate link (`pre_checks` —
see "Pre-merge checks" below for the ACTUAL gate-chain wiring).
`push.identity_config` and `review.login_config` add matching
deployment-tier homes for the identity half (`builder_identity`,
`review.reviewer_logins`). Wiring `merge.verb`'s own flag DEFAULTS to
read `authorized_roles` remains a named follow-up —
that key is schema + `loadout-doctor` validation only.

**Pre-merge checks (`merge.pre_checks_config` / `merge.post_merge`):**
an OPTIONAL, repo-declared `merge: pre_checks:` list (SAME
step shape as `post_merge_steps` below — `{cmd, description, on_failure,
detaches}`, declared in the TRACKED `.clagentic/loadout/gate.yaml` as it
exists at the PR's base commit, reusing `merge.post_merge.run_post_merge_steps`
verbatim), run BEFORE step 9's merge call in a private, throwaway git clone of
the merge result (the PR head merged onto its base commit) created under
`TMPDIR` and always removed; the shared `--repo-path` checkout is never read for
execution or modified, and a head that conflicts with base refuses before
`merge_pr`. In the clone `HEAD` is the merge result (the merge is committed with
a synthetic identity when the head is not a fast-forward), the tree is clean,
and `refs/remotes/origin/*` are the shared repository's with
`origin/<base branch>` pinned to the PR's base commit. The clone holds tracked content only: none of the shared
checkout's untracked or ignored state (an in-repo virtualenv, build artifacts,
`node_modules`) and no initialised submodules, so a check must not depend on
them. The checks' configuration comes from base, so the PR under review cannot
drop or weaken its own checks. Because a check runs PR-head code before the PR
is merged, its environment is the merger's environment minus a denylist: every
attestation/identity variable loadout reads (including each configured sidecar
`session_id_env`), the `CLAGENTIC_LOADOUT_*` namespace, and credential-shaped
names (case-insensitive: any name containing `TOKEN`, `SECRET`, `PASSWORD`,
`PASSWD`, `CREDENTIAL`, `API_KEY`, `ACCESS_KEY` or `PRIVATE_KEY`; any name ending
`_KEY`, `_PAT`, `_PASS` or `_DSN`; `SSH_AUTH_SOCK`, `DATABASE_URL`,
`GOOGLE_APPLICATION_CREDENTIALS`; and the `AWS_*`, `AZURE_*`, `GH_*`,
`FORGEJO_*`, `BAO_*`, `VAULT_*` families). `PATH`, `HOME`, `LANG`, `LC_*`,
`VIRTUAL_ENV`, `PYTHONPATH` and `TMPDIR` pass through. The git
repository/location selectors (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`,
`GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`,
`GIT_NAMESPACE`, `GIT_CEILING_DIRECTORIES`, `GIT_DISCOVERY_ACROSS_FILESYSTEM`,
`GIT_PREFIX`) are always removed and cannot be passed through. A deployment keeps a
named variable deliberately with
the optional, deployment-tier `merge.pre_checks_env_passthrough` list in the
working-tree config file (never the tracked gate file; a malformed value, a
trailing newline in a name, or a git selector refuses). The list is honoured
only from an untracked file, since it widens what unmerged PR code can read: a
config file tracked by git in `--repo-path` has its key ignored and the merge
log names the file and the reason; `loadout-doctor` warns when the config file
holding the key is tracked by git. The environment scrub and the private clone
narrow what a check can reach but are not isolation: the check still runs as the
merger's user, so it can read that user's files (including credential files under
`HOME`) and the merger's own `/proc/<pid>/environ`, write outside the clone by
absolute path, and leave daemons running. A deployment that needs those closed
configures the optional, user-level `merge.pre_checks_sandbox` argv prefix
(see [docs/provisioning.md](provisioning.md), "Pre-check sandbox", including
how its `{clone}` and `{tmpdir}` placeholders are fixed by loadout, never by a
step, and how a step's inline `VAR=VALUE` assignments reach only the sandboxed
command through `/usr/bin/env`, never the launcher); without it the checks run exactly as described here. The check gates the merge itself:
an `on_failure: fail` pre_check that exits non-zero (or times out, or a
`detaches: true` step's `liveness_probe` never confirms) refuses the merge
(`EXIT_PRE_CHECKS_FAILED`) BEFORE `merge_pr` is ever called. `pre_checks_config`
existed as a fully-implemented, fully-tested module for a full release cycle
before this wiring landed — a repo could declare `on_failure: fail`
pre_checks (particularly a repo with no CI runner wired up, using
`pre_checks` AS its merge gate) and get **zero signal** that the check
never actually ran; the merge proceeded silently, config accepted and
inert. `--skip-pre-checks` is the explicit, logged bypass (mirrors
`--skip-post-merge` exactly); the gate is **enforced by default**. Every
step, success or failure, emits an explicit `PASS`/`FAIL` line to stderr
carrying the raw exit code and the RESOLVED cwd it executed in (see
"Post-merge steps" below, same executor) — silent-on-success was the
specific defect that let a red `pre_checks` gate go undetected across 100+
merges in one deployment: a gate that says nothing when it passes is
indistinguishable from a gate that says nothing because it never ran.
`--repo-path` omitted (`--no-post-merge-tree`/`--skip-post-merge`)
resolves `pre_checks` to `[]` — there is no local tree to read the gate from,
the same pre-existing boundary every other repo-tier `merge:` key in this
chain already has. A `pre_checks` declaration at base that is malformed or
unreadable (including a gate file that is not valid UTF-8, or a PR payload
carrying no base SHA) refuses the merge
(`EXIT_PRE_CHECKS_FAILED`); only `required_reviewer_roles` and
`required_scanners` fall back to flags-only on a load failure, with a warning
(an unresolvable declared role instead drops out alone, with its own scanners),
and `--ignore-repo-gate` does not lift `pre_checks` (see
[docs/merge-authority.md](merge-authority.md#where-the-gate-is-read-from)).

**Recorded pre_checks (`detached_recorded: true`):** a `pre_checks` step that can
outlast one caller call (a full test run) is declared with `detached_recorded: true`
next to `cmd` and `on_failure`. The key is accepted in `merge: pre_checks:` only (in
`post_merge_steps` it is an unknown key and is left alone), is a bool, and is not
combined with `detaches: true`; unlike `detaches`, its exit is observed, so it
combines with `on_failure: fail`. Steps without the key run in the call exactly as
above. For the steps with it, `loadout-merge` builds the same merge-result clone and
runs the same `cmd`, scrubbed environment, sandbox and `timeout_seconds`, but as one
run owned by a supervisor process that outlives the call and owns the clone until it
ends. The record lives under `CLAGENTIC_LOADOUT_DETACHED_PRE_CHECKS_DIR` (else the
user-level `merge.detached_pre_checks_dir`, else `<config root>/state/detached-pre-checks`),
never in the repository checkout.

A record counts only at its key: the PR's base commit, its head commit, the blob of
the gate file the declaration was read from at that base commit, and the tree of the
merge result. Each `loadout-merge` for the PR reads it:

| Record | Result |
| --- | --- |
| none at the live key | starts one run, merges nothing, prints the run id and the four key values, exits `EXIT_PRE_CHECK_PENDING` (39) |
| at another key | printed as stale with the recorded and the live key, not counted; a new run starts and the call exits 39 |
| running | starts nothing, exits 39 naming the run id; `--wait-pre-check SECONDS` first waits up to that long for it to end, then proceeds as for the ended record |
| complete | the pre_check passes with no second run; the remaining gates run; the pre_check verdict record's `evidence_ref` and the merge attestation's `Detached pre_checks` row name the run id and key |
| failed, timed out, or interrupted (supervisor gone, no result) | refuses with `EXIT_PRE_CHECKS_FAILED` naming the record path and run id, and retires the record (moved to `retired-<run id>` beside it), so the next call at the same key starts a fresh run |

Exit 39 is an outcome, not a refusal: nothing is wrong and nothing was merged; run
`loadout-merge` again. Two calls racing for one key start exactly one run. Under
`--report-only` no run is started and no record is changed: no record, a stale one or
a running one reports pending (exit 39), a complete one reports passed, and a failed
one is reported with exit 37 and left for the next real call to retire.

**Order when a gate declares both kinds.** Every in-call `pre_check` (no
`detached_recorded`) runs first, in the call. A recorded `pre_check` is started or
read only after all of the in-call checks have passed, so an in-call failure refuses
without starting a run. Declared order is kept within each class; across the classes
the in-call ones come first whatever order they are declared in. A dependency of an
in-call check on a recorded one (for example reading its output) is not supported.

**Pre-merge canary (`merge.pre_merge_canary`):** an optional command the
operator names in the user-level config file (`<config root>/config.yaml`,
`merge:` section; never a repo file, so a pull request cannot add or edit it):

```yaml
merge:
  pre_merge_canary:
    cmd: ["/usr/local/bin/my-canary", "--strict"]   # argv list, never a shell string
    timeout_seconds: 60                              # optional, default 60
```

loadout ships no default command and no target list. It runs after the
`pre_checks` gate and before the merge call, with `shell=False`, stdin closed,
in the merge process's working directory, and with the same scrubbed
environment `pre_checks` get (identity, attestation and credential-shaped
variables withheld) plus `CLAGENTIC_LOADOUT_CANARY_REPO` (`owner/repo`),
`CLAGENTIC_LOADOUT_CANARY_PR`, `CLAGENTIC_LOADOUT_CANARY_HEAD_SHA` and
`CLAGENTIC_LOADOUT_CANARY_PLATFORM` (`forgejo` or `github`). Exit 0 proceeds.
A non-zero exit, a timeout, a command that is not found or not executable, or a
declaration that cannot be read refuses the merge with
`EXIT_PRE_MERGE_CANARY_FAILED` (38), naming the configured command and carrying
the last 400 characters of its stdout and stderr (only the last 64 KiB of each
stream is read back; a refusal says when a stream exceeded that). Any failure
to start or wait on the command refuses the same way, and an argv element
containing a NUL is an unreadable declaration. `--skip-pre-checks` and
`--ignore-repo-gate` do not lift it. It runs under `--report-only`, as the other
gates do, and never from `loadout-post-merge`. With the key absent, nothing runs
and nothing extra is printed; a config file that does not mention the key is not
parsed for it.

**Merge-completion attestation (`merge.attestation`):**
immediately after step 9 actually merges the PR — before any post-merge
step below — `loadout-merge` posts exactly one git-host-visible comment (PR
comment on Forgejo, PR review on GitHub) attesting that IT executed the
merge, via the SAME POST-and-verify comment transport `loadout-review-post`
already carries for each platform (`review.forgejo_backend.
post_and_verify_comment` / `review.github_backend.post_and_verify_review` —
reused, not a third implementation). The body is PURE git-host/product data,
lore-free (CLAUDE.md rule 6a): tool identity + version (`Merged via
clagentic-loadout vX.Y.Z`), the gated HEAD SHA and the SHA that landed, the
required-reviewer logins whose clean verdicts gated the merge (or `(none
required)`), and the CI-status gate's own already-computed disposition. No
lore references, no `LORE_*` env, no deployment vocabulary — roles (reviewer
logins), never agent names. **Fail-open by design:** the merge above has
already succeeded by this point, so a failed attestation POST (network
error, non-2xx) is logged to stderr and swallowed — it never changes
`loadout-merge`'s exit code or blocks the post-merge steps below. See
[docs/merge-authority.md](merge-authority.md)'s "The git-host attestation
mark" section for the full field-by-field content and the rationale for
this being the one intentionally fail-open step in the gate chain.

**Removed behaviour (`merge.removed_notice`):** the merge computes the test cases, public symbols
and command-line verbs the pull request removes between its recorded base and head (see
[The removal ledger](#the-removal-ledger)), through the local repository when `--repo-path` is
given (a repository that lacks either revision gives a not-computed note, and the host is not asked)
and else the host API, and matches them against the removal ledger of the spec the
reviewer fences name (found in the local spec store exactly as the interface notice finds its spec).
Each item with no ledger line prints `merge: NOTICE -- removed without a ledger line: <item> (<kind>)`
on standard error, the attestation gains a `Removed behaviour` row listing each item with its ledger
line or `undisposed` (`none` when nothing is removed), and the final JSON gains `removed_undisposed`,
the keys of the undisposed items, only when there are some. Anything that stops the computation (a
revision that cannot be read, no spec hash in the fences, a spec not in the store, a file that
cannot be parsed) is a `merge: NOTE -- ...` line and, when the report itself could not be computed,
a row saying `not computed: <reason>`. It never changes the outcome or the exit code. A caller of
`build_attestation_body` that does not pass `removed_behaviour` gets no row.

**Criterion evidence (`merge.criterion_evidence`):** each acceptance criterion of the spec the
reviewer fences name may carry an `evidence` line (see the spec's `acceptance_criteria`). The merge
reads the newest complete, clean-tree run in the test-report store whose recorded commit equals the
pull request's head exactly and whose repository is the one being merged (a run at an older head or
on a dirty tree is never used), reads each named test id's outcome from that run's JUnit report, and
prints one `merge: CRITERION EVIDENCE -- <id>: <state>` line per criterion on standard error. The
states are `shown` (every named test passed, or the named run is complete, clean, at the head and
recorded zero failures), `not shown` (each named id that is `absent` from the run, `failed` or
`skipped`, or the reason no run could be read, such as that no run at the head was found), and
`no evidence named`. A spec none of whose criteria carry an evidence line gives the one line `the
spec carries no evidence lines`. The attestation gains a `Criterion evidence` row holding the same
lines. Anything that stops the computation (no spec hash in the fences, a spec not in the store, a
missing reports root or JUnit report) is a `merge: NOTE -- ...` line and a `not computed` or `not
shown` line. The merge reads an existing run and starts none, and it never changes the outcome or
the exit code. A caller of `build_attestation_body` that does not pass `criterion_evidence` gets no
row.

**Post-merge steps (`merge.post_merge` / `merge.post_merge_config`):**
after step 9 above actually merges the PR — never on any refusal path —
`--repo-path DIR` opts into running an ordered list of steps in that local
working tree. Steps are read from `<repo-path>/.loadout/config.yaml`'s
`merge:` section, `post_merge_steps:` key (a list of `{cmd, description,
on_failure, detaches}` mappings). `--skip-post-merge` is an explicit, logged
opt-out even when `--repo-path` and a configured step list are both
present. Every ordinary (non-detached) step, success or failure, emits an
explicit `PASS`/`FAIL` line to stderr carrying the raw exit code and the
RESOLVED cwd it executed in — the SAME executor `pre_checks` above reuses,
so both surfaces share one observability contract.

**`--repo-path` is an OPTIONAL override, never a silent skip:**
`--repo-path` is a caller-supplied working-tree root — a dispatcher with its
own project/task registry is expected to derive and pass it whenever a local
tree exists for the repo being merged; `loadout-merge` itself has no project
registry to derive one from (this package is orchestration-agnostic, CLAUDE.md
rule 2/6a). Before this fix, simply omitting `--repo-path` silently
downgraded to "no post-merge run attempted", exit `0`, with **no warning at
all** — even for a repo whose own committed config declares
`post_merge_steps`. That exact shape recurred multiple times across
deployments: a caller who forgot to type the
flag got a clean exit with zero steps run, indistinguishable from a
deliberate no-tree invocation. Omitting `--repo-path` now REQUIRES one of two
explicit acknowledgments, checked before any credential mint or network call:
`--no-post-merge-tree` (this invocation genuinely has no local tree — a bare
API-only merge) or `--skip-post-merge` (skip regardless of tree). Omitting
`--repo-path` with **neither** flag is `MergeUsageError` → `EXIT_USAGE` — a
caller must now say what it means, never rely on what a missing flag happens
to default to.

**Dead foreign-config `post_merge_steps` cross-check, WARN not refuse:**
another tool's per-repo config file (a DIFFERENT surface than this repo's own
`.clagentic/loadout/config.yaml`) can declare a `post_merge_steps` key that
`load_post_merge_steps` has never read — `loadout-doctor`'s
`check_dead_foreign_post_merge_config` (see that section below) flags this,
but only when someone explicitly runs doctor. Which files count as foreign
config is deployment configuration: the user-level config file's
`merge.foreign_config_globs` list (globs relative to the repo root, e.g.
`[".agent/*.yaml"]`). It is empty by default, which turns the cross-check
off. Step 10 also surfaces the SAME cross-check directly here, on the path
that actually runs unattended: when no steps will run this invocation AND the
repo's own live config never EXPLICITLY declares the `post_merge_steps` key (a
repo that wrote `post_merge_steps: []` deliberately is never warned — only a
repo where the key is absent everywhere) AND at least one file matching a
configured glob mentions the key, a `merge: WARNING --` line on stderr names
every offending file and the configured globs and proceeds with the merge
exactly as before — never a refusal, never a changed exit code. A repo with a
stale comment in such a file must never become unmergeable over it; this is a
diagnostic surfaced louder, not a new gate. Read-only: only the key's presence
and the declaring filename are ever inspected or printed — a foreign config
file is not, and does not become, an executable step-loading path.

**Working-tree sync after merge, and landing on the base branch
(`sync_tree_after_merge`):** whenever `--repo-path` is given,
`merge.tree_sync.advance_repo_to_merged_sha` now runs **unconditionally** —
no longer gated on whether `post_merge_steps` are configured at all.
Immediately after this sync, the requested-vs-actual
merge-shape check described above runs against the now-verified landed SHA,
BEFORE any configured `post_merge_steps` entry — see "`--merge-method`
actually controls the merge" above for the full contract. Before
this, a repo with no `post_merge_steps` got no local sync whatsoever after a
merge: the tree stayed wherever the caller last left it (typically the
feature-branch HEAD that opened the PR), which repeatedly caused the NEXT
dispatch into that repo to branch from a stale base. `--skip-post-merge`
now **only** skips the configured steps — it no longer skips the sync too
(that conflation of one flag meaning two independent things was itself part
of the gap). After any configured steps run (or are skipped) against the
detached, verified tree, `merge.tree_sync.land_on_base_branch` moves the
tree **off** the detached HEAD onto the PR's base branch via
`git checkout -B <base_branch> <landed_sha>` — a ref repoint, never a
merge/rebase, pointed at the exact SHA `advance_repo_to_merged_sha` already
verified, so it can never diverge from the server-side merge result. The end
state is a local base branch updated to the merged tip, not a detached HEAD
and not a stale feature branch — exactly where the next dispatch into this
repo needs it.

**A checkout that is not clean on the base branch is never moved.** The sync above
(`git checkout --detach`, then `git checkout -B <base>`) applies only when
`--repo-path` is on the PR's base branch with no changes to tracked files
(`git status --porcelain --untracked-files=no --ignore-submodules=none` empty, so a changed
submodule counts whatever the repository's own submodule ignore settings say); a clean
checkout keeps today's behavior, including ending on the base branch at the merged commit.
When it is on any other branch, is detached, or has tracked changes, `loadout-merge` and
`loadout-post-merge` only fetch the merged commit and run the steps in a tool-owned
detached `git worktree` of the same repository at the merged commit, under the merge
trees directory (`CLAGENTIC_LOADOUT_MERGE_TREES_DIR`, then user config
`merge.trees_dir`, then `<user config root>/state/merge-trees`), keyed by repository and
merged commit. The worktree is removed when the steps finish, pass or fail. The
steps' working directory is the same path relative to the repository top-level, so
relative paths in a step resolve to the merged content; the tree used is named on
stderr by both verbs and as `post_merge_tree` in `loadout-post-merge`'s JSON result,
with `post_merge_tree_removed: true` because the tree no longer exists by the time the
result is printed.
`--repo-path`'s branch, HEAD, index and files are not touched. If the worktree cannot
be made (git error, unwritable directory, a leftover at the same path, or the merged
commit lacking the step directory) the verb exits with the post-merge-failed code and a
`merge-tree-unavailable` message before any step runs; it never falls back to moving
`--repo-path`. `sync_tree_after_merge: false` still applies to `loadout-merge` only.

**Steps run at the base branch tip, never at an older merge SHA.** Before the steps
run, `loadout-merge` (its post-merge tail) and `loadout-post-merge` read the base
branch tip with a fresh fetch and run the steps at it. When the PR's merge SHA is the
tip, nothing changes. When the base branch has moved on and the merge SHA is contained
in the newer tip, the steps run at the tip, so a re-run for a superseded PR never
installs an older build over a newer one, and the PR's change is still in what is
installed. When the merge SHA is not contained in the tip, the steps still run at the
tip and the output says plainly that the PR's change is not in what ran. When the tip
cannot be read, the steps run at the merge SHA as before and the output says why. None
of these adds a refusal or an exit code. Whenever the steps run at a SHA other than the
merge SHA, or the tip could not be read, stderr carries one line naming the merge SHA,
the SHA the steps ran at and the reason. `loadout-post-merge`'s JSON result also carries
`merged_sha` and `steps_sha` (equal when nothing was redirected) and, only when they
differ or the tip was unreadable, `steps_sha_reason` with that same sentence.
`loadout-merge`'s attestation and merge-shape readback stay on the merged SHA, and its
JSON result (printed before the tail runs) is unchanged. A clean `--repo-path` is
landed on the base branch at the SHA the steps ran at.

What a step can rely on in the tool tree:

- **The tree is ephemeral.** It is removed after the steps, pass or fail. A step must
  install or copy what it produces to a location outside the tree and must never leave
  a process running from it. A `detaches: true` step is therefore refused in the tool
  tree, before any step runs, with `merge-tree-detached-step` naming the step: a detached
  step must run from a clean base checkout, or install outside the tree and detach from
  there. A clean base checkout runs `detaches: true` steps as before.
- **Tracked content only.** The tree is a fresh checkout of the merged commit. When
  the commit has a `.gitmodules`, `git submodule update --init --recursive` runs in
  the tree first, and if it fails the verb refuses with `merge-tree-unavailable`
  before any step runs. Untracked files in `--repo-path` (`.env`, `node_modules`, a
  virtualenv) are the builder's state, not merged content, and are not copied in. When
  a step fails in the tool tree its failure message says so, so a step that needed an
  untracked file reads as that and not as a mystery.
- **`CLAGENTIC_LOADOUT_MERGE_TREE`.** Every step (and its `verify` command and
  liveness probe) gets this variable set to the absolute path of the tree the steps
  run in: the tool tree in the case above, the repository top-level when `--repo-path`
  is a clean base-branch checkout. A step that needs the tree's root reads it instead
  of hardcoding a path. It overrides a deployment override of the same name.
- **`CLAGENTIC_LOADOUT_MERGED_SHA`, `{merged_sha}` and `{merge_tree}`.** Every step
  also gets `CLAGENTIC_LOADOUT_MERGED_SHA`, the commit that landed (the SHA the verb
  verified and checked out). In a step's `cmd` and `verify` argv, in string or list
  form, the text `{merged_sha}` is replaced by that commit and `{merge_tree}` by the
  same absolute path as `CLAGENTIC_LOADOUT_MERGE_TREE`, for example
  `make install PREFIX=/usr/local COMMIT={merged_sha}`. Both verbs do this, in the
  tool tree and in place. Only these names and `{install_channel}` (below) are substituted; all other text,
  including awk-style braces such as `'{print $1}'`, reaches the step byte-for-byte,
  and a substituted value is never expanded again. A `{name}` token that is not one
  of the documented names is reported on stderr
  (`post_merge_steps[N]: unknown placeholder '{name}' in argv token '...'; left unchanged`)
  and the step runs with the text as written; nothing is refused. Liveness probes and
  `pre_checks` get no substitution (no merged commit exists when `pre_checks` run).
  Steps stay argv with no shell, so environment variables are not expanded in argv.
- **`CLAGENTIC_LOADOUT_INSTALL_CHANNEL` and `{install_channel}`.** Every step also
  gets the install channel (see `clagentic-loadout update`) as that environment
  variable, and `{install_channel}` in its `cmd` and `verify` argv is replaced by
  it. The channel is `--install-channel` on `loadout-merge` or `loadout-post-merge`,
  else the `update.channel` key of the user config file, else `live`. A step that
  never references it runs exactly as before; a step that runs
  `clagentic-loadout update` inherits it from the environment. `--install-channel
  live` is the force option: the steps install straight to live even when a channel
  is configured. The channel used is printed on stderr and recorded in the JSON
  result as `install_channel` and `install_channel_source` (`flag`, `config` or
  `default`), with `install_channel_forced: true` when `live` was given by flag.
  Loadout runs and checks no build on a channel: moving a channel's release to live
  is the separate `clagentic-loadout update --promote`.
- **A step may not name `--repo-path` as an absolute path.** In the tool-tree case,
  before any step runs, the verb refuses with `merge-tree-step-names-repo-path` when a
  step's `cmd` (string or list form, including text inside `bash -c '...'`), `verify`
  or `liveness_probe` command names the repository top-level as an absolute path, as
  given or by realpath, on a path boundary: `/x/repo` and `/x/repo/sub` match,
  `/x/repo-other` does not. Such a step would install the builder's stale checkout and
  report success. The message names the step and the path; fix it by making the step
  relative to the repository top-level, using `CLAGENTIC_LOADOUT_MERGE_TREE`, or
  merging from a clean base checkout. A clean base-branch checkout is unaffected.
- **Steps come from `--repo-path`'s config**, as before: untracked config, or config
  at the wrapper level, is read from `--repo-path`, never from the tool tree. The drift
  check against git-tracked steps at the merged commit is unchanged.

A per-repo `merge:` section key, `sync_tree_after_merge` (boolean, default
`true`), is the only way to turn this phase off entirely — set it to `false`
to leave `--repo-path` exactly where the caller left it, restoring the
prior no-sync behavior. Read via
`merge.post_merge_config.resolve_sync_tree_after_merge`, the same `merge:`
section `git_working_tree` and `post_merge_steps` already read (no new
YAML-reading path) — absence at any level (no repo root, no config file, no
`merge:` section, or the key simply omitted) resolves to the default `true`;
a non-bool value or a malformed `merge:` section raises
`PostMergeConfigError` at load time.

Each step's `cmd` is either a shell-quoted **string** (`shlex.split`, always
executed `shell=False`) or an explicit **list of argv strings** — never a
shell. A plain cmd string containing a shell-operator token (`&&`, `||`,
`|`, `;`, `>`, `>>`, `<`) is **rejected at config-validation time** with a
clear error, rather than silently misparsed into a bogus literal argv token
(the defect the reference implementation's `shlex.split` + `shell=False`
handling had — fixed at port time, not carried across). A caller needing a
genuine multi-command sequence expresses it as **separate ordered
`post_merge_steps` entries**, or as a list-form `cmd`. A leading `VAR=VALUE`
token (or several) in either form is stripped as an env-assignment prefix
and applied via `env={**os.environ, **assignments}` — the same behavior the
reference implementation had, kept unchanged at port time.

`on_failure: warn` (default) logs a non-zero step and continues; `on_failure:
fail` raises immediately, and `loadout-merge` exits `EXIT_POST_MERGE_FAILED`
(28) — the merge itself already succeeded by this point, but a step-failure
this loud is deliberate: a broken post-merge install must surface, not fail
silently while an old binary stays on PATH.

**`detaches: true` — fire-and-forget steps (defense-in-depth):**
every step above normally runs via `subprocess.run(..., capture_output=True)`,
which waits for the child's stdout/stderr pipe to reach EOF. A step whose
command spawns a long-lived daemon that inherits fds 1/2 and holds them open
(a double-forked daemon that never closes/redirects its own inherited stdio)
never delivers that EOF — the wait blocks forever, AFTER the merge itself
already succeeded (observed: `loadout-merge` stuck 20+ minutes post-merge on a
daemon-spawning step). `detaches: true` (default `false`) opts a step out of
that capture-and-wait path entirely: it is launched via `subprocess.Popen`
with `stdin`/`stdout`/`stderr` redirected to `DEVNULL` and
`start_new_session=True`, and its exit is never awaited. Because a detached
step's exit code is never observed, `on_failure: fail` combined with
`detaches: true` is rejected at config-validation time
(`PostMergeConfigError`) rather than silently ignored — the two are a direct
contradiction ("fail the merge on this step's exit code" vs. "never wait for
this step's exit code"). Use `on_failure: warn` (the default) on a detached
step.

**`timeout_seconds` — bounded per-step timeout:** `detaches:
true` closes the "block forever" hang only for a step that flags itself
correctly. A step that spawns a daemon WITHOUT setting `detaches: true` (a
config-authoring mistake, or a step whose author did not anticipate its own
command forking) still hits the exact `communicate()`-blocks-forever failure
mode `detaches` exists to fix, and `loadout-merge` (and a standalone
`loadout-post-merge` re-run) would hang indefinitely with no way out. An
ORDINARY (non-`detaches`) step may set `timeout_seconds` (an int/float count
of seconds) to bound its own `subprocess.run` wait; on expiry,
`PostMergeStepTimeoutError` is raised — **always terminal**, regardless of
the step's own `on_failure` (an unbounded hang is not the kind of ordinary,
plannable non-zero exit `on_failure: warn` exists to tolerate) — and
`loadout-merge` exits `EXIT_POST_MERGE_FAILED` (28), the same code a
`on_failure: fail` step failure uses. A per-repo `merge:` section key,
`post_merge_step_timeout_seconds`, sets a **repo-wide fallback** applied to
any step that does not set its own `timeout_seconds`; a step's own value
always wins when both are set. **Both are OPTIONAL and default to no bound
at all** (`subprocess.run`'s own unbounded wait, byte-identical to before
this feature) — a shipped tool with external users whose steps legitimately
run long must not have an already-passing, merely slow step start failing
the moment this ships for a default it never chose; see
`merge.post_merge_config`'s own module docstring
("POST_MERGE_STEP_TIMEOUT_SECONDS") for the full trade-off. `timeout_seconds`
is rejected at config-validation time when combined with `detaches: true` —
a detached step is never awaited, so there is nothing for a timeout to
bound; use `liveness_probe` (below) instead.

**A step that runs `clagentic-loadout test run`:** a test run does not count
its time queued on the host lock against its own `--timeout`; that wait has its
own budget (`CLAGENTIC_LOADOUT_TEST_LOCK_WAIT_SECONDS` or the `test` user config
key `lock_wait_seconds`). The step's wall clock does include the wait, so for a
step whose command is `clagentic-loadout test run ...` the step is bounded by
`timeout_seconds` plus the resolved lock wait budget. With an unbounded budget
(the default) no outer bound is applied and the run's own `--timeout` and lock
wait handling govern. Every other step keeps `timeout_seconds` alone. The
timeout message names the bound that fired: `timeout_seconds`, the budget and
where the budget came from.

**`liveness_probe` — verified liveness for `detaches: true` steps:**
`detaches: true` alone proves only that this executor's own
`Popen` call returned — never that the daemon the step intended to
(re)start is actually up. A `detaches: true` step may declare an OPTIONAL
`liveness_probe` mapping:

```yaml
liveness_probe:
  cmd: ["cat", "/var/run/myservice/heartbeat"]   # generic argv, same
                                                   # shell-operator-free
                                                   # resolution as a step's
                                                   # own cmd
  poll_interval_seconds: 5   # default 5
  max_polls: 6               # default 6; must be >= 2
```

After the detached `Popen` call returns, `probe.cmd` is polled every
`poll_interval_seconds`, and liveness is confirmed the moment two
CONSECUTIVE samples are both non-empty and DIFFER — i.e. the probe's own
reported value **advanced across one poll interval**, not merely that time
passed. This is the task's own endorsed formulation over a fixed wall-clock
wait: a fixed wait either flakes on a slow restart or wastes time waiting
past an already-live daemon, while an observed advance is genuine evidence
the daemon did something between the two samples. If no advancing pair is
observed within `max_polls` samples, `PostMergeLivenessError` is raised —
**always terminal** (same reasoning as `PostMergeStepTimeoutError`) — and
`loadout-merge` exits `EXIT_POST_MERGE_FAILED` (28).

`merge.post_merge` has **no built-in notion** of what a "heartbeat" is, what
a "sentinel" is, or where either lives — `liveness_probe.cmd` is an
arbitrary, consumer-supplied argv: reading a heartbeat file's contents,
checking a `systemctl show` timestamp field, or curling a health endpoint
are all expressible as an ordinary argv command a caller already knows how
to write for its own daemon; loadout only supplies the generic
poll-and-compare mechanism. `liveness_probe` is rejected at
config-validation time on a step that does not also set `detaches: true` —
an awaited step's own exit code already answers the success/failure
question a liveness probe exists to answer for a fire-and-forget step.
Absent `liveness_probe` on a `detaches: true` step (the default): no
verification at all, byte-identical to before this feature.

**`verify` — confirmed outcome for awaited steps:** every awaited step logs
`PASS (exit=0, cwd=..., host=..., outcome=...)` or `FAIL (exit=N, cwd=...,
host=...)`. `host` is the machine the verb ran on, as the platform reports it:
a step acts on whichever machine runs `loadout-merge`, and the log says which.
`outcome=unverified` means only that the process exited 0. An optional
`verify` key (an argv, same rules as `cmd`) runs after a step exits 0; its own
exit 0 logs `outcome=confirmed` with the command's first stdout line as
evidence. A failing `verify` is terminal whatever the step's `on_failure`
(`outcome=verification-failed`), because the step reported success and the
declared check says its effect is absent. `verify` is a state predicate, not
a `liveness_probe`: that one asserts a value advances between two samples,
which is the wrong question for an effect that settles once (an installed
file's hash never advances). It is rejected on a `detaches: true` step. Absent
`verify` (the default): no change beyond the added `host=`/`outcome=` fields.

**Environment inheritance:** a step with no leading `VAR=VALUE`
prefix runs with `env=None`, which means `subprocess.run` inherits the
CURRENT process's environment (`os.environ`) unchanged — including `HOME`.
`.clagentic/loadout/config.yaml` is REPO-LOCAL COMMITTED config (see
`merge.post_merge_config`'s module docstring); it can never carry a
machine-specific `HOME` value (CLAUDE.md rule 1), so a step like this repo's
own `scripts/install.sh` (which fails fast with exit 1 rather than silently
resolving a root-relative path when `HOME` is empty/unset — see that
script's own fail-fast guard) depends on either the INVOKING process
already having a real `HOME` set, or the deployment env-override seam
below.

**Deployment env-override seam:** the supported, released
mechanism for a deployment to inject an env var (e.g. `HOME` in an
isolated-HOME spawn harness) into every configured step WITHOUT
hand-editing that machine value into this repo's own committed
`.clagentic/loadout/config.yaml`. `merge.post_merge_config.resolve_env_overrides()`
(called automatically by `loadout-merge` before running any configured
steps) resolves a flat `{VAR: value}` mapping from two OPTIONAL,
deployment-owned sources — mirroring the EXACT precedent
`transport.provider_config`'s credentials tier and `transport.git_host_api`'s
git-host base-URL tier already established (same user-level file, same
loader, same env-wins-over-file precedence):

1. **`CLAGENTIC_LOADOUT_POST_MERGE_ENV_<NAME>`** env vars — e.g.
   `CLAGENTIC_LOADOUT_POST_MERGE_ENV_HOME=/root` injects `HOME=/root` into
   every step. Read directly from the invoking process's own environment —
   a spawn harness supplies this the same way it supplies any other env
   var, no file write required.
2. **The user-level config file's `post_merge_env:` section** —
   `~/.config/clagentic/loadout/config.yaml` (the SAME file the git-host
   base-URL and credentials tiers already use), a flat mapping:

   ```yaml
   post_merge_env:
     HOME: /root
   ```

   This file lives entirely OUTSIDE any repo checkout — it is never
   committed and therefore categorically excluded from both this repo's own
   tracked `.clagentic/loadout/config.yaml` (rule 1) and this repo's
   published tree (which only ever carries tracked repo content, CLAUDE.md
   rule 8).

Tier 1 wins over tier 2 per-variable. Resolved overrides are layered UNDER
each step's own inline `VAR=VALUE` prefix — a step's explicit, repo-local,
committed assignment always wins for the same name; the deployment seam
only fills gaps the invoking process's own environment does not already
cover. Both tiers are OPTIONAL and independent of `post_merge_steps` itself:
a deployment that configures neither sees `env=None` passthrough, exactly
as before this feature existed. See
[docs/integration.md](integration.md)'s spawn-env checklist for the
worked HOME example, and `merge.post_merge_config`'s module docstring for
the full design and the trade-offs considered (a per-step `env:` config
field, and a `.loadout-local` overlay file, were both weighed against this
and rejected — see that docstring).

This repo's own `.clagentic/loadout/config.yaml` (moved from
`.loadout/config.yaml` as part of the path-migration cutover) configures
exactly one step: `scripts/install.sh`, `on_failure: fail`, so a merge into this repo
self-installs the new build (`loadout-git-host-api` on PATH, `config.yaml`
`git_host.base_url` seeded) into whatever environment invokes
`loadout-merge --repo-path <this checkout>` next.

#### The issue link

With [`issue_lookup`](#issue-link-issue_lookup-optional-off-unless-set) set, the merge asks for
the issue once more after every gate has passed. When an issue is known and the pull request does
not name it, `Closes #n` is added, the body is read back, and the merge goes on only when the
link is there and the head is still the gated one (else exit **23**). The link is written before
the merge.

The merge stops with exit **41** (`issue_link_failed`), having merged nothing, when:

- the lookup still fails after three tries, one second apart, or the setting is unusable;
- no work item is named (`--issue-task`, `--task-id`, the body's `Task:` line) and no `--issue`
  is given: pass `--issue-task <id>`, or `--issue none` when there is no issue;
- the link cannot be written.

Where pull requests come from outside, pass `--issue-task` at the merge, because the `Task:`
line of the body is the author's.

It can simply be run again. **`--issue <n>` or `--issue none`** is the answer by hand: no lookup
is made, `<n>` is ensured as above, `none` adds nothing, and the merge-completion comment records
it in an `Issue given by hand` row. It counts with the setting on or off. **`--report-only`**
makes the same lookup, says what would be added or why the merge would stop, exits with the same
code and writes nothing.

#### `--report-only` — dry-run the gate chain

`--report-only` runs the whole gate chain exactly as a real merge would
(namespace guard, merge authority, stale-SHA, reviewer verdicts, repo gate,
diff-scope, PR title, commit subjects, CI status, and `merge: pre_checks` in the
merge-result clone), prints the verdict it reached on stdout, and exits before the
merge step. It does not call the merge API, run `post_merge_steps`, sync the
tree, post the merge-completion attestation, or send any task signal.

- Exit `0` when the merge would be authorized. Any refusal returns the same exit
  code a real run would; no new exit codes.
- The merger credential is still minted, for the read calls only.
- `pre_checks` really execute (they are part of the gate); pass
  `--skip-pre-checks` to bypass them as in a real run.
- Without the flag, behavior is unchanged.

#### `--repo-path` binding

Two inputs are read from `--repo-path`'s deployment file and are not content-addressed: the
gate keys used when the PR base commit has no tracked `gate.yaml` (and the deployment
`config.yaml` is not tracked there, see below), and `post_merge_steps` (the commands the verb
then runs). The tracked `gate.yaml` is read at the base commit and needs no binding. Before
either input is taken from the tree, the verb confirms that the tree is a clone of `--repo` on
the platform's configured host:

- `origin` is read **once**, at the git top-level of `--repo-path` itself, and parsed with an anchored parser (`https://`, `http://`,
  `ssh://`, or scp-like `user@host:owner/name`). The tracking remote of the current branch is
  never consulted.
- The **hostname** must equal the configured host, case-insensitively: `github.com` for
  `--platform github`, the host of the resolved git-host base URL for `--platform forgejo`
  (ports are not compared, so a Forgejo SSH remote on another port matches). It is an equality
  test on the parsed hostname, not a substring test, so `https://github.com@other-host/o/r` and
  `https://github.com.example/o/r` are different hosts. Owner and name must equal `--repo`,
  case-insensitively.
- The SSH and HTTPS remotes of one host both pass.
- A tree that is not a directory, not inside a git work tree, has no `origin`, or whose `origin`
  is not one of those shapes is refused, not passed.
- One tree supplies all three: the origin, the fallback gate keys and the steps are read for
  the git top-level T of `--repo-path`. The tree that is confirmed is always T, never a tree a
  config file names.
- No error, log line or JSON output of these verbs echoes the `origin` URL, raw or redacted.
  A refusal names only parsed parts: the remote name `origin`, the parsed host and owner/name,
  and the resolved paths. An `origin` that does not parse (including one carrying a query or
  fragment) is reported as "not a parseable remote URL" without its text, so a token embedded in
  any part of the URL cannot reach stdout, stderr or a log. The `--repo` / `--repo-path`
  consistency check uses the same parser and the same rule.

**Which config file is read.** Every merge-verb reader of the deployment file (`post_merge_steps`
and `post_merge_steps` presence, the fallback gate keys, the retired `merge_requirements` marker,
`merge.git_working_tree`, `sync_tree_after_merge`, the step timeout, the enforcement flags and
the `pre_checks` readers) resolves the file through one resolver:

1. A config file at `--repo-path` or at T wins when its `merge` section holds `post_merge_steps`,
   `merge_requirements`, a gate key or `git_working_tree`, or when it cannot be read as YAML.
   Nothing above T is consulted for it. A file there that is silent on those keys (for example a
   repo-level config holding only a `wait:` section) does not win: resolution falls through to
   rule 2, and never refuses; with no accepted parent the root stays `--repo-path`'s tree.
2. A config file in T's **direct parent** X is used only when its `merge` section declares
   `git_working_tree: <segment>`, a single path segment (no `/`, `.` or `..`) naming a directory
   of X that is not a symlink and resolves to exactly T. This is the wrapper layout: the config
   sits next to the checkout, `--repo-path` is the checkout, steps and requirements load from X,
   and the tree sync runs in T.
3. When no config file exists at `--repo-path` or T, any other config file above T that holds `post_merge_steps`, `merge_requirements`, a gate key
   or the declaration is **refused**, never read as empty: an ancestor that is not the direct
   parent, a direct parent that does not declare T (or declares a symlink, a multi-segment path
   or another directory), or a file above T that cannot be read. The refusal names the resolved
   tree, the config root and the remote. A file above T that holds only other settings is ignored.
4. `--repo-path` must be inside a git work tree. A directory in no git tree (a non-git wrapper, a
   path that does not exist) is refused up front, in both `loadout-merge` and
   `loadout-post-merge`, with exit `1`, before the `--repo`/`--repo-path` consistency check, any
   credential mint or network call, and whatever the skip flags (`--skip-post-merge`,
   `--skip-pre-checks`, `--no-post-merge-tree`). The check reads no remote. When the directory
   itself declares `merge.git_working_tree`, the message names `<directory>/<segment>` as the path
   to pass instead.

**One tree.** The git top-level T of `--repo-path` is the tree that is confirmed, that the gate is
read from, that the post-merge sync advances and that steps run in (their working directory is
`--repo-path`). `merge.git_working_tree` no longer selects a tree: it only has to name T, and a
declaration that resolves to any other directory is a config error.

**Linked worktrees.** When T is a git linked worktree, its main tree M is the parent of
`git rev-parse --git-common-dir`, and rules 2 and 3 apply against M: a config file in M's direct
parent X that declares `git_working_tree: <W>` (a non-symlink single segment resolving to exactly
M) is accepted for T, wherever the worktree lives (beside X or inside `M/.claude/worktrees`).
T stays the tree whose head and origin are used, so the gate keys report from the worktree's
head. A worktree of any other main tree, an undeclared wrapper, or a failed git query refuses as
for a plain tree, and the refusal names both T and M. `merge.git_working_tree` is accepted when
it resolves to T or to M. A common directory that is a bare repository (one kept at `<dir>/.git`,
for example) has no main working tree, so rules 2 and 3 apply against T itself.

**Migration (breaking).** `--repo-path` used to accept a non-git wrapper directory whose config
declared `merge.git_working_tree`; the verbs followed the declaration to the inner tree. That is no
longer accepted. A deployment that passes a wrapper as `--repo-path` must pass the git tree
`<X>/<W>` instead; the config stays in the wrapper X, which keeps declaring
`merge.git_working_tree: <W>`, and is found from T as in rule 2. A deployment whose config sits in a
wrapper without that declaration must add it. Such a layout used to be read by a one-level hop with
no declaration; an undeclared wrapper now refuses loudly instead of being read without proof that
it belongs to the tree.

A refusal names the resolved tree, the remote name `origin` with its parsed host and owner/name,
and the configured host. For
`post_merge_steps`, the verb exits `1` as the last check before the merge call, so nothing is
merged (the check applies only when the file declares steps, and not with `--skip-post-merge`). For the
fallback gate, the keys are not used and the merge is refused through the same path as an
unreadable gate (`pre_checks_error`, which `--skip-pre-checks` bypasses without reading the
foreign file). An absent `--repo-path` is unchanged. `loadout-post-merge` applies the same check
after it confirms the PR is merged and before it advances or checks out anything.

**Fallback gate keys and a tracked `config.yaml`.** When the PR base commit has no tracked
`gate.yaml`, the gate keys come from the deployment `config.yaml`. If that file is **tracked at
the base commit** (its path inside the git tree exists there), a PR could change it, so the keys
are read from the base commit and the working-tree copy is never used; no origin binding applies
to a base read. Whether the file is tracked is decided from its configured path inside the tree,
read lexically: a working-tree symlink in its place (to `/dev/null`, outside the tree, or to a
path absent at base) changes nothing. An entry at that path in the base commit that is not a
regular file (a symlink, dangling or not, or a submodule) is never followed and never replaced by
the working tree: it fails like an unreadable tracked file (the gate-source line says the gate
could not be read), so track `config.yaml` as a regular file. A working-tree copy whose gate keys differ from base's is not used and earns one
warning naming the file and the base commit. A text at base that is not UTF-8, not YAML, or has a
non-mapping `merge:` section fails like a tracked `gate.yaml` would (`pre_checks` refuse; the
reviewer roles and scanners fall back as a pair with a warning). A `config.yaml` that is
gitignored or untracked, or that sits above the git tree, is read from the working tree as
before and the notice says "untracked deployment config.yaml". Neither case is refused; both
notices point at moving the keys to `gate.yaml`.

**Gate-source line.** Every `loadout-merge` run prints exactly one line on stderr naming where
the gate came from:

```text
merge: gate read from .clagentic/loadout/gate.yaml at <sha12>
merge: gate read from .clagentic/loadout/config.yaml at <sha12> (tracked config fallback; no tracked gate.yaml)
merge: gate read from untracked deployment config.yaml at <path> (fallback)
merge: no gate declared
```

A gate that could not be read prints `merge: gate could not be read (see the warnings and errors
reported with it)` instead. `<sha12>` is the first 12 characters of the base commit.

**Deleting the head branch.** `--delete-branch`, or `merge.delete_branch_after_merge: true` in the
repository's config under `--repo-path` (default `false`; a value that is not a boolean refuses
before the merge with exit `1`, naming the file and the key), deletes the pull request's head branch
once the merge is confirmed by readback. Without either, no added host call is made and the output is
unchanged. A refused, failed or unconfirmed merge and `--report-only` delete nothing. The expected
head is the one the gates judged, so a commit pushed since keeps the branch. The result is the
`branch_deletion` object in the JSON (`outcome` `deleted` | `kept` | `error`, `branch`, `reason`,
`detail`, and `commit`, the commit id of a deleted branch) and one line on stderr; it is not part of
the merge comment, and it never changes the merge result, the later steps or the exit code.

<a id="branch-guard"></a>
**The branch guard.** `loadout-merge`, `loadout-close-pr` and `clagentic-loadout branches` delete
through one guard, on both platforms. These are its reasons, stable words:

| `reason` | The branch is kept because |
| --- | --- |
| `default-branch` | it is the repository's default branch |
| `base-branch` | it is the base of its own pull request |
| `open-pr-base` | an open pull request has it as base (also where the host would re-target) |
| `open-pr-head` | an open pull request has it as head (also its own, when the host lists it as open) |
| `open-prs-unreadable` | the list of open pull requests could not be read completely |
| `protected` | the host protects it |
| `head-advanced` | its tip is not the head the pull request had when it was merged or closed |
| `head-unknown` | that head could not be read before the merge or close |
| `head-unreadable` | (`branches`) that head could not be read back from the host |
| `fork-head` | the head is in another repository |
| `head-repo-unavailable` | the pull request names no head repository |
| `branch-absent` | it is already gone |
| `no-pull-request` | (`branches`) no pull request has it as head |
| `closed-not-merged` | (`branches --delete`) its pull request was closed without a merge |
| `delete-failed` | (`branches --delete`, outcome `error`) a host call of the deletion failed |

Before a deletion, the list of open pull requests is read until two reads in a row name the same
pull requests, and after four reads without that it counts as not readable.

Neither host offers a deletion conditional on a commit: the tip is read immediately before the
deletion, and a push landing in that one round trip is lost.

### `loadout-close-pr` — close a PR WITHOUT merging it

`clagentic_loadout.merge.close_verb`. Abandons a superseded/dead PR: issues
a platform-aware `state=closed` PATCH via either the Forgejo or GitHub API.
**Never merges, never lands a diff** — this is the tool-owned counterpart to
clicking "Close" on a PR a release process has decided not to land, not an
alternate merge path.

```
loadout-close-pr --role merger --platform forgejo \
    --repo some-owner/some-repo --pr 42 \
    --authorized-role merger
```

**Gate chain — deliberately NARROWER than `loadout-merge`'s full chain**
(closing abandons a PR; it never lands code on the target branch, so the
stale-SHA, reviewer-verdict, diff-scope, PR-title, and CI-status gates that
exist to protect what lands on `main` do not apply here). What DOES carry
over unchanged, because an abandonment action still needs the same
authorization posture a landing action does — both are PR-terminal actions:

1. Namespace guard (`push.namespace_guard`, reused verbatim) — runs first,
   before any credential or network call.
2. Merge-authority check (`merge.authority`) — the SAME `AuthorityProvider`
   seam `loadout-merge` consumes; a close is refused for the identical
   reason a merge would be, if the calling role has no configured authority
   over this owner/repo/PR.
3. Platform guard (both directions, fail-closed) → credential resolution —
   the SAME credential seam every other `clagentic: loadout` verb resolves a git-host
   token through.
4. Execute the close via the resolved backend's `close_pr` (Forgejo or
   GitHub) — `MergeExecutionError` on any non-2xx response or network
   failure, never a silent partial success.

**Flags:** `--delete-branch` (after the close is confirmed, delete the head branch through
[the branch guard](#branch-guard); the outcome is `branch_deletion` in the JSON and never changes
the exit code), `--platform` (`forgejo` | `github`, required), `--repo`
(`owner/repo`, required), `--pr` (PR number, required), `--role` (whose
authority is checked and whose token is resolved; defaults to the
credential-provider's default role), `--authorized-role` (repeatable — a
role permitted to hold close authority when no external
`AuthorityProvider` is injected), `--git-host-base-url` (Forgejo API base
URL override; ignored for GitHub), `--allowed-namespace` (repeatable —
restrict the close target owner to this namespace).

**No `--body-stdin`/`--body-env` of any kind:** the `{"state": "closed"}`
body is constructed by the two backend `close_pr` functions themselves,
in-process — there is no shell-visible body payload anywhere in this
verb's own invocation.

Exit codes: `0` OK, `1` usage error, `2` token-fetch failed, `4` wrong
platform, `20` namespace denied, `21` authority denied, `26` close failed.

### `loadout-tag-release` — create one release tag

`clagentic_loadout.merge.tag_release_verb`. Creates a single
`vMAJOR.MINOR.PATCH[-prerelease]` tag at a full-sha commit on the repository's
default branch, under the merger role's own credential. It does not bump
versions, write changelogs, publish artifacts or dispatch a workflow.

```
loadout-tag-release --role merger --platform github \
    --repo some-owner/some-repo --tag v0.1.0 \
    --commit 0123456789abcdef0123456789abcdef01234567 \
    --authorized-role merger
```

**Release rules.** Before any write, and also with `--dry-run`, the verb applies
the rules of [`release-check`](#clagentic-loadout-release-check--is-a-release-in-order),
the same code:

- The version has to be newer than the last one of its channel. The channel is
  the one given with `--channel`, otherwise the one the tag's form names (a
  prerelease or not). The last version is the newest version tag of that channel
  on the host, unless `--last-version` names it. Name it to tag a maintenance
  version of an older line.
- `--product-version`, `--channel` and `--text FILE` (repeatable, with `--limit`)
  are judged when they are given.

All faults of these rules are named in one message, with exit code `50`. A
`--text` file that cannot be read or is no text is `51`. The result's
`not_checked` lists the rules nothing was given for.

**Guard chain**, in this order: the namespace guard, then the merge-authority
check (the same `AuthorityProvider` seam `loadout-merge` uses; a tag has no pull
request, so it is asked about pull request 0), then the tag name and commit
shape checks, then the platform guard (both directions) and the credential.
Before any write the host-backed checks run: the default branch is read from the
API (never assumed), the commit must be on its history, and the tag must not
already exist. Every refusal names the value it refused.

**Creation.** GitHub: an annotated tag is `POST git/tags` followed by `POST
git/refs`; a lightweight tag is `POST git/refs` alone. Forgejo: `POST tags` with
`tag_name`, `target` and, for an annotated tag, `message`. A Forgejo-family host
that does not expose that endpoint is refused, naming the host. After creation
the tag is read back and must resolve to the commit.

**Flags:** `--platform` (`github` | `forgejo`, required), `--repo`
(`owner/repo`, required), `--tag` (required), `--commit` (required, 40
lowercase hex characters), `--annotated` with `--message` (otherwise the tag is
lightweight), `--dry-run` (run every check, print the plan, write nothing),
`--role`, `--authorized-role` (repeatable), `--allowed-namespace` (repeatable),
`--git-host-base-url` (Forgejo API base URL; ignored for GitHub),
`--product-version`, `--channel` (`stable` | `prerelease`), `--last-version`,
`--text` (repeatable) and `--limit` (see the release rules above).

**Result.** One JSON object on stdout: `repo`, `tag`, `commit`, `annotated`,
`default_branch`, `platform`, `not_checked`, `readback_sha`, `platform_response_id`, the shared
`readback` object and `dry_run`. A dry run carries the plan fields and
`dry_run: true` only.

Exit codes: `0` OK, `1` usage error, `2` token-fetch failed, `4` wrong
platform, `20` namespace denied, `21` authority denied, `40` tag name is not
v-prefixed semver, `41` commit is not a full sha, `42` tag already exists, `43`
commit is not on the default branch, `44` host exposes no tag-creation API, `45`
a host fact could not be read, `46` the create call failed, `47` the readback
did not resolve to the commit, `48` `--role` does not match the attested
identity, `49` the Forgejo address is not the
[configured git host](integration.md#credentialed-requests-go-to-the-configured-git-host)
(no token was minted), `50` a release rule is not met, `51` a `--text` file
cannot be read or is no text.

### `clagentic-loadout release-check` — is a release in order

`clagentic_loadout.release_check`. Says, before a release takes its first step
that cannot be taken back, whether its tag, version, channel and page text are in
order. It is given everything it judges: it asks no host, needs no credential and
writes nothing. It does not make the text, find the version, prove what a runner
may do or finish a release that failed half way.

```
clagentic-loadout release-check --tag v1.1.0 --product-version 1.1.0 \
    --channel stable --last-version 1.0.0 \
    --existing-tags tags.txt --text notes.md
```

**Every input has to be given.** For what does not exist, give the word `none`.

| Input | Holds | `none` |
|---|---|---|
| `--tag` | the tag the release will make | not accepted |
| `--product-version` | the version in the product's own file | the product has no such file |
| `--channel` | `stable` or `prerelease` | not accepted |
| `--last-version` | the last version of that channel | a first release |
| `--existing-tags` | a file: the output of `git tag -l` or `git ls-remote --tags` | there is no tag |
| `--text` (repeatable) | the text of the release page, as a file; several files are joined | there is no page |

A tag file that names no tag is refused, and so is one with a line that is
neither a tag name nor an object id with `refs/tags/<name>`, because a listing
that did not work leaves such a file behind. A shallow checkout has no tags; list
the remote's.

| Rule | Not in order when |
|---|---|
| `tag-form` | the tag is not `vMAJOR.MINOR.PATCH` with an optional `-prerelease` (build metadata is not accepted) |
| `tag-free` | the tag already exists |
| `product-version` | the product's version is not the tag's |
| `newer-version` | the version is not newer than the last one, by the precedence of semantic versioning |
| `channel` | a prerelease goes to the stable channel |
| `text-length` | the text is longer than `--limit` characters (default 125000, what a GitHub release page takes) |

All faults are named in one run. When the tag itself is malformed, the rules that
need its version are not judged. The result is one JSON object on stdout
(`in_order`, `tag`, `channel`, `text_length`, `limit`, `faults`, `checked`,
`not_checked`); the same in sentences goes to stderr.

Exit codes: `0` in order, `1` usage error, `170` not in order, `171` a file that
was given cannot be read or is no text.

**A prerelease is checked with the text the next stable release will carry**:
give `--text` once for each prerelease since the last stable version and once for
this one. A text that has grown too long then shows a release before it matters.

#### Calling it in a release

The command needs Python 3.10 or newer and nothing installed. A release on a
hosted runner fetches this repository at one commit, named in full, and starts
the file. Raise the commit by a pull request; do not name a branch or a tag.

```
git init --quiet "$RUNNER_TEMP/release-check"
git -C "$RUNNER_TEMP/release-check" fetch --quiet --depth 1 \
    https://github.com/clagentic/clagentic-loadout <full commit id>
git -C "$RUNNER_TEMP/release-check" checkout --quiet FETCH_HEAD
python3 -I "$RUNNER_TEMP/release-check/src/clagentic_loadout/release_check.py" \
    --tag v1.1.0 ...
```

**Without a tool that makes the text**, run those lines in the release workflow
before the step that makes the tag. `loadout-tag-release` applies the rules
itself.

**With semantic-release**, the text does not exist before the tool starts, so the
check is the last of the steps that make it. Those run before the commit, the tag
and the publishing, and an error there ends the run. Save this as
`release-check.cjs`:

```js
const { execFileSync } = require("node:child_process");
const { mkdtempSync, writeFileSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");

const checked = new Set();

module.exports.generateNotes = ({ script, earlierTexts = [] }, context) => {
  const { cwd, env, branch, lastRelease, nextRelease } = context;
  // After a commit in prepare, semantic-release makes the notes again and
  // appends them to the first ones, so each tag is checked once.
  if (checked.has(nextRelease.gitTag)) return;
  checked.add(nextRelease.gitTag);

  const dir = mkdtempSync(join(tmpdir(), "release-check-"));
  writeFileSync(join(dir, "notes.md"), nextRelease.notes || "");
  const tags = execFileSync("git", ["tag", "-l"], { cwd, env, encoding: "utf8" });
  // A version that is being given another channel has its tag on this branch
  // already: only its text is new. A tag that exists elsewhere is not among
  // these and is refused.
  const isNew = !branch.tags.some((tag) => tag.gitTag === nextRelease.gitTag);
  if (isNew && tags) writeFileSync(join(dir, "tags.txt"), tags);

  execFileSync("python3", [
    "-I", script,
    "--tag", nextRelease.gitTag,
    "--product-version", "none", // package.json is not written yet
    "--channel", branch.prerelease ? "prerelease" : "stable",
    "--last-version", (isNew && lastRelease?.version) || "none",
    "--existing-tags", isNew && tags ? join(dir, "tags.txt") : "none",
    ...earlierTexts.flatMap((file) => ["--text", file]),
    "--text", join(dir, "notes.md"),
  ], { cwd, env, stdio: "inherit" });
};
```

and list it in the release configuration after every other plugin that makes
notes:

```js
plugins: [
  "@semantic-release/commit-analyzer",
  "@semantic-release/release-notes-generator",
  ["./release-check.cjs", { script: process.env.RELEASE_CHECK }],
  "@semantic-release/changelog",
  "@semantic-release/git",
  // then the publishing plugins
],
```

`RELEASE_CHECK` is the path of `release_check.py` fetched above. For a
prerelease, put the files of the earlier prereleases' texts in `earlierTexts`;
the workflow collects them before semantic-release starts. A `tagFormat` other
than `v${version}` fails `tag-form`.

### `clagentic-loadout ci` — re-run or cancel one CI run

`clagentic_loadout.ci`. Recovers a pull request stuck at the merge gate by a CI
infrastructure fault, without a human and without a no-change push. It acts on
one run of one repository with the credential of the calling role, and adds no
other write capability: no push, no comment, no workflow dispatch, no setting
change.

```
clagentic-loadout ci rerun  --caller ROLE --platform github|forgejo --repo OWNER/NAME --run ID [--failed-jobs]
clagentic-loadout ci cancel --caller ROLE --platform github|forgejo --repo OWNER/NAME --run ID
```

The caller names the operation; the verb never picks one. `ci rerun` runs the
whole run again, `ci rerun --failed-jobs` only its failed jobs, `ci cancel`
stops a run that is queued or running. One request is made and it is not
retried. The verb does not refuse because the run's commit has moved, because
the run was re-run before, or for any reason of its own; the host's answer is
reported as the host gave it.

**A run stuck queued or in progress** (for example with zero jobs) cannot be
re-run. Cancel it with `ci cancel`, then re-run it with `ci rerun` once it reads
completed. Those are two calls and two records.

| Operation | GitHub | Forgejo |
| --- | --- | --- |
| `rerun` | `POST /repos/{owner}/{repo}/actions/runs/{run_id}/rerun` (201) | not supported |
| `rerun --failed-jobs` | `POST /repos/{owner}/{repo}/actions/runs/{run_id}/rerun-failed-jobs` (201) | not supported |
| `cancel` | `POST /repos/{owner}/{repo}/actions/runs/{run_id}/cancel` (202) | `POST /api/v1/repos/{owner}/{repo}/actions/runs/{run_id}/cancel` (204) |

The Forgejo column was read from the swagger document that Forgejo serves
(`/swagger.v1.json`): it has a cancel endpoint and no endpoint that re-runs a run
or its failed jobs, so those exit with the not-supported code. The commit a run
was started for is read before the call (`head_sha` on GitHub, `commit_sha` on
Forgejo) and printed with the run id on success.

**Who may use it.** The verb label is `ci` in the role-to-verb mapping. By
default only the `merger` role holds it; a repository's `roles:` section can move
it. The credential is the one the credential provider issues for `--caller`, and
`--caller` is bound to the attested invoking identity like every other verb.

**Recording.** Every call is recorded through the telemetry sink
(`telemetry-ci-call/v1`): verb, operation, caller, platform, repository, run id,
the run's head commit, the HTTP status, an outcome and the UTC time. A call that
never reaches the host, for a missing operation or credential, is recorded with
status `0`. With the default sink (`none`) nothing is written and the call is the
same. The record never carries a credential.

Exit codes: `0` OK, `1` usage error, `100` no credential, `101` `--caller` is not
the attested identity, `102` the platform offers no such operation, `103` run not
found (404), `104` forbidden (403; the message names the role), `105` the run is
not in a state that allows it (409, 422), `106` any other host answer or none.

### `clagentic-loadout workflow-dispatch` — start a listed workflow

`clagentic_loadout.workflow`. Starts a named GitHub workflow on a ref of the
repository a checkout belongs to, with the credential of the calling role.
**It is not enabled unless a repository lists the workflow**, and no default
role is given the verb: it has no verb label in `roles:`, so whoever enables it
also gives the role the command.

```
clagentic-loadout workflow-dispatch --caller ROLE --workflow FILE --ref REF [--input KEY=VALUE ...] [--repo-path DIR]
```

The repository is the `origin` remote of the checkout at `--repo-path` (default:
the current directory), and its host must be `github.com`. There is no `--repo`
or `--platform`. The list is the key `workflow_dispatch` of
`.clagentic/loadout/config.yaml` at the top of that checkout, and of no other
file:

```yaml
workflow_dispatch:
  - workflow: build.yml   # a file name, not a path
    refs: [main]          # exact names
```

**What the list protects.** It guards against starting the wrong workflow or ref
by mistake. It is as trusted as the checkout it is read from, so it does not
guard against someone who can edit that checkout.

The checks run in this order, and each refuses before the next: arguments,
`--caller` binding, origin, list, credential (for that `owner/name`). Then one
`POST /repos/{owner}/{repo}/actions/workflows/{file}/dispatches` is made, with
`ref`, `inputs` when given, and `return_run_details: true`, and it is not
retried. The inputs are not checked against the list and their values are never
printed.

Success (200 or 204) prints one JSON object with `platform`, `repo`, `workflow`,
`ref`, `status`, `run` and `note`. `run` holds `id` and `url` when the host's
answer names them; otherwise it is `null` and `note` says the host did not name
the run. The verb does not wait for the run or read its result.

**Permission.** The credential needs the GitHub permission `actions: write`.

Exit codes: `0` OK, `1` usage error, `150` not enabled (no config file, no key,
or an empty list), `151` the workflow or the ref is not listed, `152` the list is
malformed or the file cannot be read, `153` the origin is not a readable
`github.com` repository, `154` no credential, `155` `--caller` is not the
attested identity, `156` forbidden (403; the message names the role), `157` any
other host answer or none.

### `clagentic-loadout workfile` — working files that end by themselves

`clagentic_loadout.workfile.verb`; the umbrella form only. A working file kept
under a key, so that any process of the same user on the host can replace, fetch
and list it by key and name. It is not a record: what has to last belongs
somewhere else.

**Do not put secrets in it.** The files are not encrypted. Directories are
created `0700` and files `0600`.

```
clagentic-loadout workfile put KEY FILE [--name NAME] [--days N]
clagentic-loadout workfile get KEY NAME [--out NEWFILE]
clagentic-loadout workfile list [KEY] [--json]
clagentic-loadout workfile remove KEY [NAME]
clagentic-loadout workfile sweep
```

`KEY` and `NAME` are any text; an empty one, or one longer than 217 bytes once
percent-encoded, is a usage error. One that starts with `-` goes after `--`.
`NAME` defaults to the file name of `FILE`; `FILE` `-` reads standard input and
needs `--name`. A put under the same key and name replaces the file and starts
its life anew; a failed put leaves the earlier file whole. `get` writes the bytes
to standard output, or to a new file with `--out`. `put` and `remove` print one
JSON line; `list --json` prints `{"files": [{"key", "name", "bytes", "ends"}]}`,
`ends` in UTC.

**Life.** A file lives `--days` days, `default_days` without it, `max_days` at
most. There is no value that means for ever. It ends at its own end or at its
put time plus the `max_days` now in force, whichever is first, so lowering
`max_days` also shortens files already kept. An ended file is never fetched or
listed.

**Clean-up.** Every `workfile` call deletes ended files and emptied key
directories first, and so does every `test run` and every `push` that reaches its
scratch sweep. A clean-up that fails there says so on one line of standard error
and changes nothing else. Without a timer, an ended file on a host where nobody
calls loadout keeps its bytes on disk until the next call. For a fixed time, have
a timer run `workfile sweep`; loadout installs none. An example with systemd:

```ini
# clagentic-loadout-workfile.service
[Service]
Type=oneshot
ExecStart=clagentic-loadout workfile sweep
SyslogIdentifier=clagentic-loadout

# clagentic-loadout-workfile.timer
[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
```

**Size.** All live files together stay within `max_total_mb`. A put that does
not fit writes nothing and deletes no live file; the message gives the limit, the
size in use and the largest keys. A replaced file counts with its new size only.

**Settings**, in the user-level config file:

```yaml
workfiles:
  dir: /path/to/store      # default: state/workfiles under the user config directory
  default_days: 7
  max_days: 30
  max_total_mb: 100        # 1 MB = 1048576 bytes
```

`CLAGENTIC_LOADOUT_WORKFILES_DIR` overrides `dir`; either must be an absolute
path. In a session whose shell sandbox does not allow writing to the default
place, point it at one that may be written.

**What is in the store.** `<dir>/<key>/<name>`, both percent-encoded. Each file
starts with one header line that holds its put time and end; `get` returns the
bytes after it. File timestamps play no part. An entry without that header is
never listed, fetched or deleted, with one exception: the temp file a killed put
leaves behind has no complete header and is deleted by the next clean-up.

A stored file that may not be opened (its permissions were taken away) cannot be
recognised. `list`, `get`, `remove` and the size limit treat it as not this
verb's, a put onto its name is refused, and `sweep` names it as not cleared. It
stays on disk, past its end too, until it can be read again. Keys that differ only in upper and lower case
stay apart only on a case-sensitive file system.

Exit codes: `0` OK, `1` usage error, `160` no such file or it has ended, `161`
the file does not fit, `162` the store cannot be used, `163` the config file or
its `workfiles` section is invalid, `164` the `--out` file could not be created.

### `loadout-post-merge` — standalone post-merge re-run for an already-merged PR

`clagentic_loadout.merge.post_merge_verb`. Closes a gap `loadout-merge`
itself cannot: `loadout-merge`'s own `post_merge_steps` tail (see above) only
ever runs inside the SAME invocation that just executed the merge. When a
merge succeeds but its post-merge deploy step fails, hangs, or was never
attempted (`--no-post-merge-tree` / `--skip-post-merge`, or a
`--repo-path`-less bare API-only merge), there was previously no way to
re-fire `post_merge_steps` for that PR afterward without re-running the
full merge gate chain — and `loadout-merge` re-invoked against an
already-merged PR correctly no-ops the merge itself, but still requires
re-satisfying every upstream gate (stale-SHA, reviewer verdicts, diff-scope,
title, CI-status) that made sense before the merge decision, not after one
was already made and recorded.

```
loadout-post-merge --role merger --platform forgejo \
    --repo some-owner/some-repo --pr 42 \
    --repo-path /path/to/checkout --authorized-role merger
```

Runs only the two gate links that matter for a re-run — namespace guard and
merge-authority (the SAME `merge.authority` seam and `--authorized-role`
flag `loadout-merge`/`loadout-close-pr` both already consume: a role
authorized to merge/close a PR is authorized to re-run its post-merge
deploy) — then reads the target PR's LIVE state from the resolved
platform's own API and **positively confirms it is actually merged**
(`merged: true`) before doing anything else. A PR that is still open, or was
closed without merging, is refused (`EXIT_PR_NOT_MERGED`) — never silently
treated as an already-satisfied no-op. Only then does it advance
`--repo-path` to the merged SHA (the SAME `merge.tree_sync.
advance_repo_to_merged_sha` `loadout-merge`'s own post-merge step already
calls) and run `post_merge_steps` (the SAME `merge.post_merge.
run_post_merge_steps` + `merge.post_merge_config.load_post_merge_steps`
`loadout-merge` already calls) — no execution-path logic is duplicated,
only re-sequenced around a narrower gate set. `--repo-path` is **required**
on this verb (unlike `loadout-merge`'s optional, acknowledgment-gated flag)
— there is no "skip" shape for a verb whose entire purpose is running
`post_merge_steps` against a local tree; skipping is simply not invoking it.
The SAME `post_merge_step_timeout_seconds` repo-tier default and per-step
`timeout_seconds`/`liveness_probe` keys (see "`timeout_seconds` —
bounded per-step timeout" above) apply identically here — a standalone
re-run gets the exact same bounded-timeout/verified-liveness behavior a
merge-embedded run would have, via the SAME
`merge.post_merge_config.resolve_post_merge_step_timeout_seconds` call
`loadout-merge`'s own post-merge tail makes.

The advance of `--repo-path` to the merged SHA fetches under the same
destination rule as `loadout-merge` (see "Merge-path fetch destination"
above): the base branch's tracking remote must be a configured remote whose fetch
destination is an http(s) URL with the scheme, host and port of the platform, or a local path or
`file://` URL; ssh, scp-style, `git://` and remote-helper destinations exit `1`
before any git network call, with a category-only message. An anchored fetch
uses the minted merger credential and no ambient credential or global/system git
config; a local fetch carries no credential.

**`--repo-path` is the git tree.** A `--repo-path` in no git work tree (a non-git wrapper
included) is refused with exit `1` before any credential mint or network call; when that
directory declares `merge.git_working_tree`, the message names `<directory>/<segment>` as the
path to pass. Steps run with the git tree as their working directory. See "Migration (breaking)"
under `loadout-merge`.

**`--repo-path` binding.** Once the PR is confirmed merged and before anything is
checked out, a `--repo-path` whose deployment file declares `post_merge_steps`
must be a confirmed clone of `--repo` on the configured host (see
"`--repo-path` binding" under `loadout-merge`); otherwise the verb exits `1`
naming the resolved tree, its `origin` and the host. The steps are read through the same
resolver (the tree's own config, or its direct parent's when that config declares the tree via
`merge.git_working_tree`); any other config above the tree that holds steps is refused.

**`--restore`.** For a merge that installed a release that turns out to be broken:

```
loadout-post-merge --role merger --platform forgejo \
    --repo some-owner/some-repo --pr 42 \
    --repo-path /path/to/checkout --authorized-role merger --restore
```

Every check above is made, in the same order, with the same exit codes. Then
`merge.restore_steps` runs in place of `post_merge_steps`: a list in the shape of
`post_merge_steps`, read by the same loader from the same file under the same
`--repo-path` rules, with the same timeouts, environment, `verify` command and tree.
`{merged_sha}` (and `CLAGENTIC_LOADOUT_MERGED_SHA`) is **that pull request's own merge
commit**, while the steps run in the tree at
the base branch tip. A repository that declares no `restore_steps` exits **33** saying so,
with nothing run and `--repo-path` not moved. A host that reports no full merge commit
exits **27**. Give a restore step `on_failure: fail`: a failed `warn` step still exits 0.
The result adds `restore: true`, `pr_merge_commit`, `base_branch` and
`base_branch_holds_merged_change: true`. **The base branch still holds the merged change**,
so a revert or a fix has to follow before the next install. For a repository that installs
this package, the step is
`clagentic-loadout update --previous --replacing {merged_sha}` (see "Returning to the
previous release"). When the merge verbs of the live release are broken too, use the
direct form described there.

**When the base branch had moved on.** `post_merge_steps` install from the base branch
tip, so `{merged_sha}` is the installed release only if nothing else had merged by the
time of that install. Otherwise it is not the live release:
`update --previous --replacing {merged_sha}` changes nothing and exits **5**, and the
restore step fails. Run the direct form instead, with the live release named in
`--replacing`; the refusal message prints its id.

Never calls a merge or comment endpoint — only a PR-info read, then local
git/subprocess operations. Mirrors `loadout-close-pr`'s own precedent for a
PR-terminal-adjacent action that intentionally runs a narrower gate subset
than a full merge (see that verb's own module docstring, "SCOPE —
deliberately NARROWER than merge.verb's full gate chain") rather than adding
another flag to `loadout-merge`'s own 700+-line gate chain.

### `loadout-merge-procedure` — print the release step for one pull request

`clagentic_loadout.merge.procedure_verb`.

```
loadout-merge-procedure [--caller <role>] --role <role> --platform <p> --repo <owner/name> --pr <n>
    --repo-path <dir> [--git-host-base-url <url>] [--merge-method merge|squash|rebase]
    [--merge-message <text>] [--max-changed-files <n>] [--delete-branch] [--rulings <file>]
    [--accept-commit-subject <commit id>=<reason>]... [--issue-task <id>] [--issue <n>|none]
    [--out <file>]
```

Prints the release step of one pull request as finished command lines, and runs none of them. It
reads the pull request live from the host with `--caller`'s own credential (bound to the attested
identity as the other verbs bind it), pins its head, resolves the reviewer roles `loadout-merge`
requires, reads the roles that hold the `merge` verb, and prints one JSON object: `result`
(`procedure`), `role`, `repo`, `pr`, `platform`, `head_sha` (the 40-hex head as the host reports it
now, never a caller value), `base_sha` (the base branch's tip now, the commit the gate is read at),
`base_branch`, `state` (the host's state, or `merged`), `title`, `required_reviewers`
(`roles`, `source`, `warnings`), `authorized_roles` (`roles`, `source`), `merge_method`, `notes`
and `lines`, an ordered list of `{step, line}`:

| `step` | Line |
| --- | --- |
| `head` | `loadout-git-host-api --caller <role> GET <the pull request's API path>`: the re-read of the head just before the lines below run (on GitHub the absolute API URL, on Forgejo the path, with `--git-host-base-url` when given) |
| `merge_check` | `loadout-merge ... --report-only`: the merge line without `--delete-branch`, run through the whole gate without merging |
| `merge` | `loadout-merge --role --platform --repo --pr --expected-head-sha <head_sha>`, one `--required-reviewer` per role, one `--authorized-role` per role, `--merge-method`, one `--merge-message=<line>` per line of the message when given, `--max-changed-files <n>` only when this verb was given it, `--repo-path`, `--delete-branch` only when this verb was given it |
| `post_merge` | `loadout-post-merge --role --platform --repo --pr`, each `--authorized-role`, `--repo-path` |
| `restore` | the `post_merge` line with `--restore`: run only to return to what was live before this merge |
| `close` | `loadout-close-pr --role --platform --repo --pr`, each `--authorized-role`, `--delete-branch` only when this verb was given it |
| `ruling` | one per `--rulings` entry, in file order: `loadout-ruling record --role --platform --repo --pr`, the entry's values, one `--required-reviewer` per role, `--repo-path`, `--head <head_sha>` |

Every line is one physical line naming an installed command and runs as written: no placeholder,
shell variable, heredoc, pipe or redirect, and every value shell-quoted (a repository whose name
starts with a dot is carried as given). `--git-host-base-url` is carried by every line that takes it
when `--platform forgejo` is given one, and by none on GitHub. `--role` is an opaque word printed into
the lines; `--caller` is the invoking identity that reads the host.

**Reviewer roles.** The roles the repository's tracked gate declares at the base commit, read through
the same loader and resolution `loadout-merge` uses (a role the deployment cannot resolve is dropped
with a warning, carried in `required_reviewers.warnings`); `source` is the line `loadout-merge` prints
for the gate. The procedure adds no role of its own.

**Authority.** No input of this verb decides who may merge: it has no `--authorized-role`. The values
it prints are the roles that hold the `merge` verb label in the effective mapping: the `roles:` mapping
in the trusted user-level config file when present (it replaces the built-in mapping), else the built-in
default. The file is read only if it passes the location check the ruling registry uses; an untrusted
or unusable file exits **3** naming it and prints nothing. `authorized_roles.source` names the file or
the built-in default. The same label is used for the close and post-merge lines, because those verbs
share one authority seam. A caller who wants a different set changes the mapping, not this command.

**Merge method.** The caller's: `--merge-method` (default `merge`) is printed on the merge and
merge-check lines every time, including at the default. No repository setting names a method, because
the right one is a choice per pull request.

**Merge message.** `--merge-message` may hold several lines (a newline is accepted; every other
control character is refused, exit **1**). It is printed as one `--merge-message=<line>` argument per
line, empty lines included, in the `=` form so a line that starts with `-` is never read as an option;
the merge line stays one physical line. `loadout-merge --merge-message` is repeatable: the values are
joined with a newline in the order given, and a single use is sent as given. The text is the merge
commit body (on Forgejo, `MergeMessageField`; on GitHub, `commit_message`); the subject comes from the
pull request title.

**Diff-size cap.** `--max-changed-files N` (a positive integer; zero, a negative number or a
non-integer exits **1** naming the flag and the value) is printed as `--max-changed-files N` on the
merge and merge-check lines only, so a merge run as printed carries a cap other than `loadout-merge`'s
default. Absent, no cap flag is printed and every line is unchanged.

**Accepted commit subjects.** `--accept-commit-subject <commit id>=<reason>` (repeatable, the same
form `loadout-merge` takes; see that section) is printed, shell-quoted and unchanged, on the
merge and merge-check lines only, and only when this verb was given it. A value `loadout-merge`
would refuse, or one holding a control character, exits **1** before any host read. Absent, every
line is unchanged.

**Issue link.** `--issue-task <id>` and `--issue <n>|none` (see `loadout-merge`) are printed on
the merge and merge-check lines only, and only when this verb was given them.

**`--rulings FILE`** is a JSON array of objects with `fence_comment` (an integer), `fingerprint`,
`kind` (one of `loadout-ruling`'s kinds), `rationale`, `requested_by` and `source_ref`, and optionally
`expires` and `reference`. The caller supplies which findings to rule on: the procedure never lists or
chooses kept findings. A file that cannot be read as JSON, is not an array, or has an entry with a
missing or unknown key, a non-integer `fence_comment` or an unknown `kind` exits **64** naming the file
and the entry's index, before any host read.

**It reports and prints.** A role that does not hold `merge`, a pull request that is not open, a gate
that carries warnings or declares no reviewer, a gate whose `pre_checks` cannot be read, and scanners
declared for a role no one requires are notes: one line each on stderr and in `notes`, with exit **0**
and every line printed. Only an unusable input is refused, before any host read: a value that holds a
control character or newline, a role, repository, repository path, base URL, merge message or rulings
value that starts with `-` (the verb's parser would read it as an option), or a required role that
holds `:` exits **1** naming the input.

**`--out FILE`** writes the object to a new file and prints `{"result": "written", "path": ...}`; an
existing file is never replaced (exit **64**, the same rule as `loadout-spec new --out`).

Exit codes: **0** printed, **1** usage, **2** no credential for the caller, **3** the user-level role
mapping is untrusted or unusable, **4** `--platform` does not match the backend that serves it, **7**
`--caller` does not match the attested identity, **27** the host could not be read (pull request, head
or base branch tip), **64** the rulings file or the `--out` path is unusable.

### `loadout-release-detect` / `loadout-release-dispatch`

`clagentic_loadout.release.detector` / `clagentic_loadout.release.dispatch`.
Tag-triggered release detection and an HMAC-signed "task shipped" event
dispatcher. Endpoint, secret, and dispatcher name are all caller-supplied
configuration — this module never bakes in a specific host or dispatcher
literal, and treats an unrecognized `task_id` as a safe no-op rather than a
failure. `loadout-release-dispatch`'s same-repo case (deriving `task_id`
from a merged PR body's `Task: <id>` trailer; the issue is the one a closing word
names, see the issue link under `loadout-push`) takes the body text via
`--merged-pr-body-stdin` (stdin content) — never a caller-named file path.
This module is deliberately git-host-agnostic and never fetches a PR body
itself; a caller wanting the same-repo case fetches the body from the git
host first (e.g. `loadout-git-host-api GET .../pulls/<pr>`, reading its
`.body` field) and pipes it in.

### `loadout-provision-allowlist` — per-role permission-allowlist generator

`clagentic_loadout.provisioning.cli`. Given `--role` (and, optionally,
`--repo-root` to read that repo's `.clagentic/loadout/config.yaml` `roles:`
section),
emits that role's Bash permission-allowlist fragment: both `Bash(<verb>:*)`
and `Bash(<verb> *)` for every verb the role declares. PER-ROLE only — there
is no global, all-verbs fragment. Default behavior prints the fragment
(safe, copy-pasteable); `--write --settings-file PATH` opts into an
idempotent in-place JSON merge instead. See
[docs/provisioning.md](provisioning.md) for the full agent-provisioning
workflow this verb is one step of.

### `loadout-poll-wait` / `loadout-scoped-test-wait`

`clagentic_loadout.wait.cli`. File-poll and long-running-test-wait
primitives used by other verbs' callers; not gate logic themselves.

### Identity binding

Every verb that takes `--caller` or `--role` binds it before any I/O. With
`identity.provider` unset (the default) it binds through the legacy attestation chain,
exactly as in earlier releases. With it set, it binds to the provider seam's `Actor`:
the role minted must be in `Actor.roles`, and the refusal names the role requested and
the roles present, with the verb's existing caller-mismatch exit code.
`loadout-stage-body` binds the same way when a provider is set (exit `5` on refusal; it
binds nothing otherwise), and `loadout-release-dispatch` checks the role whose secret
it reads. Mint results (`loadout-push`, `loadout-review`, `loadout-review-post`,
`loadout-acquire`, `loadout-merge`, `loadout-close-pr`, `loadout-post-merge`) gain two
additive fields, `provider` and `self_declared`. See [identity.md](identity.md#verb-binding).

### `loadout-identity` — show or verify the resolved identity

```
loadout-identity whoami
loadout-identity verify TOKEN [--dir DIR | --peer-id ID] [--now SECONDS]
```

`whoami` resolves the identity through the provider seam and prints it as JSON;
`verify` checks one assertion token. Neither falls back to another identity source.
Exit codes: `0` ok, `1` usage, `90`-`111` one per refusal kind. Full reference:
[identity.md](identity.md).

### `loadout-session` — build a role's settings layer, or launch the runtime with it

```
loadout-session layer  --role ROLE [--write]
loadout-session launch --role ROLE [--runtime COMMAND] [--channel NAME] [--data-dir DIR] [-- RUNTIME_ARGS...]
```

`layer` prints the role's runtime settings layer as JSON; `--write` stores it under
`~/.clagentic/loadout/session/<role>.json` and prints only the path. `launch` writes the
layer the same way and execs `<runtime> --settings <path> <runtime args>`. The layer is
built from the user-level `session_profile` config section. `launch --channel NAME`
(a name other than `live`) execs the runtime with `<data dir>/channels/NAME/bin` prepended
to PATH, the data dir being `--data-dir`, else `CLAGENTIC_LOADOUT_HOME`, else
`$HOME/.local/share/clagentic/loadout`; without `--channel` the environment is passed
unchanged and `update.channel` is not read. A channel bin dir that is missing or holds no
executable `clagentic-loadout` exits `115` naming the resolved path; an invalid or empty channel name
exits `1`. Exit codes: `0` ok (a missing
config is reported on stderr, exit `0`, no layer), `1` usage, `114`-`117` one per failure
kind. Full reference: [session-profile.md](session-profile.md).

**State roots in `permissions.additionalDirectories`.** Beside the scratch root, the layer
grants write access to the loadout state roots the role's own verbs write, and no others.
Each root is resolved when the layer is built by the store's own resolver (environment
variable, then user config key, then `<user config root>/state/<subdir>`), so an overridden
root is the one granted. A legacy role word takes its role's row; a role not listed, or a word
loadout does not know, gets the scratch root only.

| Role (legacy words) | State roots (default subdir) | Written by |
| --- | --- | --- |
| `project-orchestrator` (`lead`), `planner` (`planning_reader`) | `specs` | `loadout-spec seal` |
| `builder` | none | the stores a builder's verbs write (`test-reports`, `check-reports`, `verdict-records`) are read by a gate, and the sandbox is the only bound on a builder session's shell, so none is granted |
| `reviewer`, `security-reviewer` (`security`) | `review-runs`, `review-records`, `review-evidence`, `verdict-records`, `review-queue` | `loadout-review` (its [queue](#the-review-queue) included), `loadout-review-post`, review evidence keeping, verdict records |
| `release-manager` (`merger`) | `verdict-records`, `merge-trees`, `detached-pre-checks`, `test-reports`, `check-reports` | `loadout-merge` record gate, tool merge trees, detached pre-checks, test and check runs |
| `coordinator`, `troubleshooter` (`analysis`), `observer`, `researcher` (`research`), `sysadmin` (`infra`) | none | no loadout state |

**Review engines.** A role whose layer runs `loadout-review` also gets the state roots and
hosts its review engines declare, read from the user-level review profile; see
[session-profile.md](session-profile.md#review-engines-in-a-role-layer).

The rulings registry is a deployment-configured file, not loadout state: it is never
granted here, and a deployment that records rulings under a layer lists its location in its
own roots.

### `loadout-transcript` — read a session transcript

```
loadout-transcript decisions TRANSCRIPT [--json]
```

`decisions` counts the permission decisions of one session, with its subagent
transcripts, per class (`person-asked`, `rule-or-config`, `unclassified`) and per raw
value combination, and lists each person-asked and unclassified decision with its
agent, tool and full input. It reports only: exit `0` on readable input whatever the
counts, `1` usage, `118` when a transcript cannot be read. Full reference:
[transcript-decisions.md](transcript-decisions.md).

### `clagentic-loadout config show` — the effective user config, secrets masked

```
clagentic-loadout config show [--section NAME] [--json] [--config-root DIR]
```

Prints the user-level config file loadout reads, so a deployment can see what is configured
without opening a file that may hold secrets. The path is the one every section reader uses
(`<config root>/config.yaml`, default `~/.config/clagentic/loadout/config.yaml`, built by
`transport.provider_config.user_config_path`); it is named in the output. `--config-root DIR`
reads `<DIR>/config.yaml` instead. The verb writes nothing and has no unmasked mode.

**Output.** YAML in the file's own key order by default. `--json` prints one object:

| Member | Meaning |
|---|---|
| `path` | the resolved file path |
| `path_source` | `default`, or `--config-root` when the flag gave the root |
| `present` | `false` when the file does not exist |
| `sections` | every top-level section (`section` with `--section`: only that one, keyed by its name) |
| `masked_paths` | the key path of every masked value, `section.key.sub` with a list index as its number |

**Masking.** Key structure is always shown. Each section's owner declares which of its keys can
carry a secret (a `CONFIG_SECRET_KEYS` beside the section's name constant): a command's arguments
after the executable (`credentials.token_command_*`, `push.verify.*.argv`, the `merge` gate
commands, `review.profiles.*.carrier` and `.fallback`, `session_profile.runtime_command`) or a
whole value (`post_merge_env`, every value). A scalar whose key is named like a secret (token,
password, secret, private key, api key) is masked in every section unless its owner lists it as
plain. Every remaining string passes through the shared push redaction (URL credentials, auth
headers, token shapes). Every leaf of a section loadout does not own is masked. A masked value
reads `[MASKED]`; a value that cannot be taken from this output is read from its source.

**Sections loadout reads, and what is masked:**

| Section | Masked keys |
|---|---|
| `credentials` | `token_command_forgejo`, `token_command_github` after argv[0] |
| `github_app` | none (slugs, caller and role names) |
| `forgejo`, `git_host` | none declared (a base URL; URL credentials go through push redaction) |
| `attestation` | none (env var names, sidecar paths, policy words) |
| `identity` | none declared (provider names, key-set locators, actors, roles) |
| `builder_identity` | none (name, email) |
| `update` | none declared (channel, source location) |
| `sandbox` | none (paths) |
| `push` | `verify.*.argv` after argv[0] |
| `guard` | none (directory segment names) |
| `review` | `profiles.*.carrier`, `profiles.*.fallback` after argv[0] |
| `review_records`, `review_evidence`, `verdict_records`, `specs`, `test`, `checks` | none (store directories) |
| `rulings` | none (registry path, reference pattern) |
| `rules` | none (groups file path, step names) |
| `role_classes`, `roles`, `model_routing` | none (names) |
| `merge` | `post_merge_steps.**.cmd`, `pre_checks.**.cmd`, `pre_merge_canary.cmd` after the executable |
| `post_merge_env` | every value |
| `push_host_guard`, `read_host_guard` | none (allowed hosts) |
| `session_profile` | `runtime_command` after the executable |
| `wait` | none (patterns) |

**Exit codes.** `0` ok, including a file that does not exist (reported with `present: false`);
`1` usage; `82` the file cannot be read, does not parse, is empty, or its top level is not a
mapping (the path and the problem on stderr; never shown as `{}`); `83` `--section` names a
section the file does not have (the sections present on stderr). The parse problem names its
line and column, not the file's text.

### `clagentic-loadout config set` — write keys of the user config

```
clagentic-loadout config set KEY=VALUE [KEY=VALUE ...] [--check] [--json] [--config-root DIR]
```

Sets keys of the file `config show` reads (`transport.provider_config.user_config_path`;
`--config-root DIR` writes `<DIR>/config.yaml`). KEY is a dotted path: a top-level section and
nested mapping keys; missing mappings along the path are created. VALUE is parsed with
`yaml.safe_load`, so a list or mapping is given in YAML flow form
(`'identity.environment.roles={agent-a: [builder]}'`); a bare `true` or `12` becomes a boolean or a
number, so quote it (`'key="true"'`) for a string. All pairs of one call are applied in one atomic
write, and keys not named keep their values. Keys cannot be deleted.

**Output names key paths, never values**, with and without `--json`, with `--check` and on every
error. Text: one `changed KEY` line per changed key and `wrote PATH` after a write, or
`nothing changed in PATH`. `--json` prints one object: `path`, `path_source` (`default` or
`--config-root`), `changed` (key paths), `written`, `check`, `backup` (path or `null`).

**Write.** The new file is staged beside the original at mode `0600`, fsynced, parsed with the
strict reader's rules and compared with the intended mapping, then renamed over the original, read
back through the strict reader and compared again. A mismatch exits `86` and leaves the prior file
(restored from the backup when the rename had happened). Before the rename the prior bytes are
copied to `<file>.bak` at mode `0600`, replacing the previous backup. A directory the verb creates
gets mode `0700`; a file created from nothing has no backup.

**A write re-serializes the whole file**: key order is kept, YAML comments and formatting are not.
The backup keeps the prior bytes.

**No-op.** When every named key already holds the requested value (same type: `1`, `true` and `1.0`
differ), nothing is written: the file's bytes and mtime stay, no backup is made or replaced, and the
verb prints that nothing changed.

**`--check`** prints the key paths that would change and writes nothing; it exits `84` when any key
would change and `0` when none would.

**Identity.** A set touching `identity.*` is checked before it is written by the identity owner's own
validator (`identity.config.validate_identity_candidate`, the checks `load_identity_config` applies,
plus the environment declaration when the provider is `environment`: the three `*_var` names and a
non-empty `roles` map of non-empty role lists). A refusal exits `85` with that validator's message,
values quoted in it replaced by `[value]`. Other sections get the strict YAML parse only.

**Exit codes.** `0` ok (including a no-op and a clean `--check`); `1` usage (a pair without `=`, an
empty key or path segment, a VALUE that is not YAML, a KEY whose intermediate path is a value that is
not a mapping; the message names the KEY, never the VALUE); `82` the existing file cannot be read,
does not parse, is empty, or is not a mapping; `84` `--check` found a change; `85` the identity
section the set would produce is invalid; `86` the write or its verification failed.

### `clagentic-loadout lint` and `build` — run the declared lint and build commands

```
clagentic-loadout lint  run [--repo-root DIR] [--only NAME]
clagentic-loadout lint  report RUN_ID
clagentic-loadout build run [--repo-root DIR] [--only NAME]
clagentic-loadout build report RUN_ID
```

Two verbs, one code path: the block name (`lint` or `build`) is the only difference. `run` reads
the repo profile's `lint:` or `build:` block ([repo-profile.md](repo-profile.md)), an ordered
mapping of a check name to `{argv, timeout_seconds, env_passthrough, network, cache_env}` (`cache_env` as for `push.verify`: toolchain cache
variables pointed at fresh per-run directories inside the writable directory), and runs the entries in
the order written through the runner `loadout-push` uses for `push.verify`: each `argv` is run
with no shell, stdin closed, in the repository root, under the same environment allowlist plus
the entry's `env_passthrough`, and its whole process tree is ended on a timeout. The run is in
the foreground and stops at the first entry that fails, times out or cannot start. There is no
per-language logic: only the declared argv runs.

Each entry runs inside the child sandbox described in [session-profile.md](session-profile.md#gate-store-verbs-and-the-child-sandbox):
filesystem read-only, a fresh private `TMPDIR`, no network unless the entry sets `network: true`
(the report then records `network: true` for it). A host without the sandbox executable, or where
it cannot start, exits `120` before any run is recorded and names the reason. The verb's own tools
(the sandbox executable, `git`) come from a fixed tool search with an allow-listed environment, and
started as its console script it restarts as `python -I` from a cleaned environment; see
[the cleaned environment and its measured residuals](session-profile.md#the-unsandboxed-part-starts-from-a-cleaned-environment).
The same applies to `test run` and to the verification inside `loadout-push`.

```
$ clagentic-loadout lint run
clagentic-loadout lint: run 20261117T090000Z-4242
  ruff: pass (exit 0)
  mypy: FAIL (exit 1)
clagentic-loadout lint: run 20261117T090000Z-4242 failed; not run: eslint
```

`run` prints the run id and one line per entry to stdout; the repository, head and dirty flag go
to stderr, with the end of a failing entry's output. `--only NAME` runs that entry alone; an
unknown name is a usage error that lists the declared names. A profile with no such block, or an
empty one, runs nothing and exits `122`, naming the profile path and the block. A malformed block
exits `121` before anything runs, with the key path in the message.

`report RUN_ID` prints the recorded run as JSON: `run_id`, `block`, `state` (`passed`, `failed` or
`interrupted`), `repo`, `head_sha`, `dirty`, `started_at`, `finished_at`, `only`, `declared`,
`not_run`, and for each entry that ran its `name`, `argv`, `exit_code` (`null` on a timeout or a
start failure), `timed_out`, `timeout_seconds`, `start_error` and the redacted, size-capped tails
`stdout_tail` and `stderr_tail`. Runs are kept under `CLAGENTIC_LOADOUT_CHECK_REPORTS_DIR`, else
the user-level `checks.reports_dir`, else `<user config root>/state/check-reports`.

Sample blocks (the entries are ordinary commands; an install step is the first entry):

```yaml
# Go
lint:  {vet: {argv: [go, vet, ./...]}}
build: {compile: {argv: [go, build, ./...]}}
# Node
lint:  {eslint: {argv: [npx, eslint, .]}}
build: {install: {argv: [npm, ci]}, bundle: {argv: [npm, run, build]}}
# Python
lint:  {ruff: {argv: [ruff, check, .]}}
build: {wheel: {argv: [python3, -m, build]}}
```

Exit codes: `0` ok, `1` usage, `120` a check failed, timed out or could not start, `121` invalid
profile or block, `122` nothing declared, `123` the run could not be recorded, `124` bad, unknown
or other-verb run id, `125` the recorded run cannot be read. A command's own exit code is
recorded in the report and never returned.

### `clagentic-loadout update` — install a release through the verified venv switch

Installs the release built from a source checkout into the self-managed
per-release venv layout: build into `<data dir>/venvs/<release id>`, run every
console script with `--help`, atomically repoint `<data dir>/venv`, keep the
previous release as the rollback target. A build or verification failure
leaves the live release untouched and removes the release dir it built. It is
the re-install path after a failed or skipped post-merge step, and it does not
change what `scripts/install.sh` or a deployment's `post_merge_steps` do.

```
clagentic-loadout update [--source <checkout>] [--dry-run] [--channel <name>]
                         [--data-dir <dir>] [--bin-dir <dir>] [--config-root <dir>]
clagentic-loadout update --promote <channel> --build <text> [--source <checkout>]
                         [--dry-run] [--data-dir <dir>] [--bin-dir <dir>]
```

- **Source.** `--source`, else the `update.source` key of
  `~/.config/clagentic/loadout/config.yaml`. With neither, it refuses before
  any write and names both places. There is no network lookup: the release is
  the one built from that source. The source must be a checkout carrying
  `scripts/install.sh`; a bare sdist or wheel path is refused.
- **Channels.** A channel is a name for where an install lands. `live` (the
  default) is today's behaviour: the release every process launched from the
  default bin dir runs. The channel is `--channel`, else
  `CLAGENTIC_LOADOUT_INSTALL_CHANNEL`, else the `update.channel` key of the user
  config file, else `live`. Any other name builds and verifies the release as
  usual, then points `<data dir>/venv-<name>` at it and links its console
  scripts into `<data dir>/channels/<name>/bin` (the links target
  `<data dir>/venv-<name>/bin`). `<data dir>/venv` and the default bin dir are
  not touched, so no live process changes. **A process follows a channel only by
  having that channel's bin dir on its `PATH`.** `--channel live` installs
  straight to live and is the force option when a channel is configured. Skill
  install, config seeding and the permission rule copy from the source checkout:
  a live install runs them, a channel install and a promotion do not.
  Channel names are letters, digits, `_` and `-`, starting with a letter or
  digit. Other installer tiers (pipx, uv, pip) have no per-release venvs; they
  say a channel is unsupported and install as before.
- **Promotion.** `update --promote <channel> --build <text>` repoints
  `<data dir>/venv` at the channel's current release with the same atomic
  switch (the replaced live release is kept as previous) and builds nothing.
  `--build` is the name of the build that was run on that release; loadout
  records it and does not run, check or verify it. A promotion switches
  binaries only: it runs no skill install, config seeding or permission rule. To
  refresh those, run a live install from a checkout at the promoted commit
  (`scripts/install.sh --installer venv --source <checkout>`): it reuses the
  promoted release, so nothing is rebuilt, and runs them. (`update` itself ends
  early when the live release already equals the source's, so it does not run
  them in that case.) A promotion is never refused. When the promoted release's recorded commit is an ancestor of the
  replaced live commit, the result says so
  (`promoted_commit_older_than_live: true`) and the switch happens anyway.
- **Pruning.** The live release, the previous live release (recorded in
  `<data dir>/previous-live`) and every channel's current release are kept. A
  process may still run from any other release, so that one stays for 24 hours,
  counted from the install or promotion that switched a link and first found it
  unused (noted in the file `clagentic-loadout-unused-since` in the release's
  folder). It is not removed by itself: a later install or promotion that switches
  a link removes it. Until then the releases take disk space. A release that is
  pointed at again loses its note, and the 24 hours start anew. A call that runs
  longer than 24 hours after its release was replaced can still lose its files.
  An existing release that fails verification is not rebuilt in place: a new one
  is built beside it and switched to.
- **Dirs.** Resolved by the installer exactly as it resolves them:
  `--data-dir`/`--bin-dir`, `CLAGENTIC_LOADOUT_HOME`/`CLAGENTIC_LOADOUT_BIN_DIR`,
  then HOME-derived defaults, with the same empty-HOME fail-fast.
- **One implementation.** For an install, the verb drives `scripts/install.sh --installer venv`
  from the source rather than reimplementing the switch, so release ids,
  verification, switching and pruning cannot diverge. It adds
  `--no-seed-config`, so it never writes the user config file; the installer's
  skill copy still runs (`CLAGENTIC_LOADOUT_SKILLS_DIR` redirects it). `--previous`
  alone switches the link itself, over the same layout (see "Returning to the previous
  release").
- **`--dry-run`** prints the resolved plan and changes nothing. A git checkout
  is built from a clean export of its HEAD commit, so its release id is the
  12-character sha whether or not the checkout has uncommitted changes (those
  are not in the release, and the installer says so). A source that is not the
  top level of a git work tree is built in place and gets a fresh timestamp-pid
  id per run, so its dry-run id is indicative.
- **Same release.** When the live release already equals the source's release
  id, it reports nothing to switch, exits 0 and does not rebuild.
- **Result** (JSON on stdout): `previous_release`, `live_release`, `verified`
  (`null` when nothing was built), `switched`, plus `target_release`,
  `source`, `data_dir`, `bin_dir`, `dry_run`, `channel` and `channel_source`
  (`flag`, `env`, `config` or `default`), and for a live install or promotion
  `restore_command` (see "Returning to the previous release"). A channel install adds
  `channel_release` (its new release) and `channel_previous_release`, and leaves
  `live_release` and `switched: false` describing the untouched live release. A
  promotion reports `channel` as the promoted channel and adds `promotion`,
  `build`, `promoted_commit`, `replaced_live_commit` and
  `promoted_commit_older_than_live` (`null`, with `commit_order: "unknown"`, when
  either commit is not recorded or git cannot tell). A channel flag
  (`--channel`, `--promote`, `--install-channel`) passed with an empty value is a
  usage error naming the flag; an unset value takes the default.

| Exit | Meaning |
|------|---------|
| 0 | switched, nothing to switch, or dry-run; with `--previous`, only after the live link was read back at the restored release (or dry-run) |
| 1 | usage error |
| 2 | no usable source (none given or configured, missing path, no installer) |
| 3 | build, verification or switch failed; live release untouched |
| 4 | the installer refused or died for another reason, or no data dir can be resolved |
| 5 | `--previous`: the live release is not the one `--replacing` names; nothing changed |
| 6 | `--previous`: no live link, or no recorded previous release that is on disk and usable; nothing changed |

The installer's own exit codes are never passed through; they are remapped
onto 3 and 4.

#### Returning to the previous release

```
clagentic-loadout update --previous --replacing <release id or full commit> [--dry-run] [--data-dir <dir>]
<data dir>/venvs/<previous id>/bin/clagentic-loadout update --previous --replacing <release> --data-dir <data dir>
```

`--previous` repoints `<data dir>/venv` at the release the installer recorded in
`<data dir>/previous-live`, with one atomic rename, records the replaced release there, and
reads the live link back. It needs no source, checkout, build, token, network or identity,
and deletes no release. The first form runs the live release; **the second runs from the
kept release's own folder**, for when the live one is broken. The result of every live
install and promotion holds that exact command as `restore_command`, or `null` with
`restore_command_reason`. A release that predates `--previous` has no command to give, so the
direct form is available from the second install of a release that has it.

`--replacing` names the release to take away, so a repeated call is harmless: it exits 5 and
changes nothing. It is required, and `--previous` cannot be combined with `--source`,
`--channel` or `--promote`. The result holds `previous_release` (the replaced one),
`live_release` (the restored one), `target_release`, `data_dir`, `switched` and `dry_run`.

Which release counts as previous:

- after an install or promotion: the release that was live just before it;
- after a second install: the one live before the second; the release before that is no longer
  previous and is pruned as described under "Pruning";
- after a restore: the release the restore replaced, so `--replacing <restored id>` returns to it;
- after a restore and then a new install: the restored release.

**Only one release back can be reached**, no older one. The merged change stays on the base
branch, so a revert or a fix has to follow before the next install. Installed skills and
seeded config are **not** restored. The pipx, uv and pip tiers keep no previous release:
`--previous` says so and changes nothing.

#### Reading the installed source commit: `clagentic-loadout --source-commit`

Every venv-tier release records the full 40-hex commit of the source checkout it
was built from, and whether that checkout was dirty, in a file at the root of the
release venv (`<data dir>/venvs/<release id>/clagentic-loadout-source-commit`).
`clagentic-loadout --source-commit` prints it and always exits 0:

```
$ clagentic-loadout --source-commit
commit=<40-hex sha>
dirty=false
```

- `dirty=false` means the release is exactly that commit. A non-editable install of a
  git checkout is built from a clean export of HEAD (`git archive`, in a scratch
  directory removed afterwards), so uncommitted or untracked changes in the checkout
  never reach the release and the record stays `false`; the installer notes on
  stderr that they were left out. `dirty=true` is not written by the installer.
- `commit=unknown` / `dirty=unknown` means no commit is recorded: a source that
  is not the top level of a git work tree (plain directory, git absent; built in
  place, and the installer says it is not from a commit export), an
  editable install (it runs the live checkout, so a build-time commit would go
  stale), an uninstalled checkout, or a release built before this record
  existed. Nothing fails or blocks on it.
- The record is written into the release venv only, never into the source
  checkout. `--version` output is unchanged. The pipx, uv and pip tiers record
  nothing and report unknown.
- Programmatic readers should parse the `--source-commit` output (two `key=value`
  lines); there is no other supported read path.

#### Checking an install is complete: `clagentic-loadout --check-install [--json]`

A console script's `--help` does not import the dependencies loaded on first use
(the schema validator's `jsonschema` and `referencing`), so a release missing one
can pass `--help` and fail later. `clagentic-loadout --check-install` is a
read-only check, in the interpreter running it, that:

- every dependency the package declares is installed and its top-level modules
  import (the list is read from the installed distribution's metadata, so a
  dependency added to `pyproject.toml` is checked with no change to the check; a
  requirement whose environment marker does not apply is skipped);
- every `clagentic_loadout` module imports; and
- the schema validator in `clagentic_loadout.envelope` resolves.

It prints each declared dependency with its installed version, import names and
status (one JSON object with `--json`: `ok`, `package`, `dependencies`,
`modules_checked`, `failures`). Exit `0` when complete, `65` when not, with each
failure naming the dependency or module and the import error; an unknown option
exits `64`.

The venv-tier installer runs the same check, plus `pip check`, in each release's
own interpreter (`python -I`) before the live link moves. A release that fails
it, including an already-built release reused for a clean commit, is refused or
rebuilt and never switched live as-is; `clagentic-loadout update` inherits this.

### `loadout-doctor` — deployment-conformance check suite

`clagentic_loadout.doctor.cli`. **Read-only**: never mutates config, never
mints or consumes a real credential — safe to run repeatedly, including in
CI. Motivated by a real incident: the `github_app.slugs`
config seam shipped in code but was never provisioned on disk in a live
deployment, and nothing checked that gap until it produced a deterministic
identity-resolution failure in production. `loadout-doctor` is the
conformance suite that would have caught it, inspecting a deployment's
ACTUAL on-disk/env state against the config seams
`transport.provider_config` and `transport.github_app_config` already
define, always reporting RESOLVED values rather than a guess:

1. **Credentials** — for each platform (Forgejo, GitHub), resolves the
   configured `token_command_forgejo` / `token_command_github` helper (same
   precedence `transport.provider_config.resolve_platform_provider` uses),
   confirms the executable exists, is executable, and is not
   world-writable, then runs it with a fixed, non-real probe caller
   (`loadout-doctor-probe` — never a real role name) and classifies the
   outcome. A helper that runs and refuses the probe caller is reported
   `OK` (`downstream-refusal`) — that is the expected shape for a correctly
   configured helper, not a defect. A platform left at the `static`
   default (no command helper configured) is reported `OK`
   (`not-configured`) — there is nothing to validate.
2. **`github_app.slugs` coverage** — the exact gap the incident above exposed: every caller the
   deployment's own role taxonomy declares (`provisioning.roles.
   load_role_verbs`) must have a `github_app.slugs.<caller>` entry once ANY
   per-caller slugs map is configured at all. Flags both directions: a
   declared caller with no slugs entry (the failure), and a slugs entry
   with no matching declared caller (reported for visibility, not a
   failure — a slugs map may legitimately serve a wider caller set than one
   repo's own loaded role taxonomy). A deployment that never configures a
   per-caller map (single global `slug`, or nothing) is a no-op pass. This
   is `clagentic: loadout`'s half of the App-vs-agent coverage question: it confirms
   every caller this DEPLOYMENT's own
   config declares has a slug to resolve its bot login from. The paired
   half — that the slug a broker actually issues for a role MATCHES that
   role's CONFIGURED `app_slug` at credential-mint time, so a wrong-App
   fallback can never silently mint a token under the wrong App's identity
   — is a mint-time enforcement point in this package's reference
   deployment (a gatekeeper-style minting service), outside `clagentic: loadout`'s own
   task boundary; `check_github_app_slugs_coverage` here validates the
   CONFIG SHAPE this package's own `github_app_config.resolve_github_app_slug`
   reads, it does not (and cannot, being a local, read-only conformance
   check) verify what a broker issues at mint time.
3. **Per-repo `.clagentic/loadout/config.yaml` schema** (`--repo-root`) —
   validates each known top-level section (`wait:`, `roles:`, `merge:`,
   [`workflow_dispatch:`](#clagentic-loadout-workflow-dispatch--start-a-listed-workflow))
   through the SAME loader/validator the verb that actually reads that
   section at runtime uses (`wait.config.load_scoped_test_patterns`,
   `provisioning.roles.load_role_verbs`,
   `merge.post_merge_config.load_post_merge_steps`,
   `merge.pre_checks_config.load_pre_checks`,
   `workflow.allowlist.parse_allowlist`, and `merge.gate_config`'s three
   loaders — the last two cover `merge.pre_checks`,
   `required_reviewer_roles`/`authorized_roles`, all
   under the existing `merge:` section (a retired `merge_requirements` key is
   reported as an advisory), see
   [docs/provisioning.md](provisioning.md)'s "Merge-gate config homes"
   section) — never a second, doctor-only schema that could drift from what
   "valid" means to the real consumer. Also flags a `credentials:` section
   (repo-local credentials config is never honored) as a
   conformance finding rather than only a runtime stderr warning. A legacy
   `.loadout/` marker dir (no config at the new path, or a config.yaml only
   present there) is a WARN, not a failure — migration-incomplete signal,
   removed once every repo finishes migrating onto the new path.
3b. **Dead foreign-config `post_merge_steps` cross-check**
   (`check_dead_foreign_post_merge_config`, `--repo-root`) — files matching
   the deployment's `merge.foreign_config_globs` (user-level config, globs
   relative to the repo root; empty by default, which makes this check a
   passing no-op) are a DIFFERENT config surface than
   `.clagentic/loadout/config.yaml` (another tool's per-repo config, not
   this package's own repo-local config), and
   `merge.post_merge_config.load_post_merge_steps` has NEVER read a
   `post_merge_steps` key from them — both the missing-section and
   missing-key path there are documented, silent no-ops. A repo whose
   matched file declares `post_merge_steps` while its own
   `.clagentic/loadout/config.yaml` declares none gets a clean
   `loadout-merge` exit with `steps_run=0` and never deploys, with nothing
   in that run's own output naming the file the steps actually needed to
   live in. This check FAILs that shape, naming every offending matched
   file and the one file `post_merge_steps` must actually
   live in to run. A repo whose `.clagentic/loadout/config.yaml` already
   declares its own live `post_merge_steps` passes even if a matched file
   also mentions the key — a leftover mention there is dead documentation,
   not a dead deploy. THIS CHECK IS DOCTOR-ONLY AND POST-HOC — it fires
   only when someone runs `loadout-doctor --repo-root`. `loadout-merge`'s
   own step 10 (see the `loadout-merge` section, "Dead foreign-config
   `post_merge_steps` cross-check") surfaces the SAME cross-check as a
   loud, non-blocking WARNING at the point a merge actually happens, so the
   class is caught even on an unattended merge where nobody runs doctor.
   The doctor check judges `merge.restore_steps` the same way, each key on its
   own; the merge warning covers `post_merge_steps` only, since no merge runs
   restore steps.
4. **`builder_identity` / `review.reviewer_logins` deployment-tier config**
   (no `--repo-root` needed — always runs) — validates the
   USER-LEVEL config.yaml's `builder_identity:` section
   (`push.identity_config`) and `review.reviewer_logins:` map
   (`review.login_config`) through the SAME loaders `push.verb`'s commit
   re-authoring and a `--required-reviewer` login-override resolution would
   use. Both sections are OPTIONAL; a deployment that configures neither is
   a no-op pass. See [docs/provisioning.md](provisioning.md)'s "Merge-gate
   config homes" section for the full schema and the repo-tier vs.
   deployment-tier design calls.
5. **`merge.pre_checks_sandbox`** (user-level config, always runs) — reports
   whether a pre_checks sandbox is configured and, when it is, the resolved
   `argv0`. Not configured is an `OK` result carrying an advisory (the sandbox is
   opt-in and loadout requires none); a configured value `loadout-merge` would
   refuse is a failure. See [docs/provisioning.md](provisioning.md), "Pre-check
   sandbox".
6. **`role_classes` and the groups file** (user-level config, always runs) —
   validates the `role_classes:` section through the loader the `loadout-profile brief`
   verb uses, and the groups file `loadout-rules` reads. A `role_classes` entry with a
   class that does not exist, or a groups file that exists and cannot be parsed, is a
   failure naming the value or the resolved path. No groups file configured, or none at
   the configured path, is an `OK` advisory (group rules are then empty). With
   `--repo-root`, a repository whose profile class differs from the class the groups
   file assigns it, or whose assigned class the profile schema does not admit, is reported
   as an advisory in the same line and never fails the check.
7. **Consumer map** (user-level config, always runs) — reports where the consumer map (`loadout-interface consumers`) is, how
   many confirmations it holds and the oldest and newest `confirmed_at` with their age. Always
   `OK`: an old, missing, unconfigured or unreadable map is an advisory only. See
   [interface.md](interface.md).

Exits `2` (`EXIT_CHECKS_FAILED`) if any check's outcome is a failure, `0`
if every check passes. `--repo-root` opts into the schema check and the
dead-foreign-post_merge_config cross-check, and scopes the slugs-coverage
check's role taxonomy to that repo; omitting it skips both repo-scoped
checks and falls back to the built-in reference role mapping for slugs
coverage. The deployment-tier identity check (item 4 above) always runs,
with or without `--repo-root`.

### `clagentic-loadout unshipped` — finished work that has not reached its users

```sh
clagentic-loadout unshipped [--repo-path <checkout>] [--json] [--caller <role>] \
    [--git-host-base-url <url>]
```

Read-only. For one checkout, or for every repository the user-level config names, it
lists three things, oldest first, each with its age, and ends with the oldest of all:

1. **Open pull requests** and what each waits for: `draft`, `reviews`, `checks`, or
   `merge` when nothing else is missing. Required reviewers, their verdicts at the head
   and the CI status are judged by the same functions `loadout-merge` uses, at the tip of
   the base branch. When the required reviews cannot be determined, that is `unknown` and
   the checks are still named. Reviewers that a merger adds with `--required-reviewer`
   are not known to this command.
2. **Commits on the default branch that the installed version does not have**, on the
   first-parent line, oldest first. Age is the time since the commit's committer date.
3. **Commits in worktrees and local branches that were never pushed.** A head is left out
   when it is on or under any ref of the origin (pull request refs included), has the same
   tree as a commit there, changes only files that are the same at the default branch tip,
   or has every patch on the default branch. One entry stands for each line of work: its
   last head, every branch and worktree that holds a step of it, the number of commits not
   on the origin, the age of the newest and the lines added and removed.

What cannot be read is `unknown` with the reason; the other parts are still there.

A reason is a sentence of this command. It never holds the text of another module's or
program's error, because such text can hold a credential: it names the step that failed and
the class of the error, an exit code, an HTTP status or a count, and names, paths and commit
ids the command prints anyway. Where another command shows what went wrong, the reason names
it: `git -C <path> status` or `git -C <path> ls-remote origin` for the checkout and its
origin, `loadout-doctor --caller <role>` for the credential and the host,
`loadout-merge ... --report-only` for a pull request's gate, reviews and checks. The one
error that keeps its own text is a malformed user-level config file, on standard error.

Nothing is written: no fetch, prune or checkout. The origin's refs are read with
`git ls-remote` from an empty repository, so a checkout's ssh command, helpers or
upload-pack program are not in force; an origin that is a local path is read in place,
without `ls-remote`, so no upload-pack is started there. Every git process that reads a
checkout, those of the merge functions included, is allowed no transport, lazy fetch or
optional lock and runs with hooks and fsmonitor off; the reads start no filter, external
diff or textconv program. A commit that is only on the host is therefore not compared, and
the part says so. When a pull request's gate cannot be read, its reviews and required
checks are `unknown`. The host is read with `GET` only, with the credential of `--caller`.

#### Configuration

In the user-level config file (`~/.config/clagentic/loadout/config.yaml`), never in a
repository:

```yaml
unshipped:
  repos:
    my-tool:
      path: ~/src/my-tool
      version_command: [my-tool, --source-commit]   # optional
```

`version_command` is run without a shell, outside any checkout, for at most 20 seconds.
The installed version is the first full 40-hex commit id on its standard output. Without
it, part 2 is `unknown`. `--repo-path` naming a configured checkout uses that entry.

#### JSON

`--json` prints one object. `schema_version` rises when a field is removed or changes its
meaning.

```text
{ "schema_version": 1,
  "repositories": [ { "name", "path",
                      "pull_requests": part, "not_installed": part, "never_pushed": part } ],
  "oldest": { "repository", "part", "label", "age_seconds" } | null }

part: { "state": "ok" | "unknown", "reason": string | null, "notes": [string], "entries": [] }

pull_requests entry: number, title, url, head, draft, waits_for, unknown ({what: reason}),
                     required_reviewers, age_seconds
not_installed entry: commit, subject, age_seconds
never_pushed entry:  head, branches, worktrees, commits, lines_added, lines_removed,
                     age_seconds
```

#### Exit codes

`0` it answered, unknown parts included; `1` usage, or no repository to read; `3` the
user-level config file is malformed. Nothing is signalled by exit code for being old.

### `clagentic-loadout branches` — the branches of merged or closed pull requests

```sh
clagentic-loadout branches --platform <p> --repo <owner/name> --role <role> \
    [--git-host-base-url <url>] [--json] [--branch <name>]... \
    [--delete [--include-closed] [--authorized-role <role>]... [--allowed-namespace <owner>]...]
```

Lists every branch of one repository exactly once, as `merged`, `closed` (not merged, said beside
the branch with the pull request's number: its work may exist nowhere else) or `kept` with a reason
of [the branch guard](#branch-guard). A branch is `merged` or `closed` only when no open pull request
uses it and its tip is the head one of its pull requests had when it ended. On Forgejo that head is
read from `refs/pull/<n>/head`, not from the pull request record. Without `--delete` only `GET`
requests are sent.

- `--delete` deletes the `merged` branches; with `--include-closed` also the `closed` ones. It first
  runs the namespace and merge-authority checks of `loadout-close-pr`, reads each branch again right
  before deleting it, goes on after a failure, and reports each branch as `deleted` (with its commit
  id), `kept` or `error`.
- `--branch <name>` (repeatable) limits the call to those branches; a name that does not exist is
  reported as `branch-absent`.
- `--role` is required.

Every page of the branch and pull request lists is read. A list that stops advancing, passes the
page limit or fails on a page ends the call with exit `145` and nothing deleted. The open pull
requests are read at the start of the call: one opened on a branch after that is not seen.

`--json` prints one object. `schema_version` rises when a field is removed or changes its meaning.

```text
{ "schema_version": 1, "platform", "repo", "delete", "include_closed",
  "branches": [ { "branch", "commit", "status": "merged" | "closed" | "kept",
                  "pull_request", "reason", "detail",
                  "outcome": "deleted" | "kept" | "error" } ] }
```

`commit` is absent for a name that does not exist; `outcome` only with `--delete`.

Exit codes: `0` answered; `1` usage, or no `--role`; `140` no credential; `141` `--role` is not the
attested identity; `142` git host refused; `143` namespace denied; `144` authority denied; `145` a
list could not be read completely; `146` at least one deletion ended in `error`.

## `loadout-spec`: the standard spec

```
loadout-spec new  --role ROLE [--repo-path DIR] [--ref REV] [--repo NAME] [--groups-file FILE]
                  [--consumers-file FILE] [--path GLOB]... [--element NAME]... [--symbol SYMBOL]...
                  [--removed-at REV] [--supersedes HASH] [--from-review COMMENT_ID]... [--out FILE]
loadout-spec seal --file FILE [--repo-path DIR] [--head SHA]
loadout-spec show HASH [--chain | [--out FILE] [--field NAME]...]
```

(also `clagentic-loadout spec new|seal|show`.) A spec is one document, written by
one role before the build, that every later role reads unchanged: the builder works
to it, the reviewer judges against it, and the roles after the reviewer fetch the
same version by hash. The role is an opaque key: `new --role` records the string and
checks only its shape (letters, digits, `-` and `_`, at most 64 characters, starting
with a letter or digit, the grammar every other role key here is held to). Nothing in
the spec or the verbs branches on which role it is, and no role list is built in.

### The schema

The published contract is `schemas/spec.schema.json`
(`https://clagentic.ai/schemas/loadout/spec.schema.json`, `schema_version` 1).

| Field | Content | Source |
|---|---|---|
| `role` | The authoring role. | `--role` |
| `head_sha` | The full commit sha of the branch head it was sealed at. | `seal` |
| `sealed_at` | UTC time of the seal. | `seal` |
| `supersedes` | The hash of the sealed spec this one replaces, or `null`. | `new --supersedes` |
| `goal` | What the change is for. | authored |
| `scope` | `in` and `out`, lists of strings. | authored |
| `acceptance_criteria` | At least one `{id, given, when, then}`; ids are unique in the spec. Each may carry an optional `evidence` object, `{tests, run}` with at least one of them: `tests` lists test ids in the form the test-report store records (`<classname>::<name>`), `run` names one test-report run id for a criterion no test can show. `loadout-merge` reports per criterion whether the evidence is shown at the pull request's head and refuses nothing on it; see `loadout-merge`. `show` prints it as authored. | authored |
| `class_rules` | `{source, note, class, rules, paths}`: the repository class, the rule statements of each class in effect, and the per-path overrides. | the repo profile |
| `group_rules` | `{source, note, items}`: the group rules that apply to the repository, items as strings. | the groups file |
| `consumers` | `{source, note, items}`, each item `{consumer, disposition}` | no source yet |
| `impact` | `{source, note, head_sha, languages_covered, cap, skipped_files, items}`, optional: the importers and importing tests of each `--path`, for Python and JavaScript. See [The impact section](#the-impact-section). | `new --path`, from the tree at `--ref` |
| `call_sites` | `{source, note, head_sha, cap, items}`, optional: the places that refer to each `--symbol`, each with a disposition. See [The call sites section](#the-call-sites-section). | `new --symbol`, from the tree at `--ref` |
| `removal_ledger` | `{source, note, base_sha, head_sha, items}`, optional: each test case, public symbol and verb the change removes, each with a disposition. See [The removal ledger](#the-removal-ledger). | `new --removed-at`, from git objects |
| `test_plan` | `{source, note, declared, plan}`: the commands the profile's `test` block declares, and the author's plan. | profile + authored |
| `verification_evidence_owed` | `{gate, note}` entries naming the verdict records that must exist. | authored |
| `rulings_already_made` | Decisions the build must not reopen. | authored |
| `profile_completeness` | `{source, note, items}`: one line per thing the repo profile is missing or has wrong. | the repo profile |
| `docs_only_justification` | Why no tests are needed because only documentation changed, or `null`. | authored |
| `remedy` | `{source, note, items}`, optional: one entry per open blocking finding of the reviews a fold round answers. See [Fold rounds](#fold-rounds). | `new --from-review` + authored |
| `guidance` | `{source, note, tests, classes}`, optional: the builder guidance, the text `loadout-profile brief --role` prints for a build role. | the profile brief |

`new` fills `class_rules` and `test_plan.declared` from the repo profile through the
same reader `loadout-profile check` uses (the working tree, or `--ref`), by way of
one function, `review.profile_brief.profile_brief`, that returns the class, the rule
statements, the overrides and the declared test commands. A repository with no
profile leaves both sections empty and says so in `note`; an invalid profile is
refused (exit 54), because a half-read profile would be filled in silently.
`new` also fills `profile_completeness` through the same computation `loadout-profile
check` reports (see [repo-profile.md](repo-profile.md#completeness)): the posture keys that
are missing, unrecognised or unconfirmed, and a retired `stakes.yaml`. Each item names a key
and how to fix it, never the value the profile holds; an empty list says the profile is
complete. This is reporting from the working tree (or `--ref`), not a gate input.
`new` fills `group_rules` from the groups file, through the same resolution as
`loadout-profile brief --role` (one function, `rules.applying.applying_group_rules`; see
[`loadout-rules`](#loadout-rules--the-group-rules-for-a-repository) for the file and its sources).
`--repo NAME` names the repository (default: the name of the origin of `--repo-path`, also when
`--ref` is given), and `--groups-file FILE` names the groups file ahead of the environment variable
and the `rules.groups_file` setting. `source` is `<path> (<origin>)`, where origin is `flag`, `env` or
`config`. Each item is a string, `<group id>/<rule id>: <statement>`, followed by
` [source: <source>]` when the rule has a source. The section is filled for every role. A groups
problem never stops the draft or changes the exit code: with no groups file configured, an
unreadable or malformed file, an unnameable repository, or no group selecting the repository, the
section is empty (`items: []`) and `note` gives the reason. `consumers` is filled only when
`--path` or `--element` names what the change touches and the consumer map is available (see
[interface.md](interface.md)): one item per consumer and element, `source` set to
`<path> (<origin>)`, each with a placeholder disposition for the author to replace. Otherwise it is
present and empty with `source: null` and the note `no source yet` (or, with something named and no
map, the reason), for the author to fill or leave. No field of a spec carries a posture value, and the schema refuses any key it does not name.

### The impact section

`new --path GLOB` also fills `impact`, placed next to `consumers`: for each file matching a glob, the
files of the same repository that import it and the test files that import it. It is computed from
the tree at `--ref` (default `HEAD`), which is resolved to one commit once; the tree is listed with
`git ls-tree` and every file read with `git show` at that commit, so the working tree is never
consulted. The section is built by one function, `spec.impact.compute_impact`, over one graph type,
`spec.import_graph.ImportGraph`, which one builder per language fills:
`spec.import_graph.build_import_graph` (Python) and `spec.js_imports.build_js_import_graph`
(JavaScript). No network call is made and nothing is stored.

Shape: `{source, note, head_sha, languages_covered, cap, skipped_files, items}`. `head_sha` is the
commit the section was computed at and `languages_covered` is `["python", "javascript"]`. Each item is
`{path, language, status, importers, importing_tests, note}`; `importers` and `importing_tests` are
`{files, more}`: up to `cap` paths (25, the constant `spec.impact.IMPORTER_CAP`, applied to each list
separately) and the count of the rest. A file that imports nothing named reads `none found` in
`note`.

Limits:

- Python, parsed with the standard library `ast`: `import a.b`, `from a import b` (a name or a
  submodule) and relative imports resolved against the package layout (a directory with
  `__init__.py` is a package; a directory without one is also reachable by its path from the
  repository root). Imports inside functions and `try` blocks count; dynamic imports
  (`importlib`, `__import__`) and string references do not.
- JavaScript (`.js .jsx .mjs .cjs`), read by a standard-library tokenizer that skips comments,
  strings, template literals (with nested `${}`) and regular-expression literals. An import makes an
  edge only with a plain string literal specifier (a template literal with no substitution counts):
  `import x from 'a'`, `import 'a'`, `export { x } from 'a'`, `export * from 'a'`, `require('a')`
  and `import('a')`. A variable, a concatenation or a template with a substitution adds none.
  Only relative specifiers (`./` or `../`) resolve, from the importing file's directory; the first
  path present in the tree wins, in this order: the exact path, the path plus `.js`, `.jsx`, `.mjs`,
  `.cjs`, then `<path>/index` plus the same four (a specifier ending in `/` tries the index only). A
  bare specifier (a package name, `node:`), an absolute path, `.` or `..` alone, a path outside the
  tree and one that matches no file add no edge. TypeScript, `package.json` `exports`/`imports`
  maps, path aliases and `node_modules` are not read. A `/` after `)`, `]`, `}` or an operand is
  division, so a regular expression literal straight after `)` is not recognised. A JavaScript file
  is imported only by JavaScript files, and a Python file only by Python files.
- A file in another language has `status: not_computed`, its language named in `language` and
  `note`, with the covered languages listed. An extension that is not recognised says so rather than
  naming a language. A glob that matches no file has `status: no_match`.
- A test file is one under a `test` or `tests` directory; a Python file named `test_*` or `*_test`,
  or `conftest.py`; a JavaScript file under a `__tests__` directory or named `*.test.<ext>` or
  `*.spec.<ext>`. Everything else that imports the path is an importer.
- A file-import graph only: no call graph, and nothing outside the repository. Source files that
  cannot be read (over 512 KiB, not UTF-8) or parsed (for JavaScript: an unterminated string,
  comment, template or regular expression) add no import, so a list may be short by them: they are
  counted in `skipped_files` and named in the optional `skipped_paths` (up to the cap). A requested
  path that is itself one of them is `status: not_computed`, with the reason in `note`, never
  `none found`.
- A relative import is resolved from the importing file's own directory, with or without
  `__init__.py`. `import a.b.c` also records an edge to the `__init__.py` of `a` and `a.b` when they
  exist in the tree.
- If the ref or tree cannot be read the section is empty and `note` says why; the draft is still
  written. The section is a report and never refuses an action. It is optional in the schema: specs
  sealed before it existed, and drafts with no `--path`, carry none.

### The call sites section

`new --symbol SYMBOL` (repeatable) fills `call_sites`, placed right after `impact` (or after
`consumers` when there is none): for each function, export or verb the change names as changing,
the places that refer to it, so the author states before the build who depends on it and whether the
change handles each. `--element` keeps its meaning, the consumer map; `--symbol` is separate. It is
computed from the tree at `--ref` the way `impact` is (one resolved commit, every file read with
`git show`, no network call), by `spec.call_sites.compute_call_sites`.

A symbol is `<path>::<name>`, a Python top-level function or class or a JavaScript exported name
defined in `<path>` (`kind` `function` for Python, `export` for JavaScript), or a name with no `::`,
a command-line verb (`kind` `verb`, `defined_in` `null`). Shape: `{source, note, head_sha, cap,
items}`; each item is `{symbol, kind, defined_in, language, status, note, sites, more}` with `status`
`computed`, `not_computed` or `no_match`, and each site is `{file, line, test, disposition}`. `test`
is whether the file is a test file, as in the impact section. At most `cap` sites (50, the constant
`spec.call_sites.CALL_SITE_CAP`) are listed per symbol, in file and line order, and the count of the
rest is in `more`.

**Disposition.** `disposition` is `null` when the section is drafted. The author of the spec replaces
it, for each site, with `{"kind": "changed", "note": ...}` (the change touches the site),
`{"kind": "unaffected", "note": ...}` (the change leaves it correct, and the note says why) or
`{"kind": "out", "note": ...}` (left out by decision), each `note` a non-empty string. `seal` refuses a
disposition in none of these forms (exit 52) and accepts `null`.

What counts as a site:

- A function or export: any reference to the name as an identifier in a file of the same language at
  the head, other than the definition itself and, in JavaScript, its export statement in the defining
  file. Python is read with `ast` (a name, an attribute, or a `from ... import name`); JavaScript with the
  tokenizer of the impact section, so a mention in a string, template, regular expression or comment is
  not a site. Over-listing is preferred to missing a caller: a different function of the same name
  elsewhere is listed too.
- A verb: each line of each tracked text file where the verb occurs as a whole word, `-` counting as
  part of the word, so `tool-one` is not found in `tool-one-extra` or `my-tool-one`. Files that cannot
  be read as UTF-8 text are skipped and counted in `note`.
- Not resolved: a method or a nested function as the symbol; a dynamic or reflective use (`getattr`,
  `obj[name]`, a string dispatch); TypeScript; the packaging of a name by a bundler.

A symbol that cannot be computed is listed with its status and a `note` that says which: a path not
in the tree or a name not defined there is `no_match`; a path in a language that is not covered,
source that cannot be read, or source that cannot be parsed is `not_computed`. Nothing is guessed,
and the verb exits 0 (a value that is neither `<path>::<name>` nor a bare name is a usage error).

**Supersede.** With `--supersedes` and no `--symbol`, `call_sites` is recomputed at `--ref` from the
carried symbols (and dropped when it carries none). A disposition moves to a recomputed site with the
same symbol, the same file and the same stripped source line text, the text read at the head the
carried section was computed at; any other site, a site added since included, starts with `null`.

**Seal and review.** `seal` lists every site whose disposition is `null`: one line each on standard
error (`loadout-spec: call site <symbol> at <file>:<line> has no disposition; ...`) and
`call_sites_undisposed` in the output, a list of `{symbol, file, line}`. The seal still succeeds. A
`loadout-review run` given `--spec-hash` quotes the same undisposed sites in one `Call sites with no
disposition` section of every chunk prompt (up to 40, the rest counted), as data from the spec and
not an instruction, and binds that text into its resume key; a spec with no undisposed site, or no
`--spec-hash`, leaves the prompt and the resume key exactly as they were. The reviewer is given no
new tool and no second pass. Nothing refuses: no exit code, gate or merge input depends on
`call_sites`.

Schema change: `call_sites` is an additive, optional property of `schemas/spec.schema.json`, as
`impact` and `remedy` were, so `schema_version` stays 1 and a spec sealed without it still validates
and loads.

### The removal ledger

Nothing a change removes should disappear without a line saying where that behaviour went. The
removal report (`spec.removals`) is computed from a change, from the merge base to the head, and is
shown at push, at review and at merge; the spec's `removal_ledger` carries one line per removed item,
and an item with no line is listed as undisposed. It is reporting only: no push, review, seal or merge
outcome changes.

**Items.** An item is removed when it is present at the base and absent at the head; a file deleted
outright removes every item it held, and a rename is the deletion of the old path's items and nothing
else (no move is inferred from a same-named item elsewhere).

| kind | what | key |
|---|---|---|
| `test` | Python: a top-level function whose name starts with `test`, or a method starting with `test` of a top-level class whose name starts with `Test`, in a test file (see [The impact section](#the-impact-section)). JavaScript (`.js .jsx .mjs .cjs`): each `test(` or `it(` call whose first argument is a single string literal, in a test file; `describe` nesting is not tracked, and a title present n times at the base and m < n times at the head gives n - m items. | `<path>::<name>`, `<path>::<Class>::<name>` or `<path>::<title>` |
| `symbol` | The public symbols of a non-test file, as the push report on new public symbols reads them: a top-level `def` or `class` not starting with `_`, or a name a JavaScript file exports. | `<path>::<name>` |
| `verb` | A key of `[project.scripts]` in a `pyproject.toml`, or of the `bin` object of a `package.json` (a string `bin` names the package `name` with any `@scope/` prefix removed, the name npm installs it under). | the bare verb name |

**Not computed.** Languages other than Python and JavaScript are not covered (TypeScript included): a
changed source file in another language, a covered file that cannot be read or parsed at either side,
and a `pyproject.toml` read on a Python without `tomllib` (before 3.11) are listed under `not_computed`
with the reason, add no item, and the rest of the report is still computed. A revision or file list
that cannot be read at all makes the whole report `not_computed`, with the reason as its note.
Documents and data files are not listed.

**The section.** `removal_ledger` is `{source, note, base_sha, head_sha, items}`; each item is
`{item, kind, disposition}` with `kind` one of `test`, `symbol` or `verb`. The `disposition` is `null`
or exactly one of `{kind: "replaced_by", replacement}` (the test or symbol that carries the behaviour
now), `{kind: "moved_to", repo, task}` or `{kind: "retired_by", decision}`; every string is non-empty,
and any other shape fails the schema at seal. `new --removed-at REV` computes the section between the
merge base of `--ref` (default `HEAD`) and `REV`, and `REV`, in `--repo-path`, each item with a `null`
disposition, placed after `call_sites` (or after `impact`, or `consumers`). Lines the draft already
holds (from `--supersedes` or by hand) keep their disposition when the item and kind match, and a held
line that is no longer computed is kept as authored. Without `--removed-at` the section is left exactly
as the draft holds it. A revision that cannot be read leaves the held lines, says so in the section's
`note` and in a warning on standard error, and the draft is still written.

**Seal and review.** `seal` names each line whose disposition is `null` on standard error and in
`removal_ledger_undisposed` of its output, a list of `{item, kind}`, and still exits 0.
`loadout-review run` computes the report between the policy base and the head through the run's
policy reader, for the whole pull request, and matches it against the ledger of `--spec-hash` (with no
spec every item is undisposed). When at least one item is removed, every chunk prompt carries a
`Removed behaviour` section listing each item with its kind and its ledger line, or `no ledger line`,
quoted as data, and asks the reviewer to state a finding for removed behaviour left without a
replacement, a move or a retiring decision; the section is bound into the resume key only when there
is one, so a change that removes nothing leaves the prompt and the resume key byte-identical. The run
result gains `removed_behaviour`: `{status, base_sha, head_sha, items: [{item, kind, disposition}],
undisposed: [item keys], not_computed: [{path, reason}], note}`; with nothing removed `items` is empty
and `note` is `none`, and a failure to compute is `status` `not_computed` with the reason. The exit
code and the verdict are the same in every case.

**Merge and push.** See the removed behaviour paragraphs under `loadout-merge` and `loadout-push`.

Schema change: `removal_ledger` is an additive, optional property of `schemas/spec.schema.json`, as
`call_sites` was, so `schema_version` stays 1 and a spec sealed without it still validates, loads and
supersedes as before.

### The three verbs

`new` writes a **draft**: the sealed form minus `head_sha` and `sealed_at`. A draft is
an ordinary file (`--out FILE`, or standard output) that the author edits; `--out`
never replaces an existing file.

`seal` validates the draft (a non-empty `goal`, at least one acceptance criterion, no
repeated criterion id, no unknown key), binds it to a branch head, stores it as a
content-addressed artifact under the specs root, and prints one JSON object:
`spec_hash`, `head_sha`, `role`, `sealed_at`, `supersedes`, `artifact` (the path),
`remedy_undecided` (the ids of remedy entries with no decision), `call_sites_undisposed` (the call sites with no
disposition; see [The call sites section](#the-call-sites-section)), `removal_ledger_undisposed` (the ledger lines with no
disposition; see [The removal ledger](#the-removal-ledger)) and `pr_body_copy`. The head is `--head` or, by default, `git rev-parse HEAD` in
`--repo-path`; it must be a full sha (40 or 64 lowercase hex digits).

The sections the repo profile fills (`class_rules`, `test_plan.source` and `test_plan.declared`,
and `profile_completeness`) are taken from the profile of `--repo-path` at the bound head, through
the same code `new` uses, so a draft made in another directory cannot seal another repository's
sections (or none). The author's `test_plan.plan` is kept, and so is `test_plan.note` unless it is a
note `new` derived. A section that differs from the draft's is replaced and named on standard error,
one line per section; a draft that matches seals byte for byte as before, with no line. A profile
that is invalid at the head leaves the draft's sections as they are, with one line on standard
error, and a head that is not a commit of `--repo-path` leaves them as they are; nothing new refuses and no exit code is added. `group_rules` are not
re-derived: they also depend on `--repo` and `--groups-file`, which `seal` does not take.

`show HASH` prints the sealed spec stored under `HASH`, byte for byte, after
recomputing the hash and refusing a file whose bytes do not hash to its name, are not
a valid spec, are not in canonical form, or are filed under a different head than the
one they were sealed at. `show HASH --chain` prints `{"spec_hash", "chain": [...]}`,
the hashes of that seal and every seal it supersedes, newest first.

A sealed spec can be larger than a caller reads from standard output in one piece.
`show HASH --out FILE` writes the stored bytes, unchanged, to a new file and prints
`{"result": "written", "path": FILE}`; an existing file is never replaced (exit 55).
`show HASH --field NAME [--field NAME]...` prints `{"spec_hash", NAME: ...}` with only the
named top-level fields of the spec, each in full (for example `--field acceptance_criteria`);
a name the spec does not have is a usage error (exit 1) that lists the fields it does have.
`--out` together with `--field` writes that object to the file. `--chain` cannot be combined
with `--out` or `--field` (exit 1). With none of the three flags the output is as before. The
file form is the one `new --out` uses.

### Artifact location, hash and PR-body copy

A sealed spec is `<specs root>/<head sha>/<spec hash>.json`. The file holds the
**canonical serialization** (keys sorted, no insignificant whitespace, ASCII), and its
name is the sha256 of exactly those bytes, so the name proves the content. Because
`head_sha` and `sealed_at` are part of the content, the hash is bound to the head the
spec was sealed at: the same draft sealed at another head is another hash.

The pull request body carries a copy: `pr_body_copy` in the `seal` output is one JSON
object holding `spec_hash`, `acceptance_criteria` and `scope`. It is what `loadout-spec
show HASH --field acceptance_criteria --field scope` prints, so a reader can compare the
body to that output. Put it in the body as a fenced block (the fence is outside the
copy) and state the hash beside it. The stored artifact, not the body copy, is the
record of the whole spec: a spec is not a committed file.

The specs root is, in order: the `CLAGENTIC_LOADOUT_SPECS_DIR` environment variable,
the user-level `specs.dir` setting, then `<user config root>/state/specs`. It is the
same store as the verdict records (`artifact_store`), so the rules are the same: files
are written atomically and are readable by every user on the host; a root the tool
creates is mode 0755 (single user); a head directory takes the permission bits of the
root it is created under, so a multi-user deployment pre-creates the root once with a
shared group (for example mode 2775); and a root inside the repository under review
(`--repo-path`, or the repository the working directory is in) is refused on write and
on read, because the pull request could write its own specification. A spawner that
filters the child environment must pass `CLAGENTIC_LOADOUT_SPECS_DIR` through, or give
every identity the same user config root.

### Immutability and the chain

No verb edits a sealed spec. `seal` refuses a document that already carries `head_sha`
or `sealed_at` (exit 53) and says how to change one: `new --supersedes HASH` writes a
draft that starts from the sealed spec (with the verb-sourced sections refreshed from
the profile and the authored ones kept) and names it in `supersedes`; edit that draft
and `seal` it. The new seal has a new hash, and `supersedes` makes the chain of seals
visible with `show --chain`. Only the role that authored a spec supersedes it: `new
--role` and a draft's own `role` must equal the superseded spec's, or the verb refuses
(exit 53); a superseded hash that is not in the store is refused (exit 50). The earlier
seals stay in the store, untouched.

The verb binds no caller and mints no credential. The `role` is the author's own
statement, kept in the sealed record, and the protection is against the verbs, not
against a process that can write the specs root as the same user (the limit the
verdict records store documents; the pre-checks sandbox is the control for it).

### Fold rounds

A review that blocks is answered by a fix round. The spec for that round records, before
the build, what was decided about each blocking finding, and the builder reads it with
`loadout-spec show HASH`:

1. `loadout-spec new --role ROLE --supersedes PREV --from-review ID [--from-review ID]...
   --out fold.json`. `PREV` is the spec the round builds on; each `ID` is the comment id of a
   posted review (the review records are keyed by it). Every open blocking finding of those
   records becomes an entry of `remedy.items`:
   `{id, rule, file, line, fingerprint, comment_id, reviewer_text, decision, sites}`.
   `reviewer_text` holds the reviewer's `defect_class` and `class_fix` as posted and unchecked,
   apart from the decision. `decision` is `null` and `sites` is `[]`. A finding repeated across
   the records is listed once.
2. Edit the draft: set each `decision` to `fix_shared` (fix the class once at the shared
   primitive), `fix_here` (fix this site only) or `decline`, and list the `sites` to change.
   Nothing fills a decision.
3. `loadout-spec seal --file fold.json --head PR_HEAD`: `PR_HEAD` is the head of the pull request
   under review, any branch head is accepted. Each entry that still has no decision is
   named on standard error and in `remedy_undecided` of the output; the seal still succeeds
   (exit 0).

`remedy` is replaced on every `new`: without `--from-review`, or when the records hold no
open blocking finding, it is empty and `note` says so. A comment id with no review record, or
one that is not valid, is a warning on standard error naming the id; the draft is still written.
`guidance` is the text the profile brief prints for a build role, from one definition
(`merge.guidance_section.builder_guidance`). `show HASH` prints the sealed spec, so the builder
sees the decisions and the guidance; `show HASH --chain` lists the build spec and each fold spec.

Both sections are optional in the schema, so a spec sealed before they existed still reads.
No reader of a sealed spec depends on the spec's `head_sha` being the repository's default
branch: `loadout-review run --spec-hash`, `post --spec-hash` and the merge's interface notice
read the criteria, scope, justification and dispositions only, and the store files a spec under
its own `head_sha`.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | usage error (including a role that is not a key, a head that is not a full sha, a hash that is not 64 hex digits) |
| 3 | the specs root cannot be used or read |
| 50 | no sealed spec has that hash |
| 51 | a stored file is not the spec its name says |
| 52 | the draft is not valid JSON or not a complete, valid spec |
| 53 | refused: the document is already sealed, or the supersession is another role's |
| 54 | the repo profile is invalid |
| 55 | a file or the repository could not be read or written |

### Review against a spec

`loadout-review post` takes two additional, optional flags. Without them the post is
exactly what it was: no existing flag, output field or exit code changes, and a
`spec_tag` key in a findings file is ignored.

```
loadout-review post ... --spec-hash HASH --spec-coverage FILE
```

The two go together (otherwise exit 1). With them:

- The spec is read from the specs store and verified against its hash; a spec that is
  absent, does not verify, or whose root is refused exits **33**.
- **Tags.** Every finding in the findings file must carry a `spec_tag` of exactly one
  of `in-spec`, `out-of-spec` or `fix-caused` (inside the spec's scope, outside it, or
  caused by a fix made during the build). A finding with none, a value outside the vocabulary, or several is refused
  (exit 32) before anything is posted. Each finding's bullet shows `spec tag: <tag>`.
- **Coverage.** `FILE` is a JSON array, one `{"criterion": "<id>", "status":
  "met"|"unmet"}` entry per acceptance criterion of the spec; it must name each
  criterion exactly once and no other (exit 32 otherwise).
- The tags, the coverage and the spec hash ride in the verdict fence as `spec_tags`,
  `spec_coverage` and `spec_hash` (all or none). They are evidence like `dropped`:
  they hold no finding open, clear none, and the merge gate does not read them. A
  fence that carries them is `fence_schema_version` **4**, a superset of version 3 (the
  three new properties are optional, and a reader that predates version 4 refuses such a
  fence, which is why the version moved).
- **Verdict records.** After the post is read back, the verb writes the usual
  `reviewer:<role>` record, now carrying `spec_hash`, and one more with the gate name
  `spec-coverage`: `spec_hash` set, `evidence_ref` `comment:<id>` of the posted
  comment, `exit` 0 only when every criterion is met and 1 otherwise. The per-criterion
  marks are the posted fence's `spec_coverage`, which the record points at. The merge
  verb does not require this record.

The output of a post that ran against a spec adds `spec_hash`, `spec_unmet_count` and,
when the record was written, `spec_coverage_record_id`.

## Docs-only review

A change that is documentation only can take a lighter review, with the reason stated,
recorded and open to rejection. Nothing here adds a guard or a deny: the required gates
are the ones every review has, and the only place the waiver is shown is the merge
output and attestation.

### Classification: `loadout-changeset classify`

```
loadout-changeset classify --base REV [--head REV] [--repo-path DIR]
```

Classification is deterministic and is one function of two inputs: the changed paths and
the docs allowlist in the repo profile **at the base commit** (never the working tree,
never the head). `loadout-review run`, `loadout-review post` and this verb all call that
one function. The allowlist is declared in the profile
([repo-profile.md](repo-profile.md#the-docs-allowlist-reviewdocs_only)):

```yaml
review:
  docs_only:
    paths: ["docs/**/*.md", "README.md"]   # globs whose files may be documentation
    depended_on: ["docs/README.md"]        # globs that are code although they look like docs
```

A path is documentation only when it matches `paths`, matches no `depended_on` glob and
falls in none of the built-in code classes: configuration and data files (`yaml`, `yml`,
`json`, `toml`, `ini`, `cfg`), CI and host workflow directories, hook files, scripts and
other source files, dotfiles, executable, symlink and submodule entries, and the loadout
configuration directory. Agent and instruction files are not named by the tool: a
repository lists the ones it has in `depended_on`. The change is `docs-only` only when it
touches at least one path and every path is documentation; everything else is `code`:
a path off the allowlist, a base with no profile, an invalid profile or no
`review.docs_only` (so nothing is docs-only by default), a rename (both the old and the new
name are classified), a diff header that cannot be read, and any change to the profile
itself, which both sits in the loadout configuration directory and is judged by the base's
list, so a change cannot widen the list it is classified by.

`classify` reads the base commit (`--base`, resolved to one commit) and the change since
its merge base with `--head` (default `HEAD`). It prints one JSON object: `result` and
`classification` (`docs-only` or `code`), `base` and `head` (full commits), `allowlist_source`
(`base_sha`, `path`, and `state`: `ok`, `absent` when the profile declares no allowlist,
`missing`, `invalid` or `unread`) and `files`, every path with its `class` and `reason`.
Both answers exit 0. Exit codes: `0` classified, `1` usage, `62` the repository, a
revision or the changed paths could not be read. It is local, read-only and binds no caller.

### Test:code ratio: `loadout-changeset ratio`

```
loadout-changeset ratio --base REV [--head REV] [--repo-path DIR]
```

States the net growth of tests against the net growth of code for the change from the
merge base of `--base` and `--head` (default `HEAD`), as advice. Each path is a test,
documentation or code: tests by the shared test-file rule (the built-in rule plus
`test.paths` from the profile at the merge base), documentation (`.md`, `.txt`, `.rst`,
anything under `docs/`) not counted. Line counts come from `git diff --numstat`; a rename
counts as the deletion of the old path and the addition of the new one, and a binary file
counts no lines. It prints one JSON object:

```
{"test": {"added": 300, "removed": 0, "net": 300},
 "code": {"added": 100, "removed": 0, "net": 100},
 "ratio": "3.0:1", "budget": 2, "over_budget": true, "line": "<one sentence>"}
```

`ratio` is `<n>:1` (net test over net code, when code grew), `unbounded` (tests grew, code
did not), `n/a` (neither grew) or `unavailable` (the counts could not be read; `test` and
`code` are then null and `reason` says why). `over_budget` is true only when the net test
growth is at least `test.ratio_floor_lines` (default 100) **and** exceeds `test.ratio_warn`
(default 2) times the net code growth, counting a code shrink as zero, so a consolidation
that removes more test lines than it adds is never over budget. A key that is not a positive
integer falls back to its default and a `warnings` entry names it. The verb never refuses and
exits 0 whatever the answer; `1` is a usage error.

The same object is advice elsewhere, never a gate:

- `loadout-push` (create path) prints its `line` to stderr as `push: Net test:code ratio ...`
  after the PR opens and adds the object to the result JSON as `ratio`. Push does not write
  the PR body; the builder puts the line there. Exit codes are unchanged.
- `loadout-review post` adds `ratio` to `guidance` in its result, computed from the host's
  compare between the PR base and the reviewed head. When the host compare cannot be read,
  `guidance.ratio` is null and `guidance.ratio_unavailable` gives the reason. The posted
  comment is unchanged.

`loadout-review run` records the same classification of the **whole pull request** in its
result (not in the findings file), under `changeset`: `classification`,
`allowlist_source`, `path_count`, up to twenty `code_paths` with the reason each is code,
`lighter_review_available` and a `note`. A delta run classifies the whole pull request, not
the slice since the last reviewed head. The earlier verdicts on the pull request are read
only when the change is docs-only.

Given `--spec-hash` (a sealed spec in the specs store, else exit 33), `run` also puts the
spec's `docs_only_justification` in front of the reviewer. When the classification is
`docs-only`, the lighter path is open (`lighter_review_available` is true) and the spec states
a justification, every chunk prompt of the run carries a `Docs-only justification` section: the
classification, the justification quoted verbatim, and an instruction to judge whether it
holds for the chunk's changes. A change classified as code, a pull request whose earlier
verdicts rejected a justification or could not be read, a spec with no justification and a run
given no spec carry no such section.

Given `--spec-hash`, `run` also quotes the spec's call sites that have no disposition (see
[The call sites section](#the-call-sites-section)): when there is at least one, every chunk prompt
carries a `Call sites with no disposition` section listing them, and the resume key binds it, so a
run with the section is never resumed from a run without it. With none, and with no `--spec-hash`,
the prompt and the resume key are unchanged. It adds no tool and no pass for the reviewer.

### The lighter path

The lighter path is opt-in and fails toward more review. It applies only when **all** of
these hold; otherwise the change gets the full review, however plainly it is documentation:

1. the classification is `docs-only` at the base;
2. the post names a sealed spec (`--spec-hash`, with `--spec-coverage`) whose
   `docs_only_justification` is non-empty. That text is the requesting agent's own statement
   of why less review is enough; it is audited, not trusted;
3. the reviewer does not reject the justification and no verdict on this pull request has.

On the lighter path the post is still a real reviewer verdict, and `loadout-merge` still
requires one for every required reviewer role. The findings it states are posted as
**advisory** (`blocking: false`) and never enter `findings_open`. `evaluated_findings` lists
every finding, advisory ones included, as it does for a full review; the poster and the
gate's re-evaluation both apply the same rule to that list when the fence's `docs_only`
object is an accepted, well-formed one, so the computed verdict cannot block on an advisory
finding. **A secret is the exception.** A finding is advisory only when its
stated `category` is something other than `secrets_exposure`; a finding with that category,
with none, or with one outside the vocabulary is judged exactly as in a full review, so a
possible secret still blocks. The scanner outcomes the deployment requires
(`review.evaluator.required_scanners`) are still required, so the secrets scan always runs,
and a missing or failed one still makes the verdict `DEGRADED`.

The fence and the verdict record carry a `docs_only` object:

| key | meaning |
| --- | --- |
| `classification` | `docs-only` or `code` |
| `allowlist_source` | `base_sha` and `path`: the base commit and the profile path the allowlist was read from |
| `justification` | the spec's text, verbatim |
| `spec_hash` | the sealed spec it came from |
| `accepted` | whether the reviewer accepted it |
| `rejection_reason` | why not (null when accepted) |

The object is present on a lighter-path post (`accepted: true`) and on a post that rejects
(`accepted: false`); a full review for any other reason records none. The post prints
`docs_only` (`lighter_review`, `note`) whenever the spec carries a justification.

**Rejecting.** `--reject-justification REASON` (one line, no fence syntax; needs a
`--spec-hash` spec that has a justification, else exit 1) makes the post a full-review
verdict for that head and records the rejection in the fence and the record. Every later
`run` and `post` on the same pull request reads the pull request's earlier verdict fences
(any author, any head): one rejection anywhere means full review for every later round,
whatever the spec says, and `run` reports the pull request as `code`. An earlier verdict
that cannot be read counts against the lighter path the same way.
`stage-inputs --reject-justification-file PATH` stages the same reason from a UTF-8 file (one
trailing newline removed), so the text never travels on a command line; `post` reads it from the
staged set and it cannot be combined with `--reject-justification`.

**The waiver line.** `loadout-merge` prints one line per reviewer fence that accepted a
justification, on stderr as `merge: WAIVER -- <reviewer>: docs-only review waiver accepted:
...` (also under `--report-only`), adds the lines to the merge-completion attestation as a
`Docs-only waivers` row, and puts each in its `verdict_evaluations` entry as
`docs_only_waiver`. The line names the reviewer, the classification, the allowlist source,
the spec and the justification (one line, cut to 300 characters; the fence has it whole).
It changes no gate. A rejected justification shows no waiver.

### Contract versions

This feature moves two published contracts. Both changes are additive, and readers accept
every earlier version.

| contract | before | now | what changed |
| --- | --- | --- | --- |
| verdict record (`verdict-record.schema.json`) | `schema_version` 1 | `schema_version` 2 | adds the optional `docs_only` object. A record that carries it is version 2; every other record is still written as version 1. The object is not allowed on a version 1 record |
| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 4 | 1 to 5 | adds the optional `docs_only` object at version 5, a superset of version 4 that adds nothing to the computed verdict. A fence without it keeps the version it had |
| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 5 | 1 to 6 | adds the optional `fingerprint` to each `findings_open` entry at version 6, a superset of version 5. A fence whose entries carry none keeps the version it had, and every earlier fence is still read; for those the gate resolves a block's fingerprint from the fence's `evaluated_findings` |
| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 6 | 1 to 7 | adds the optional `fingerprint` to each `cleared_claims` entry at version 7, a superset of version 6. It is stamped only on a fence whose clearance states a fingerprint (a `post --clear` of a finding that carried one); every other fence keeps the version it had, and every earlier fence is still read. A reader below version 7 refuses a fence that carries it, so every reader of a deployment (the installed loadout, which the post-merge install refreshes, and any consumer that validates the fence schema) must be at this release before a reviewer clears a fingerprinted finding. A consumer that does not validate the fence's version is unaffected |

| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 7 | 1 to 8 | adds the optional `defect_class` and `class_fix` to each `evaluated_findings` entry at version 8, a superset of version 7 that adds nothing to the computed verdict. It is stamped only on a fence whose findings state a class; every other fence keeps the version it had, and every earlier fence is still read. A reader below version 8 refuses a fence that carries them, so every reader of a deployment must be at this release before `defect_class` is switched on for a reviewer |
| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 8 | 1 to 9 | adds the optional `stability` block and, on each `evaluated_findings` entry, `passes_seen` and `passes_total` at version 9, a superset of version 8 that adds nothing to the computed verdict. It is stamped only on a fence of a review whose `review.profiles.<name>.passes` was above 1; every other fence keeps the version it had, and every earlier fence is still read. A reader below version 9 refuses a fence that carries them, so every reader of a deployment must be at this release before `passes` is raised above 1 for a reviewer. The accepted versions are defined once, as `FENCE_SCHEMA_VERSIONS` in `merge/fence_state.py`; the regex that scans a damaged fence is derived from it, and one test holds the schema's enum and the stamping chain to it |
| review record (`review-record.schema.json`) | `schema_version` 1 | 1 to 2 | adds the optional `passes_total` and `stability` at version 2, and `passes_seen` and `passes_total` on each `findings.evaluated` entry. Stamped only for a review of more than one pass; every other record stays version 1 |
| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 10 | 1 to 11 | adds the optional `withheld` object, counts and random ids, at version 11. It is stamped only on a fence of a post that withheld or settled a candidate; every other fence keeps the version it had. A reader below version 11 refuses a fence that carries it, so every reader of a deployment must be at this release before `withhold` is used. A fence that withholds one as open also states `findings_open`, empty if need be, so that such a reader treats it as holding state when it is not the newest one |
| review-result fence (`review-result.schema.json`) | `fence_schema_version` 1 to 11 | 1 to 12 | adds the optional `reviewer_added` mark on an `evaluated_findings` entry at version 12, a superset of version 11 that adds nothing to the computed verdict. It is stamped only on a fence with an added finding; every other fence keeps the version it had. A reader below version 12 refuses a fence that carries it, so every reader of a deployment must be at this release before `add` is used |
| review record (`review-record.schema.json`) | `schema_version` 1 to 2 | 1 to 3 | adds the optional `withheld` object, counts and ids, at version 3. Stamped only for a review that withheld or settled a candidate |

A reader that predates a version refuses a fence or record that carries it, which is why
the versions moved; an upgrade needs every reader of a deployment to be at this release
before a reviewer posts a docs-only verdict.

**Rolling back.** An installed release that predates this one refuses a fence at version 5 or
a record at version 2. Rolling back past this release therefore requires that no opt-in
docs-only post has been made, or that those pull requests get a fresh full-review post after
the rollback. A post without `--spec-hash` and a sealed justification still writes the
versions it always did.

A `docs_only` object that is not well formed in every field the waiver line reads (for
example a missing `allowlist_source`) is not an accepted waiver: that fence is treated as a
full review, with no waiver line and no lighter treatment of its findings, and does not stop
merge processing.

## Not yet landed

- `clagentic-loadout` (the bare top-level CLI, `clagentic_loadout.cli`) is
  still a stub — verb subcommand dispatch under one binary has not been
  wired up yet. Today each verb is its own console-script entry point.
- No installer, no packaged release, no version tag.

## Live-cast cut-over

Every verb above is **built and proven inside this package** (ported from
its pre-existing reference implementation, with its own test coverage).
Wiring a verb to a live, running agent cast — the step where a real
deployment's agents actually invoke these console scripts instead of their
pre-existing reference scripts — is tracked per verb.

`loadout-merge`: gate-chain parity is covered by synthetic tests in
`tests/test_merge_verb.py` (stale SHA, diff-scope, title, blocking verdict,
CI-status failing, pending, unreachable and empty-evidence cases) and
`tests/test_merge_verdict.py` and `tests/test_merge_fence_union.py` (every
same-role fence at the head must pass).
`.clagentic/loadout/config.yaml`'s `merge.post_merge_steps` is
already configured so a `loadout-merge --repo-path <this-checkout>` invocation
self-installs the merged build. The remaining step — pointing the live
merger role's dispatch at `loadout-merge` instead of its pre-existing
reference merge tool as the PRIMARY entrypoint — is agent-contract
configuration (which command the merger's own operating contract names, and
the `Bash` allowlist regex that admits it) that lives outside this package's
task boundary; see this repo's CLAUDE.md "Task boundary" section. That
config already allowlists `loadout-merge` additively; flipping it to
primary and retiring the reference tool from the merger role's dispatch is a
follow-up in the deployment's own agent-contract repo, evidence-gated per
the RETIRE discipline referenced above.

## Credentials

Every verb above resolves its git-host token through one seam:
`clagentic_loadout.transport.credential_provider.resolve_token(role,
provider)`. See the README's "Credential provider seam" section for the
standalone-vs-minted distinction between the Forgejo and GitHub paths, and
its "Per-platform provider selection" section for how a deployment points
each platform at its own provider via config. See
[docs/integration.md](integration.md) for the consumer-facing runtime
contract: exactly what a spawn environment must supply (env vars,
config-file tier, precedence, defaults) for these resolutions to succeed.

In production use (no `token_provider` injected — the CLI default), every
verb resolves the provider for the request's platform through
`clagentic_loadout.transport.provider_config.resolve_platform_provider`, the
single factory every verb's token resolution goes through:

- `git-host-api` is Forgejo-only, so it always resolves the Forgejo
  platform's configured provider.
- `review-post` and `merge` resolve the provider for the platform given via
  the (mandatory) `--platform` flag, at the same call site that already
  runs the platform guard before any credential is minted.
- `push` resolves the provider for the platform it has already determined
  (either `--platform` or git-remote auto-detection) before either of its
  token-resolution call sites (create-PR and update-PR).

`resolve_platform_provider` defaults to `StaticTokenProvider` per platform
(unchanged behavior) unless a deployment configures
`CLAGENTIC_LOADOUT_TOKEN_PROVIDER_FORGEJO` / `_GITHUB` (env) or the
`credentials:` section of the **user-level**
`~/.config/clagentic/loadout/config.yaml` (config file) to select `command`
— see the README for the full precedence rule and the `CommandTokenProvider`
command contract (argv shape, role substitution, fail-closed error
reporting). A repo-local `.clagentic/loadout/config.yaml` `credentials:`
section is never consulted for provider selection and is rejected with a
stderr warning when present.

### Optional repo context for repo-scoped minting

`resolve_token(role, provider, *, repo=None)` carries an OPTIONAL `repo`
("owner/repo") string end to end, for a repo-scoped minting provider — a
GitHub App installation-token mint, for example, is scoped to one specific
repo and cannot be minted correctly without knowing which:

- `push`, `review-post`, and `merge` each resolve `owner/repo` before they
  reach their own credential-resolution call site anyway (namespace guards,
  platform guards, the merge gate's authority/stale-SHA checks all need it
  too), and pass it straight through.
- `git-host-api` derives `owner/repo` from the request PATH via the same
  `_REPOS_PATH_RE` already used for its known-bad-owner check, passing
  `None` for a path that is not repo-scoped (e.g. `/api/v1/user`).
- `CommandTokenProvider` opts in via a `{repo}` argv placeholder (e.g.
  `mint --role {role} --repo {repo}`), substituted the same argv-token-only
  way `{role}` already is — never into a shell string. A configured command
  with **no** `{repo}` placeholder is byte-identical to before this
  feature, regardless of whether the calling verb has repo context. A
  command **with** `{repo}` but invoked with no repo context fails closed
  with a resolved-values error, never a literal unsubstituted `{repo}`
  string reaching the exec'd command.
- Backward compatibility: a pre-existing custom `TokenProvider`
  implementing the old `resolve_token(self, role)` signature keeps working
  unmodified — `resolve_token()` inspects the resolved provider's own
  signature (not a fragile try/except retry) to decide whether it can
  accept `repo` at all before ever passing it. See
  `transport.credential_provider`'s module docstring for the full trade-off
  this compatibility mechanism was chosen for.
- Argv-level option-injection guard: `CommandTokenProvider` validates both
  `role` and `repo` against a bare-token grammar (`role` —
  `^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`, mirroring `git_host_api`'s own
  `--caller` validation and `StaticTokenProvider`'s role grammar; `repo` —
  `^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$`) BEFORE
  substituting either into the configured argv. `shell=False` alone rules
  out shell-metacharacter injection, but a leading `-` is a normal argv
  byte a getopt/argparse-style minting CLI would parse as a flag — this is
  enforced at the provider itself (the seam), since not every verb's
  `--caller`/`--role` pre-validates its own input the way `git_host_api` does.

This is also the piece a "both platforms, one mint command" convergence
needs (see the README's per-platform provider selection rationale): once a
minting command can resolve a token for a specific `owner/repo`, pointing
both platforms' `credentials:` config at the same `{role}`/`{repo}`-templated
command is a config-only change, with no code change in `clagentic: loadout` required.

## Guard policy

`clagentic_loadout.guard` — a harness-agnostic policy library, not a
console verb: a Bash command classifier, a Write/Edit scope enforcer, a
credentials guard, a task-dispatch guard, and a git-operation guard, plus
single-source/dual-sink settings-fragment generation, consumed by a
caller's own PreToolUse-style hook and settings/allowlist generator. See
[docs/guard-policy.md](guard-policy.md) for the full policy contract: every
`guard.*` category, its API, its config shape.
