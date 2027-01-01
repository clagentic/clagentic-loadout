"""push.git_hermeticity — neutralize ambient git credential machinery for
every credentialed git subprocess this package spawns (lr-a868d2).

THE DEFECT THIS CLOSES: `push.git_push._credentialed_git_env` (the shared
environment-construction primitive both `git_push_with_token` and
`git_fetch_with_token` build their subprocess call on) previously performed
HOME ISOLATION ONLY — an empty per-call HOME directory, removing
~/.netrc / ~/.git-credentials / ~/.gitconfig as ambient credential sources
for that subprocess. HOME isolation does not reach two other scopes git
reads on every invocation:
  - SYSTEM scope (/etc/gitconfig, or wherever `git config --system` resolves
    to on the host) — entirely outside HOME, unaffected by isolating it.
  - REPO-LOCAL scope (the target repo's own `.git/config`) — read
    unconditionally by git regardless of HOME or any other environment
    variable; there is no way to disable reading it (see
    `check_repo_local_config_hazards` below).
A `credential.helper` configured at either scope can still win inside a
supposedly-isolated push, because HOME isolation never touched either
scope's discoverability.

THE OPERATOR CONSTRAINT THIS DESIGN IS BUILT AGAINST: workspace credentials
may ALWAYS exist, and their shape differs across environments — a fix
assuming the host is clean, or that ambient credentials have been removed by
some other means, addresses one machine, not the product. This module
neutralizes the ambient surface unconditionally, on every credentialed call,
regardless of what the host happens to have configured.

WHY `-c credential.helper=""` ALONE DOES NOT WORK (the mistake this module
corrects — an empty `-c` override was initially assumed sufficient and is
not): per git-config(1), `-c foo.bar=` (an empty value) sets a *single*
command-scope override to the empty string / boolean false. `credential.helper`
is MULTI-VALUED — git consults every configured helper, at every scope, in
order, until one supplies credentials — and a single empty command-scope
entry does not clear or shadow helpers already configured at global or
system scope. The env-var recipe below is required BECAUSE an inline `-c`
override cannot deliver the guarantee alone.

THE RECIPE (all parts required, none sufficient alone):
  - GIT_CONFIG_GLOBAL=/dev/null — makes git treat "no global config" as
    authoritative rather than reading the real user config file.
  - GIT_CONFIG_SYSTEM=/dev/null — same, for system scope.
  - GIT_CONFIG_NOSYSTEM=1 — belt-and-braces: even if GIT_CONFIG_SYSTEM were
    somehow not honored by a given git build, this independently tells git
    to skip system config entirely.
  - GIT_TERMINAL_PROMPT=0 — already set by `_credentialed_git_env`; kept
    here in the neutralization list because it is part of the same "no
    ambient interactive-credential surface" posture (a helper that would
    otherwise prompt on a terminal must not get the chance to).
  - GIT_ASKPASS / SSH_ASKPASS / GIT_SSH removed from the subprocess
    environment entirely — NOT emptied, REMOVED, so no ambient askpass
    program or SSH wrapper the real environment happens to export can be
    consulted. `_credentialed_git_env` re-sets GIT_ASKPASS to its OWN
    generated script immediately after calling this function — this
    function's job is to strip whatever the AMBIENT environment supplied
    first, never to interfere with loadout's own subsequent, deliberate
    GIT_ASKPASS assignment.
  - GIT_CONFIG_COUNT / GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n> stripped —
    git 2.30+ reads these as a config-injection channel purely via
    environment variables; an ambient environment carrying a stray
    GIT_CONFIG_COUNT from an unrelated tool (a CI runner, a wrapper script)
    could otherwise inject a config entry (including a credential.helper)
    that neither GIT_CONFIG_GLOBAL/SYSTEM nor GIT_CONFIG_NOSYSTEM touch,
    since this is a distinct, additive config source at a higher
    precedence than any file-based scope.
  - GIT_CONFIG and GIT_CONFIG_PARAMETERS removed: the first names the file
    `git config` reads instead of the usual ones, the second carries the
    `-c` entries of a parent git command.
  - HOME at an empty per-call directory, `<temp>/home` — set by
    `isolated_git_env`, which the config check, the destination guard and the
    credentialed call all take their environment from, so a `~/` path means
    the same place in each. XDG_CONFIG_HOME is at that empty HOME for the
    check and the guard; the credentialed call keeps the caller's.

NOT IN THIS RECIPE, AND WHY: `-c credential.helper=""` is layered on TOP of
this env-level neutralization by `_credentialed_git_env` itself (as a
command-scope override) — see that function's own docstring. It is not
sufficient alone (see above) but is still worth keeping as defense-in-depth
once the env-level neutralization already makes it redundant for the
multi-valued-list problem specifically.

REPO-LOCAL CONFIG CANNOT BE SUPPRESSED — THIS IS A DESIGN CONSTRAINT, NOT A
GAP LEFT UNADDRESSED: `.git/config` is read unconditionally; no environment
variable disables it (unlike global/system scope, which GIT_CONFIG_GLOBAL/
SYSTEM/NOSYSTEM above can redirect to /dev/null). Four specific repo-local
hazards cannot be neutralized by environment isolation alone:
  - `credential.helper` at repo-local scope (also multi-valued).
  - `http.<url>.extraheader` — exactly where CI runners (GitHub Actions,
    GitLab) write a token into repo-local config; leaks into stderr on a
    401/403 if not caught upstream of the redaction choke point. The form
    without an address, `http.extraheader`, goes to every host and is the
    same hazard.
  - `includeIf.gitdir` / `includeIf.onbranch` / `includeIf.hasconfig`
    (git 2.13+) — can load arbitrary config from anywhere on the
    filesystem, making repo-local config a channel for indirection to a
    config file that is not itself under `.git/`.
  - `url.<base>.insteadOf` / `url.<base>.pushInsteadOf` (pre-merge security
    review finding, repo-local-hazard-coverage-gap): a URL rewrite rule that
    silently REDIRECTS a push to a different host than the one the caller
    resolved and believes it is pushing to. This is a credential-EXPOSURE
    hazard even though the directive carries no secret value itself: the
    minted token this package presents via GIT_ASKPASS is presented to
    WHATEVER HOST THE PUSH ACTUALLY REACHES, and an `insteadOf`/
    `pushInsteadOf` rule can make that host an attacker-chosen one while
    every other signal (the resolved remote name, the printed refspec)
    still shows the caller's originally intended target. Ruling this out of
    scope as "not a credential source" is too narrow a reading: the hazard
    this module exists to close is credential EXPOSURE, and redirection is
    a delivery-target vector for exactly that, not a different category of
    concern. `pushInsteadOf` is the more directly relevant of the two here
    (it rewrites only the push destination); `insteadOf` is matched too
    since it is a strict superset (rewrites push AND fetch) and therefore
    at least as broad a hazard.
`check_repo_local_config_hazards` below lists the config of every scope a
credentialed call reads from the checkout (`git config --list` in the
neutralized environment: `.git/config`, the files it includes and the
worktree's own config; the "resolved value observed," not a guess, per
CLAUDE.md hard rule 4) for these four hazard classes BEFORE any credentialed
git subprocess runs, and this package's credentialed callers
(`push.git_push.git_push_with_token` / `git_fetch_with_token`) FAIL CLOSED
when any hazard is found, or when the config cannot be read — see
`RepoLocalConfigHazardError`. A caller that needs a legitimate
`http.extraheader` or `http.<url>.extraheader` in the checkout (e.g. a CI
runner's own token injection, wholly unrelated to this package's minted-token
path) must not route that repo through this package's credentialed push at all; there is no
bypass flag, because the operator constraint this module is built against —
ambient credentials may always exist, and must never be allowed to silently
win — applies exactly as much to a hazard a caller insists is benign as to one
it does not recognize.

MINIMUM GIT VERSION: 2.20, required for git's own "protected configuration"
guarantee — that a command-line `-c` override takes precedence over
repo-local config for security-sensitive keys including `credential.helper`.
`GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM` exist from git 2.32 on;
`GIT_TERMINAL_PROMPT` in 2.3+; `includeIf` (the hazard this module scans
for) in 2.13+ — 2.20 is the enforced floor. `check_git_version` reports the
RESOLVED version string this host's `git` actually returned (CLAUDE.md hard
rule 4) — never a stale assumption about what version might be installed.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path

#: Per-command configuration under which a git command runs no hook file and no
#: fsmonitor helper, whatever any config file says. It does not stop the hooks a
#: config defines, which git runs from 2.54 on.
NO_EXECUTION_CONFIG = (
    "-c",
    f"core.hooksPath={os.devnull}",
    "-c",
    "core.fsmonitor=false",
)

#: Minimum git version this package requires for its hermeticity guarantee
#: to hold (see module docstring, MINIMUM GIT VERSION).
MIN_GIT_VERSION: tuple[int, int] = (2, 20)

#: Env vars carrying an ambient askpass/SSH-wrapper program this module
#: strips before a caller lays its own deliberate GIT_ASKPASS on top (see
#: module docstring). GIT_SSH_COMMAND is included alongside GIT_SSH: either
#: can name an ambient SSH wrapper/agent-forwarding configuration this
#: package's HTTP(S)-token push path has no use for and must not inherit.
_AMBIENT_ASKPASS_AND_SSH_ENV_VARS = (
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
)

#: Variables that give `git config` another file or further entries to read.
CONFIG_ENV_NAMES = ("GIT_CONFIG", "GIT_CONFIG_PARAMETERS")

_UNREADABLE_CONFIG = (
    "git could not read the checkout's config. Check .git/config, the files it includes "
    "and the worktree's own config, and that each can be read. This step sent nothing."
)

#: git 2.30+ config-injection-via-environment channel (see module docstring)
#: — GIT_CONFIG_COUNT plus every GIT_CONFIG_KEY_<n>/GIT_CONFIG_VALUE_<n> pair
#: it declares. Stripped unconditionally: this package never uses this
#: mechanism itself, so any occurrence in the ambient environment is by
#: definition something OTHER than this package injected.
_GIT_CONFIG_INJECTION_RE = re.compile(r"^GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+)$")

#: `http.<url>.extraheader` is a hazard shape whose key is not a fixed
#: prefix -- the URL segment varies per remote. Matched as "starts with
#: http., ends with .extraheader", case-insensitively (git config keys are
#: case-insensitive for the section/variable name). The form without an
#: address is one fixed key, compared as such in `_hazard_category`.
_HTTP_EXTRAHEADER_RE = re.compile(r"^http\..*\.extraheader$", re.IGNORECASE)

#: `url.<base>.insteadOf` / `url.<base>.pushInsteadOf` (pre-merge security
#: review finding, repo-local-hazard-coverage-gap): a repo-local URL rewrite
#: rule that silently REDIRECTS a push to an attacker-chosen host, which
#: then harvests the minted credential this package's GIT_ASKPASS presents
#: to it -- the directive itself carries no secret, but the REDIRECTION is
#: a credential-exposure vector in its own right (the "not a credential
#: source, therefore out of scope" framing is too narrow: it is a
#: *delivery-target* hazard, not a *credential-value* hazard, and this
#: module's fail-closed posture treats either as unsuppressable-by-
#: environment and therefore in scope). `pushInsteadOf` is the more
#: directly relevant of the two here -- it rewrites ONLY the push
#: destination, exactly the operation this package's minted token is
#: presented against; `insteadOf` is also matched because it rewrites BOTH
#: push and fetch and is therefore at least as broad a hazard. Matched the
#: same way as `_HTTP_EXTRAHEADER_RE` -- "starts with url., ends with
#: .insteadof or .pushinsteadof", case-insensitively; the base-URL segment
#: in between varies per rule.
_URL_INSTEADOF_RE = re.compile(r"^url\..*\.(insteadof|pushinsteadof)$", re.IGNORECASE)


class GitVersionTooOldError(Exception):
    """Raised when the resolved `git --version` is below MIN_GIT_VERSION.

    Message reports the RESOLVED version string this host's git actually
    printed (CLAUDE.md hard rule 4) -- never a stale guess about what might
    be installed.
    """


class RepoLocalConfigHazardError(Exception):
    """Raised when the config the checkout pulls in cannot be read, or carries
    one of the four unsuppressable hermeticity hazards (see module docstring):
    a repo-local `credential.*` entry, an `http.extraheader` or
    `http.<url>.extraheader` entry, an `includeIf.*` directive, or a
    `url.<base>.insteadOf`/`url.<base>.pushInsteadOf` redirect rule. Fail-closed by design -- see
    module docstring for why there is no override flag."""


def _parse_git_version(version_output: str) -> tuple[int, int, int] | None:
    """Parse `git --version`'s stdout into a (major, minor, patch) tuple.

    Returns None if the output does not match git's own documented
    "git version X.Y.Z" shape (e.g. a corrupted PATH pointing at a
    non-git binary) -- callers treat an unparseable version as a hard
    failure, never silently proceed as if the check passed.
    """
    match = re.search(r"git version (\d+)\.(\d+)(?:\.(\d+))?", version_output)
    if not match:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch) if patch is not None else 0)


def check_git_version(*, git_cwd: Path | None = None) -> tuple[int, int, int]:
    """Verify the `git` binary on PATH meets MIN_GIT_VERSION.

    Runs `git --version` (no repository state touched, no network call) and
    parses the RESOLVED version this host actually reports. Raises
    GitVersionTooOldError naming that resolved version (never a guess) when
    it is below MIN_GIT_VERSION, or when the output could not be parsed at
    all (a version this function cannot confirm is safe is never treated as
    passing).

    Returns the resolved (major, minor, patch) tuple on success, so a caller
    that wants to log/report it does not need to re-invoke `git --version`
    itself.
    """
    result = subprocess.run(
        ["git", "--version"],
        capture_output=True,
        text=True,
        cwd=str(git_cwd) if git_cwd is not None else None,
    )
    resolved = _parse_git_version(result.stdout)
    if resolved is None:
        raise GitVersionTooOldError(
            f"could not parse a git version from `git --version` output "
            f"(resolved stdout: {result.stdout.strip()!r}, exit "
            f"{result.returncode}) -- refusing to proceed with a version "
            f"this check cannot confirm meets the minimum "
            f"{'.'.join(str(p) for p in MIN_GIT_VERSION)} this package's "
            f"hermeticity guarantee requires (protected-configuration scopes "
            f"ensuring a command-line -c override takes precedence over "
            f"repo-local config for security-sensitive keys)."
        )
    if resolved[:2] < MIN_GIT_VERSION:
        raise GitVersionTooOldError(
            f"resolved git version {'.'.join(str(p) for p in resolved)} is "
            f"below the minimum {'.'.join(str(p) for p in MIN_GIT_VERSION)} "
            f"this package's hermeticity guarantee requires (protected-"
            f"configuration scopes ensuring a command-line -c override "
            f"takes precedence over repo-local config for security-"
            f"sensitive keys, including credential.helper). Upgrade git on "
            f"this host before retrying."
        )
    return resolved


def without_config_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of *env* without the variables that give git another config file
    or further entries: CONFIG_ENV_NAMES and the GIT_CONFIG_COUNT family."""
    return {
        name: value
        for name, value in env.items()
        if name not in CONFIG_ENV_NAMES and not _GIT_CONFIG_INJECTION_RE.match(name)
    }


