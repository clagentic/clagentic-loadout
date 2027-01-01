# Push hermeticity guarantee

Back to [README.md](README.md).

This documents `loadout-push`'s (`clagentic_loadout.push.git_push` +
`clagentic_loadout.push.git_hermeticity`) **hermeticity guarantee**: what ambient git
credential machinery a credentialed push/fetch subprocess ignores, what it cannot suppress
and validates instead, the minimum git version this requires, and why the guarantee is
built to hold in any deployment environment rather than depending on the host having been
cleaned of ambient credentials.

## The operator constraint this guarantee is built against

A deployment host's ambient git configuration **may always carry a credential** — a global
`credential.helper`, a `~/.netrc` entry, an SSH identity, or (on some hosts) a system-scope
`credential.helper` in `/etc/gitconfig` — and that configuration's shape differs across
environments. A fix that assumes the host has been cleaned of such credentials addresses one
machine, not the product: `loadout-push` must ignore ambient credential machinery
**unconditionally**, on every credentialed call, regardless of what a given deployment host
happens to have configured. There is no environment in which this guarantee is allowed to
depend on the absence of an ambient credential.

## What is neutralized, and how

Every credentialed git subprocess this package spawns (`git_push_with_token` and
`git_fetch_with_token`, both built on the shared `_credentialed_git_env` envelope) runs
under the following. One function makes that environment, for these calls and for the checks
that run before them (the checkout config check and the destination guard):

| Mechanism | Neutralized by |
|---|---|
| `~/.netrc`, `~/.git-credentials`, `~/.gitconfig` (global scope) | `HOME` isolated to an empty, per-call directory, at the same depth for the call and for the checks before it, so a `~/` path in a config leads to the same place in each |
| `$XDG_CONFIG_HOME/git/config` — git's documented fallback global-config location, consulted when `~/.gitconfig` does not exist (which is exactly this package's own isolated-HOME posture) | `GIT_CONFIG_GLOBAL=/dev/null` — verified empirically to suppress this path too, not merely the `~/.gitconfig` one; see "Testing this guarantee" below. Git has this variable from 2.32 on: see "Minimum git version". The checks before the call have `XDG_CONFIG_HOME` at an empty directory; the call keeps the caller's value |
| System-scope `credential.helper` (`/etc/gitconfig`, or wherever `git config --system` resolves to) | `GIT_CONFIG_SYSTEM=/dev/null` **and** `GIT_CONFIG_NOSYSTEM=1` (belt-and-braces: either alone should suffice on a conforming git; both are set) |
| Global-scope config as an environment override | `GIT_CONFIG_GLOBAL=/dev/null` |
| An ambient `GIT_ASKPASS` / `SSH_ASKPASS` / `GIT_SSH` / `GIT_SSH_COMMAND` the real environment happens to export | Removed from the subprocess environment entirely, **before** this package sets its own `GIT_ASKPASS` (pointing at its generated token-reading script) |
| `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_<n>` / `GIT_CONFIG_VALUE_<n>` (git 2.30+ config-injection-via-environment) | Stripped unconditionally — this package never uses this mechanism itself |
| `GIT_CONFIG` (the file `git config` reads instead of the usual ones) and `GIT_CONFIG_PARAMETERS` (the `-c` entries of a parent git command) | Removed from the subprocess environment and from that of the checks before the call. The tracking-remote lookup drops them too, and the `GIT_CONFIG_COUNT` family above; it reads the user's own config as before |
| Interactive credential prompting | `GIT_TERMINAL_PROMPT=0` |
| A command-scope `credential.helper` override, as defense-in-depth on top of the above | `-c credential.helper=""` prepended to the subprocess argv |

**Why `-c credential.helper=""` alone is not enough:** per `git-config(1)`, an empty `-c`
value sets a single command-scope override to the empty string (false, in boolean context).
`credential.helper` is **multi-valued** — git consults every configured helper, at every
scope, in order, until one supplies credentials — and a single empty command-scope entry
does not clear or shadow helpers already configured at global or system scope. The
environment-variable recipe above is required *because* the `-c` override cannot deliver the
guarantee by itself; the `-c` override is kept anyway as an additional, independent layer.