def neutralize_ambient_git_env(env: dict[str, str]) -> dict[str, str]:
    """Return a COPY of *env* with the ambient credential-machinery surface
    neutralized (module docstring, THE RECIPE) -- global/system config
    scope redirected to /dev/null, system config reading independently
    disabled, any ambient askpass/SSH-wrapper env vars removed, and any
    git-config-injection-via-environment channel stripped.

    Does NOT touch HOME (`isolated_git_env` sets it) and does NOT set
    GIT_ASKPASS to anything -- the caller sets its OWN GIT_ASKPASS (pointing at
    loadout's generated token-reading script) immediately after calling this
    function; this function's job is only to strip whatever ambient value was
    present first, so loadout's own subsequent assignment is never shadowed or
    raced by an environment key this function left behind.
    """
    neutralized = without_config_env(env)
    neutralized["GIT_CONFIG_GLOBAL"] = "/dev/null"
    neutralized["GIT_CONFIG_SYSTEM"] = "/dev/null"
    neutralized["GIT_CONFIG_NOSYSTEM"] = "1"
    neutralized["GIT_TERMINAL_PROMPT"] = "0"
    for key in _AMBIENT_ASKPASS_AND_SSH_ENV_VARS:
        neutralized.pop(key, None)
    return neutralized


@contextlib.contextmanager
def isolated_git_env(
    temp_parent: str | None = None, *, keep_xdg_config_home: bool = False
) -> Iterator[dict[str, str]]:
    """The neutralized environment with HOME at an empty directory, `home` in a
    new directory under *temp_parent* (None: the temporary directory), removed
    on exit. A caller that passes the same *temp_parent* gets a HOME at the same
    depth, so a path relative to `~` leads to the same file. XDG_CONFIG_HOME is
    at that HOME too, unless *keep_xdg_config_home* leaves the caller's."""
    directory = tempfile.mkdtemp(prefix="loadout_env_", dir=temp_parent)
    try:
        env = neutralize_ambient_git_env(os.environ.copy())
        env["HOME"] = os.path.join(directory, "home")
        os.mkdir(env["HOME"])
        # The one difference between callers: XDG_CONFIG_HOME leads only to the
        # user's own config, never to something the checkout brings.
        if not keep_xdg_config_home:
            env["XDG_CONFIG_HOME"] = env["HOME"]
        yield env
    finally:
        # A pre-push hook can leave files in HOME that do not all come away.
        shutil.rmtree(directory, ignore_errors=True)