## What cannot be suppressed, and what happens instead

**The checkout's config is always read.** Unlike global or system scope, there is no
environment variable that disables reading a repository's own `.git/config`, the files it
includes, or the worktree's own config -- command-line `-c` can override a single-valued key
there, but the files themselves cannot be switched off. Four specific hazards in them cannot
be neutralized by environment isolation at all:

- A repo-local `credential.helper` entry (also multi-valued).
- `http.extraheader` and `http.<url>.extraheader` — exactly where a CI runner (GitHub
  Actions, GitLab, etc.) commonly writes a token into repo-local config. The form without an
  address is sent to every host.
- `includeIf.gitdir` / `includeIf.onbranch` / `includeIf.hasconfig` (git 2.13+) — can load
  arbitrary config from anywhere on the filesystem, making repo-local config a channel for
  indirection to a file that is not itself under `.git/`.
- `url.<base>.insteadOf` / `url.<base>.pushInsteadOf` — a URL rewrite rule that can silently
  **redirect** a push to a different host than the one the caller resolved and believes it is
  pushing to. This directive carries no secret value itself, but it is a
  credential-**exposure** hazard rather than a credential-**value** hazard: the minted token
  this package presents via `GIT_ASKPASS` is presented to whatever host the push actually
  reaches, and a redirect rule can make that an attacker-chosen host while every other visible
  signal (the resolved remote name, the printed refspec) still shows the caller's originally
  intended target. `pushInsteadOf` is the more directly relevant of the two (it rewrites only
  the push destination); `insteadOf` is matched too since it is a strict superset (rewrites
  push and fetch) and is therefore at least as broad a hazard.

**Before either `git_push_with_token` or `git_fetch_with_token` spawns any subprocess**,
`clagentic_loadout.push.git_hermeticity.check_repo_local_config_hazards` lists the config the
checkout pulls in (`git config --list`, with the user's and the system's config switched off)
for these four hazard classes. **This check fails closed, with no override flag**: if any
hazard is found, the call raises `RepoLocalConfigHazardError` naming its class and the file it
stands in (never the key or the value) before git is given the credential or talks to the
remote. A config that git cannot read or parse is refused too. An entry of these classes
in the user's own or the system's config is not refused: a credentialed call does not read
them (with a git older than 2.32, see "Minimum git version"). A deployment that has a
legitimate reason for `http.extraheader`, `http.<url>.extraheader` or
`url.*.insteadOf`/`pushInsteadOf` in the checkout (e.g. a CI runner's own unrelated token
injection or URL-rewrite convenience) must not route that repository through this package's
credentialed push at all -- there is deliberately no bypass, because the "ambient credentials
may always exist and must never silently win" constraint applies exactly as much to a hazard a
caller insists is benign as to one it does not recognize.

A job whose checkout step writes its credential into the checkout's config has to tell that
step not to keep it there (with `actions/checkout`: `persist-credentials: false`).

**Upgrade note:** an entry of the refused kinds in an included file or in a worktree's config
is refused like one in `.git/config`. `http.extraheader` without an address is refused like
`http.<url>.extraheader`: a push, fetch or read-back from a checkout that holds either form
now stops. To go on, remove the entry from the file the refusal names
(`git config --file <file> --unset-all http.extraheader`, or the `http.<url>.` form), or have
the tool that writes it not keep it in the checkout.

## Minimum git version

`clagentic_loadout.push.git_hermeticity.check_git_version` enforces **git 2.20** as the
floor, run before any credentialed call. 2.20 is git's own introduction of protected
configuration scopes — the guarantee that a command-line `-c` override takes precedence over
repo-local config for security-sensitive keys, including `credential.helper`. (For reference:
`GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM` exist from 2.32 on, `GIT_TERMINAL_PROMPT` from 2.3,
`includeIf` — the hazard this package scans for — from 2.13.) A version below this, or a `git --version`
output this check cannot parse at all, raises `GitVersionTooOldError` **naming the resolved
version this host's git actually reported** — never a stale assumption about what might be
installed (this repo's own CLAUDE.md hard rule 4: report resolved facts, not guesses).

The user's own config is switched off by `GIT_CONFIG_GLOBAL`, which git has from 2.32 on. With
an older git the empty `HOME` still hides `~/.gitconfig`, `~/.netrc` and `~/.git-credentials`,
but git reads a config at `$XDG_CONFIG_HOME/git/config` when that variable is set, and the
checks before the call do not look at that file.

## Token delivery is unchanged, and deliberately so

This guarantee does not change how the minted token itself reaches git: `GIT_ASKPASS`
pointed at a generated script that reads the token from a mode-`0600` temporary file remains
the sole credential-delivery mechanism. This is the correct tier and is preserved verbatim:

- An authenticated URL (`https://user:token@host`) is the **worst** option — it leaks into
  process argv (visible via `ps`, `/proc/<pid>/cmdline`), `git remote -v`, and shell history.
  This package never constructs one.
- `http.<url>.extraheader` is better (not in argv, not in `git remote -v`) but **still leaks
  into stderr on a 401/403** — one more reason the redaction guarantee documented in
  [push-failure-reporting.md](push-failure-reporting.md) is mandatory, not optional, given
  this package's own `GIT_TRACE` passthrough (reachable via `loadout-push --verbose`/
  `--trace`, or the `CLAGENTIC_LOADOUT_PUSH_GIT_TRACE` env var it keeps working as a compat
  alias for) deliberately widens what stderr an operator can see. `--dry-run` widens it
  further still (a read-only `git push --dry-run` through this SAME hermetic envelope,
  transcript printed to stderr, with pre-push hook output withheld and each remote location
  replaced in git's own and `remote: ` lines) — see
  [verbs.md](verbs.md#loadout-push--bot-attributed-commit-push--pr-openupdate) for both
  flags.
- `GIT_ASKPASS` reading from a private temp file is the tier this package uses: no argv
  exposure, no `git remote -v` exposure, no stderr exposure under ordinary operation.

## Which logins the script answers

The script answers a prompt only when it names an approved address, and gives a
proxy without a password an empty one so that git does not ask for it. The rules,
and what a failure says, are in
[integration.md](integration.md#token-destination-push).

## Testing this guarantee

`tests/test_push_git_hermeticity.py` plants a genuinely hostile ambient mechanism — a
system-scope `credential.helper` supplying a sentinel credential, a `credential.helper`
planted at `$XDG_CONFIG_HOME/git/config` (git's own fallback global-config location), a
repo-local `credential.helper`/`http.*.extraheader` carrying a sentinel token, a repo-local
`url.*.pushInsteadOf` redirect rule naming a sentinel attacker host, a `~/.netrc` with a
sentinel login/password, and an ambient `GIT_SSH`/`GIT_SSH_COMMAND` naming a wrapper that
writes a sentinel file if ever invoked — and asserts the sentinel is never consulted,
never sent, and never appears in any raised message, which names the hazard by the kind of
entry and the file it stands in. Each assertion in that suite was verified, during this guarantee's own development,
to actually **fail** when the corresponding neutralization or hazard-check code is disabled
— proving the tests exercise the fix itself and are not vacuously true regardless of it (a
hazard this suite's own module docstring calls out explicitly, since an assertion that would
pass either way is worse than no test at all). Two of these assertions (the system-scope and
`XDG_CONFIG_HOME` cases) required disabling **both** the environment-level neutralization
*and* the `-c credential.helper=` argv override to prove non-vacuity — disabling either layer
alone left the other still closing the gap, which is itself confirmation that both layers of
defense-in-depth are load-bearing rather than one making the other redundant. There is no
published, widely-used standard hermetic-git-push test harness this suite follows; the
pattern (synthetic ambient config, a sentinel side effect proving consultation, a real local
HTTP stub server for the credential-resolution paths that only fire over HTTP(S)) is
well-grounded in real git/libcurl semantics but is novel as a suite, and this document does
not claim otherwise.