def check_repo_local_config_hazards(
    git_cwd: Path | None = None,
    *,
    temp_parent: str | None = None,
    places: list[str] | None = None,
) -> tuple[str, ...]:
    """Inspect the config the checkout pulls in -- `.git/config`, the files it
    includes and the worktree's own config -- for the unsuppressable
    hermeticity hazards (module docstring). The user's and the system's config
    are not read, as a credentialed call does not read them
    (`isolated_git_env`).

    Returns a tuple of hazard CATEGORY labels (`credential.*`,
    `http.extraheader`, `http.*.extraheader`, `includeIf.*`, `url.*.insteadOf`,
    `url.*.pushInsteadOf`) -- never the key and never the VALUE: either can
    carry a credential. *places*, when given, gets "<category> in <file>" for
    each, the file as git names it.

    Raises RepoLocalConfigHazardError when git cannot read the config. A
    directory that is no repository, a missing config file and a missing
    included file are not failures to git, and nothing is found there.

    (Listed with `-z` so a key containing `=` is read whole.)

    Callers (push.git_push's `_hermeticity_preflight`) decide the fail-closed
    policy for what is found.
    """
    with isolated_git_env(temp_parent) as env:
        result = subprocess.run(
            ["git", "config", "--list", "-z", "--show-origin"],
            capture_output=True,
            env=env,
            cwd=str(git_cwd) if git_cwd is not None else None,
        )
    if result.returncode != 0:
        raise RepoLocalConfigHazardError(_UNREADABLE_CONFIG)
    hazards: list[str] = []
    # -z: NUL-terminated pairs of origin and `key\nvalue`. The plain listing joins
    # key and value with `=`, which a key may itself contain (a URL query string),
    # so splitting on it would cut such a key short and miss the hazard.
    # Bytes, not text mode, which would turn a carriage return in a key into a
    # line end.
    fields = os.fsdecode(result.stdout).split("\0")
    for origin, entry in zip(fields[::2], fields[1::2]):
        category = _hazard_category(entry.split("\n", 1)[0].strip().lower())
        if category is not None:
            hazards.append(category)
            if places is not None:
                places.append(f"{category} in {origin.removeprefix('file:')!r}")
    return tuple(hazards)


def _hazard_category(key: str) -> str | None:
    """The fixed category label for a lower-cased config *key*, or None when
    the key is not a hazard. The label is a constant: the key's URL or
    condition segment can carry a credential and is never returned."""
    if key.startswith("credential."):
        return "credential.*"
    if key.startswith("includeif."):
        return "includeIf.*"
    if key == "http.extraheader":
        return "http.extraheader"
    if _HTTP_EXTRAHEADER_RE.match(key):
        return "http.*.extraheader"
    if _URL_INSTEADOF_RE.match(key):
        return "url.*.pushInsteadOf" if key.endswith(".pushinsteadof") else "url.*.insteadOf"
    return None


__all__ = [
    "CONFIG_ENV_NAMES",
    "MIN_GIT_VERSION",
    "NO_EXECUTION_CONFIG",
    "GitVersionTooOldError",
    "RepoLocalConfigHazardError",
    "check_git_version",
    "check_repo_local_config_hazards",
    "isolated_git_env",
    "neutralize_ambient_git_env",
    "without_config_env",
]
