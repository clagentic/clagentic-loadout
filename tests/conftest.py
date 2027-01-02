"""tests/conftest.py — shared pytest fixtures.

Session-wide test infrastructure only; no product-code behavior lives here
(CLAUDE.md code-craft rule 5: never modify an existing test to make it
pass). This file exists so PRE-EXISTING tests that predate lr-82c385's
`--caller`/attested-invoker binding, and are about an entirely orthogonal
concern (verify-comment, body-env, verdict-block composition, credential/
authority role resolution, etc.), do not each individually have to learn
about a feature they were never written to exercise.

PEACHES finding (PR #97 comment 14518) on the FIRST version of this fixture:
a blanket autouse patch that replaced `git_host_api.bind_caller` with a
no-op silently disabled enforcement across ~100+ pre-existing tests --
every one of them passed, but the DEFAULT code path (no `identity_provider=`
override) was never actually exercising `bind_caller`'s real comparison
logic at all, which is exactly the coverage gap PEACHES flagged.

**Fix: `bind_caller` itself is NEVER patched.** Instead,
`_default_identity_matches_parsed_caller` wraps every verb `main()` that now
calls `transport.caller_binding.bind_caller` (lr-c75c9a extended this
wrapper from `git_host_api.main` alone to `push.verb.main`,
`review.verb.main`, `acquire.verb.main`, `merge.verb.main`,
`merge.close_verb.main`, and `merge.post_merge_verb.main` -- every verb this
task wired the fail-closed binding into) so that, for any test call that
omits `identity_provider=`, the ATTESTED IDENTITY supplied to the real,
unpatched `bind_caller` is derived from that SAME invocation's own
`--caller`/`--role` argv value -- i.e. "this test's identity always matches
its own caller/role," which is genuinely true of every one of those
pre-existing tests' intent (none of them are testing an
attested-identity MISMATCH; that is what
`tests/test_git_host_api_caller_attested_invoker_binding.py` and
`tests/test_caller_binding_conformance.py` explicitly and exclusively
cover, always by injecting their own `identity_provider=`, which this
wrapper never overrides -- an explicit keyword argument a test supplies
always wins). `bind_caller`'s real equality check therefore runs, and
passes, on every one of those pre-existing invocations -- the happy path is
genuinely covered, not stubbed out.

**OMITTED --caller/--role, UPDATED for lr-620837** (fold-in #4, F6
HOLDEN-adjudicated correction; see
`transport.caller_binding.resolve_for_binding`'s own docstring, "OMITTED
--caller/--role IS POLICY-GATED", for the full current behavior this
fixture accommodates): `caller_value is None` (an omitted `--caller`/
`--role` in the test's own argv) used to leave `identity_provider` unset
entirely, letting the wrapped `main()` fall through to the REAL, unwrapped
`resolve_identity` chain -- correct and harmless under the ORIGINAL
contract, where an omitted caller was never checked against ANY identity
at all. Leaving it unset would route an omitted-caller test through the
real, isolated (see `_isolate_real_attestation_chain` below)
`SOURCE_BUILTIN` OS-user identity, silently changing every pre-existing
omitted-caller test's effective caller from `DEFAULT_ROLE` to whatever OS
user runs the suite -- exactly the kind of environment-dependent suite
result CLAUDE.md hard rule 6 forbids, and a real behavior drift for tests
whose actual intent (verify-comment, body-env, verdict-block composition,
etc.) has nothing to do with attestation. `caller_value is None` instead
injects `identity_provider=lambda: Identity(DEFAULT_ROLE, SOURCE_CONFIGURED)`
-- preserving every pre-existing omitted-caller test's `DEFAULT_ROLE`-
resolves assumption byte-for-byte, the same "this test's identity always
matches its own effective caller" property the explicit-caller branch
above already provides. This happens to be exactly what production
`resolve_for_binding` itself now computes on the omitted path under the
DEFAULT `builtin-fallback` policy (a short-circuit that never even calls
`identity_provider`) -- so this fixture's behavior is correct under both
policies without needing to know which one is in effect. A test that wants
the `required`-policy omitted-caller-refuses-when-unattested behavior
injects its own `identity_provider=` (a `BoundAttestationError`-raising
callable) exactly like a mismatch test already does, and separately
injects a `bound_identity_policy_fn=` returning `"required"` if it is
calling `resolve_for_binding` directly rather than through a wrapped
verb's `main()` -- this fixture never overrides an explicit keyword
argument.

**Opt-out marker, for a test that wants a wrapped verb's UNWRAPPED default
behavior** (i.e. the real production `transport.attestation.
resolve_identity`, reading this process's actual env/config/OS user):
`@pytest.mark.no_caller_binding_autofill`. No test in this suite currently
needs this — real attestation resolution is exactly what
test_transport_attestation.py exercises directly, and the dedicated
mismatch-binding test files always inject their own `identity_provider=` —
but the marker exists so a future test that specifically wants the real
chain (e.g. a smoke test asserting the installed entry point resolves a
real OS user with zero mocking) has an explicit, discoverable way to ask
for it, rather than reaching for a second ad-hoc patching mechanism.

**Session/environment isolation for the REAL `resolve_identity` fallthrough
path (lr-dbc905 follow-up).** The comment above at
`_wrap_main_with_identity_autofill` ("caller_value is None: ... letting
main() fall through to the REAL resolve_identity is correct and harmless")
is true for `bind_caller`'s own comparison (skipped entirely when
`caller_explicit=False`), but every wrapped verb's `main()` still calls
`resolve_identity_fn()` UNCONDITIONALLY to compute the `attested_identity`
value passed into `bind_caller` -- before `bind_caller` ever looks at
`caller_explicit`. When `identity_provider` is not injected (an omitted
`--caller`/`--role`), that is the REAL, unwrapped `transport.attestation.
resolve_identity()`, called with zero explicit arguments, which reads the
live process `os.environ` and the import-time-bound `attestation.
DEFAULT_USER_CONFIG_ROOT` (`~/.config/clagentic/loadout` by default) with
NO isolation from either. In an ordinary CI/dev environment neither
resolves to anything (both layers 1/2 decline, falls through to the
built-in OS-user layer, always succeeds) -- but inside a crew-spawned agent
session, `CLAGENTIC_LOADOUT_ATTESTED_IDENTITY_SIDECAR_PATH` and/or a
config-file `attestation.sidecars` adapter keyed on `CLAUDE_CODE_SESSION_ID`
can resolve a LIVE, session-specific identity (or, worse, FAIL CLOSED with
`AttestationError` when the env var names a sidecar file that happens not
to exist at read time) purely because of which agent session happens to be
running the suite -- a suite result that depends on the identity of the
process invoking it is not a gate (repo CLAUDE.md hard rule 6: the suite
must pass with a synthetic registry and no real deployment identity).
`_isolate_real_attestation_chain` below closes this: an autouse fixture
that (1) redirects `attestation.DEFAULT_USER_CONFIG_ROOT` to a per-test
tmp directory with no `config.yaml` at all (so layers 1/2's config-file
tier always resolves to `{}`, matching a bare/unconfigured install) and (2)
scrubs the env vars a live crew/harness spawn environment sets that could
otherwise steer the chain (`CLAGENTIC_LOADOUT_ATTESTED_IDENTITY_ENV`,
`CLAGENTIC_LOADOUT_ATTESTED_IDENTITY_SIDECAR_PATH`,
`CLAGENTIC_SUBAGENT_ID`, `CLAUDE_CODE_SESSION_ID`) -- so the REAL chain,
whenever it does run, deterministically falls through to the built-in
OS-user layer (`SOURCE_BUILTIN`) exactly as a bare install would, in every
environment this suite runs in. `attestation.DEFAULT_USER_CONFIG_ROOT` is
the correct patch target, not `provider_config.DEFAULT_USER_CONFIG_ROOT`:
`attestation.py` binds its own independent copy of the name via
`from ... import DEFAULT_USER_CONFIG_ROOT` at import time, so
`resolve_identity`'s own bare-name lookup (`config_root if config_root is
not None else DEFAULT_USER_CONFIG_ROOT`) resolves against `attestation`'s
own module namespace, never `provider_config`'s.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

import pytest

from clagentic_loadout.acquire import verb as acquire_verb
from clagentic_loadout.ci import verb as ci_verb
from clagentic_loadout.merge import close_verb as merge_close_verb
from clagentic_loadout.merge import fetch_transport as merge_fetch_transport
from clagentic_loadout.merge import post_merge_verb as merge_post_merge_verb
from clagentic_loadout.merge import tag_release_verb as merge_tag_release_verb
from clagentic_loadout.merge import verb as merge_verb
from clagentic_loadout.push import destination_guard
from clagentic_loadout.push import verb as push_verb
from clagentic_loadout.review import verb as review_verb
from clagentic_loadout.transport import (
    attestation,
    destination_rule,
    git_host_api,
    github_app_config,
    provider_config,
    read_retry,
)

#: Env vars a live crew/harness spawn environment may set that could steer
#: the REAL `attestation.resolve_identity()` chain toward a session-specific
#: identity (or a fail-closed AttestationError) -- see
#: `_isolate_real_attestation_chain`'s own docstring below for the full
#: rationale. Scrubbed on every test regardless of whether that test's own
#: verb call ever reaches the unwrapped chain, so the suite's result never
#: depends on which agent session happens to be running it.
_ATTESTATION_ENV_VARS_TO_SCRUB: tuple[str, ...] = (
    attestation.ATTESTED_IDENTITY_ENV_VAR,
    attestation.ATTESTED_IDENTITY_SIDECAR_PATH_ENV_VAR,
    "CLAGENTIC_SUBAGENT_ID",
    "CLAUDE_CODE_SESSION_ID",
)


def _parse_flag_value_from_argv(argv: list[str], flag: str) -> str | None:
    """Extract the value following a literal *flag* token in *argv*, exactly
    mirroring how ``argparse`` (via each verb's own ``_build_arg_parser``)
    would bind it -- ``None`` when *flag* is absent (an omitted --caller/
    --role; see ``_wrap_main_with_identity_autofill``'s own docstring for
    how the caller of THIS function now handles that case under the
    lr-620837 fix)."""
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
    return None


def _wrap_main_with_identity_autofill(module, *, flag: str):
    """Return a wrapper around ``module.main`` that injects an
    ``identity_provider=`` matching *flag*'s (``--caller`` or ``--role``)
    argv value whenever a test call omits one -- see this module's own
    docstring for the full rationale. Shared by every verb this fixture
    wraps, rather than one bespoke closure per verb.

    UPDATED for lr-620837 (see module docstring "OMITTED --caller/--role,
    UPDATED for lr-620837"): an omitted --caller/--role (``caller_value is
    None``) injects an identity_provider resolving to ``DEFAULT_ROLE`` too,
    rather than leaving it unset and falling through to the real, unwrapped
    attestation chain -- this keeps every pre-existing omitted-caller
    test's effective caller pinned to ``DEFAULT_ROLE`` regardless of which
    OS user runs the suite. Harmless under BOTH `bound_identity` policies
    fold-in #4 (F6) restored: under `builtin-fallback` (the default),
    production `resolve_for_binding` never even calls this injected
    provider on the omitted path (it short-circuits to
    `Identity(DEFAULT_ROLE, SOURCE_CONFIGURED)` directly) -- so this
    fixture's injected value and the production short-circuit's value
    happen to be identical, which is why no test needed updating for F6.
    Under `required`, the injected provider IS called (mirroring
    production calling `resolve_identity_fn`), and resolves to the same
    `DEFAULT_ROLE` identity either way."""
    real_main = module.main

    def _wrapped_main(argv=None, **kwargs):
        if "identity_provider" not in kwargs:
            caller_value = _parse_flag_value_from_argv(
                list(argv) if argv is not None else [], flag
            )
            # None (an omitted --caller/--role) resolves to DEFAULT_ROLE --
            # matching the SAME value each verb's own `args.caller or
            # DEFAULT_ROLE` substitution would compute, so "this test's
            # identity always matches its own effective caller" holds on
            # BOTH branches now, not just the explicit one.
            from clagentic_loadout.transport.credential_provider import DEFAULT_ROLE

            effective_subject = caller_value if caller_value is not None else DEFAULT_ROLE
            identity = attestation.Identity(effective_subject, attestation.SOURCE_CONFIGURED)
            kwargs["identity_provider"] = lambda: identity
        return real_main(argv, **kwargs)

    return _wrapped_main


#: (module, flag) pairs this fixture wraps -- one entry per verb that calls
#: transport.caller_binding.bind_caller (lr-c75c9a). git_host_api and
#: push/review/acquire consume --caller; merge/close_verb/post_merge_verb
#: consume --role.
_WRAPPED_VERB_MODULES: tuple[tuple[object, str], ...] = (
    (git_host_api, "--caller"),
    (push_verb, "--caller"),
    (review_verb, "--caller"),
    (acquire_verb, "--caller"),
    (merge_verb, "--role"),
    (merge_close_verb, "--role"),
    (merge_tag_release_verb, "--role"),
    (merge_post_merge_verb, "--role"),
    (ci_verb, "--caller"),
)


@pytest.fixture(autouse=True)
def _default_identity_matches_parsed_caller(request, monkeypatch):
    """Autouse repo-wide; only wraps each verb's `main` (not `._run`
    directly, and NEVER `bind_caller` itself -- see module docstring).

    A test opts out via `@pytest.mark.no_caller_binding_autofill` to get
    the real, unwrapped verb `main` (production default: real
    `transport.attestation.resolve_identity`).
    """
    if "no_caller_binding_autofill" in request.node.keywords:
        return

    for module, flag in _WRAPPED_VERB_MODULES:
        monkeypatch.setattr(
            module, "main", _wrap_main_with_identity_autofill(module, flag=flag)
        )


#: The Forgejo authorities tests invent. Each stands for "the git host this
#: deployment configured".
_SUITE_GIT_HOSTS: tuple[str, ...] = (
    "127.0.0.1:1",
    "127.0.0.1:3000",
    "example.com",
    "example.invalid",
    "forge.example",
    "forgejo.example",
    "forgejo.example.com",
    "forgejo.example.com:3000",
    "forgejo.example.invalid:3000",
    # The origin of the checkout the suite runs in, for a test that runs push
    # there.
    "github.com",
    "git-host.example.com",
    "git-host.example.com:3000",
    "git-host.example.invalid:3000",
    "git-host.example.test",
    "git-host.example.test:3000",
    "git.example.com",
    "git.example.test",
    "h",
    "h.example.test",
    "h.test",
    "some-self-hosted-forgejo.example.org:3000",
    "x",
)


@pytest.fixture(autouse=True)
def _no_merge_read_leaves_the_suite(monkeypatch):
    """Autouse repo-wide: loadout-merge's read before it merges connects only to a
    server a test started on the loopback. Aimed at any other http(s) address,
    the invented authorities included, it is answered as a failed read."""
    real = merge_fetch_transport.git_ls_remote_with_token

    def read(remote, ref, token, git_cwd=None, **kwargs):
        for url in destination_guard.approved_urls(remote, push=False, git_cwd=git_cwd):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme in ("http", "https") and (
                parts.hostname not in ("127.0.0.1", "localhost")
                or parts.port is None
                or parts.netloc.rpartition("@")[2] in _SUITE_GIT_HOSTS
            ):
                return subprocess.CompletedProcess([], 128, "", "")
        return real(remote, ref, token, git_cwd, **kwargs)

    monkeypatch.setattr(merge_fetch_transport, "git_ls_remote_with_token", read)


@pytest.fixture(autouse=True)
def _accept_the_suite_git_hosts(request, monkeypatch):
    """Autouse repo-wide: the authorities in `_SUITE_GIT_HOSTS` are accepted in
    addition to whatever a test's own user-level config names, so a test about
    something else need not write that config. A test about the destination rule
    itself opts out with `@pytest.mark.real_destination_rule`."""
    if "real_destination_rule" in request.node.keywords:
        return
    real = destination_rule.accepted_destinations

    def with_suite_hosts(config_root=None):
        suite = (
            destination_rule.AcceptedDestination(host, "test-suite") for host in _SUITE_GIT_HOSTS
        )
        return (*real(config_root), *suite)

    monkeypatch.setattr(destination_rule, "accepted_destinations", with_suite_hosts)


#: The file flags `loadout-review post` takes no path for: `stage-inputs` does.
_POST_STAGED_INPUT_FLAGS = (
    "--findings", "--dropped", "--scanner-input", "--spec-coverage",
    "--reject-justification-file", "--state-file", "--resolved-findings", "--withheld",
)


def _last_flag_value(argv: list[str], flag: str) -> str | None:
    """The value of the last *flag* in *argv*, which is the one argparse keeps."""
    for index in range(len(argv) - 2, -1, -1):
        if argv[index] == flag:
            return argv[index + 1]
    return None


def _wrap_review_main_with_input_staging(module):
    """Return a wrapper around ``review.cli.main`` that, for a `post` call whose argv
    still names input files, runs the real `stage-inputs` for them first and then the
    real `post` without them: what the review procedure prints and a harness runs. A
    refused staging is that call's result. Tests that are about the staging itself, or
    about `post` refusing a named path, opt out with
    `@pytest.mark.no_post_input_autostage` and call each verb as it is."""
    real_main = module.main

    def _wrapped_main(argv=None, **kwargs):
        items = list(argv) if argv is not None else []
        if not items or items[0] != "post":
            return real_main(argv, **kwargs)
        staged: list[str] = []
        kept: list[str] = []
        index = 0
        while index < len(items):
            if items[index] in _POST_STAGED_INPUT_FLAGS and index + 1 < len(items):
                staged += items[index : index + 2]
                index += 2
                continue
            kept.append(items[index])
            index += 1
        # A flag given twice means its last value, as argparse reads it.
        repo = _last_flag_value(items, "--repo")
        pr = _last_flag_value(items, "--pr")
        if not staged or repo is None or pr is None:
            return real_main(argv, **kwargs)
        stage_argv = ["stage-inputs", "--repo", repo, "--pr", pr, *staged]
        for flag in ("--caller", "--identity-dir"):
            value = _last_flag_value(items, flag)
            if value is not None:
                stage_argv += [flag, value]
        stage_kwargs = {
            key: kwargs[key] for key in ("identity_provider", "config_root") if key in kwargs
        }
        code = real_main(stage_argv, **stage_kwargs)
        if code != 0:
            return code
        return real_main(kept, **kwargs)

    return _wrapped_main


@pytest.fixture(autouse=True)
def _stage_post_inputs_before_post(request, monkeypatch):
    """Autouse repo-wide: see `_wrap_review_main_with_input_staging`."""
    if "no_post_input_autostage" in request.node.keywords:
        return
    from clagentic_loadout.review import cli as review_cli

    monkeypatch.setattr(review_cli, "main", _wrap_review_main_with_input_staging(review_cli))


@pytest.fixture(autouse=True)
def _isolate_real_attestation_chain(monkeypatch, tmp_path):
    """Autouse repo-wide, ALWAYS applied (no opt-out marker -- unlike
    `_default_identity_matches_parsed_caller` above, there is no legitimate
    reason for a test in this suite to want the REAL chain reading this
    process's actual live env/config-root; `test_transport_attestation.py`
    exercises that chain's logic entirely via explicit `env=`/`config_root=`/
    `providers=` injection, never by relying on ambient state).

    See this module's own docstring, "Session/environment isolation for the
    REAL resolve_identity fallthrough path," for the full rationale: every
    wrapped verb's `main()` calls the real, unwrapped
    `transport.attestation.resolve_identity()` with zero explicit arguments
    whenever a test omits `--caller`/`--role` (so `_default_identity_
    matches_parsed_caller` above never gets to inject its own
    `identity_provider=`) -- that call reads live `os.environ` and the
    import-time-bound `attestation.DEFAULT_USER_CONFIG_ROOT` with no
    isolation otherwise, so this suite's result would silently depend on
    which agent/session environment happens to be running it.

    Redirects `attestation.DEFAULT_USER_CONFIG_ROOT` to a per-test `tmp_path`
    subdirectory that is guaranteed to contain no `config.yaml` (a bare,
    unconfigured install's exact posture) -- NOT `transport.provider_config.
    DEFAULT_USER_CONFIG_ROOT`, a separate module attribute `attestation.py`
    holds its own independent copy of via `from ... import
    DEFAULT_USER_CONFIG_ROOT`; patching the `provider_config` copy would not
    reach `resolve_identity`'s own bare-name lookup at all. Scrubs the env
    vars a live crew/harness spawn could set that would otherwise steer
    layers 1/2 of the chain toward a session-specific identity (or a
    fail-closed `AttestationError` when a sidecar path names a file that
    happens not to exist at read time) before that redirect even matters.
    With both isolated, the real chain -- whenever a test's own call path
    does reach it -- deterministically falls through to the built-in
    OS-user layer (`SOURCE_BUILTIN`, always available via `getpass.
    getuser()`), exactly as a bare install would, in every environment this
    suite runs in.
    """
    isolated_config_root = tmp_path / "isolated-loadout-config-root"
    monkeypatch.setattr(attestation, "DEFAULT_USER_CONFIG_ROOT", isolated_config_root)
    for env_var in _ATTESTATION_ENV_VARS_TO_SCRUB:
        monkeypatch.delenv(env_var, raising=False)


@pytest.fixture(autouse=True)
def _isolate_github_app_config_root(monkeypatch, tmp_path):
    """Autouse repo-wide: the GitHub App slug and role-mapping reads never see
    the host's real user-level config.

    `github_app_config` binds its own import-time copy of the default config
    root, so patching `provider_config`'s copy does not reach it. Without this,
    a host that maps a declared reviewer role to a caller would change what
    every test that resolves a role observes."""
    monkeypatch.setattr(github_app_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path / "no-github-app-config")
    monkeypatch.delenv(github_app_config.GITHUB_APP_SLUG_ENV_VAR, raising=False)


@pytest.fixture(autouse=True)
def _isolate_user_config_root(monkeypatch, tmp_path):
    """Autouse repo-wide: the merge gate's user-level config reads (the
    pre-merge canary among them) never see the host's real config file.

    A host that configures a canary would otherwise run it, and be refused by
    it, in every test that drives the merge verb. A test that wants a user-level
    config file points the root at its own directory, which wins."""
    monkeypatch.setattr(
        provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path / "no-user-level-config"
    )


@pytest.fixture(autouse=True)
def _no_real_read_retry_sleep(monkeypatch):
    """Autouse repo-wide: the read retry's default backoff wait is a no-op, so
    a test whose fake opener fails a GET never waits for real. A test of the
    retry itself injects its own `sleep` and records the waits.

    The suite default is no retry: many tests script exactly one 5xx GET
    response through a fake opener and assert one-shot behaviour. The product
    default for a real caller stays `read_retry.DEFAULT_RETRIES`. A test of the
    retry sets or deletes the variable itself, which wins."""
    monkeypatch.setattr(read_retry, "_sleep", lambda seconds: None)
    monkeypatch.setenv(read_retry.RETRIES_ENV_VAR, "0")


@pytest.fixture(autouse=True)
def _isolate_verdict_records_root(monkeypatch, tmp_path):
    """Autouse repo-wide: verdict records are written and read in a directory
    of the test's own, never the host's.

    The directory is a SIBLING of tmp_path rather than a child. A test that
    names tmp_path (or a directory in it) as the repository under review would
    otherwise put the records inside that repository, which the store refuses
    as a place the pull request could write. The sibling name matches the
    pattern the tmp_path cleanup below removes with tmp_path itself. A test of
    the default location deletes the variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_VERDICT_RECORDS_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-verdict-records"),
    )


@pytest.fixture(autouse=True)
def _isolate_workfiles_root(monkeypatch, tmp_path):
    """Autouse repo-wide: the host's own working files store is never reached,
    by a test or by a process a test starts. A sibling of tmp_path for the
    reason the verdict records root is one. A test of the default location or
    of the configured one deletes the variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_WORKFILES_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-workfiles"),
    )


@pytest.fixture(autouse=True)
def _isolate_review_records_root(monkeypatch, tmp_path):
    """Autouse repo-wide: review records are written and read in a directory of
    the test's own, never the host's, and a sibling of tmp_path for the reason the
    verdict records root above is. A test of the default location deletes the
    variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_REVIEW_RECORDS_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-review-records"),
    )


@pytest.fixture(autouse=True)
def _isolate_review_evidence_root(monkeypatch, tmp_path):
    """Autouse repo-wide: kept review evidence is written and read in a directory
    of the test's own, never the host's, for the reason the review records root
    above is. A test of the default location deletes the variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_REVIEW_EVIDENCE_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-review-evidence"),
    )


@pytest.fixture(autouse=True)
def _isolate_specs_root(monkeypatch, tmp_path):
    """Autouse repo-wide: sealed specs are written and read in a directory of the
    test's own, never the host's, and a sibling of tmp_path for the reason the
    verdict records root above is. A test of the default location deletes the
    variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_SPECS_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-specs"),
    )


@pytest.fixture(autouse=True)
def _isolate_detached_pre_checks_root(monkeypatch, tmp_path):
    """Autouse repo-wide: recorded pre_check runs are kept in a directory of the
    test's own, never the host's, and a sibling of tmp_path for the reason the
    verdict records root above is. A test of the default location deletes the
    variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_DETACHED_PRE_CHECKS_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-detached-pre-checks"),
    )


@pytest.fixture(autouse=True)
def _isolate_detached_verify_root(monkeypatch, tmp_path):
    """Autouse repo-wide: the pointers of recorded push.verify runs are kept in a
    directory of the test's own, never the host's, and a sibling of tmp_path for
    the reason the verdict records root above is. A test of the default location
    deletes the variable, which wins."""
    monkeypatch.setenv(
        "CLAGENTIC_LOADOUT_DETACHED_VERIFY_DIR",
        str(tmp_path.parent / f"{tmp_path.name}-detached-verify"),
    )


# Imported by every interpreter that has the shim directory on PYTHONPATH. It
# applies the in-process substitutions below to a test verb run as a separate
# process (a detached run's supervisor, a foreground run started with -m), and
# only to those: the cheap argv test keeps every other interpreter untouched.
_UNSANDBOXED_VERB_SITECUSTOMIZE = """\
import os
import sys

if os.environ.get("LOADOUT_TEST_SANDBOX_CONFIG_ROOT") and any(
    "clagentic_loadout.repo_test" in arg for arg in sys.orig_argv
):
    from pathlib import Path

    from clagentic_loadout.transport import provider_config

    config_root = Path(os.environ["LOADOUT_TEST_SANDBOX_CONFIG_ROOT"])
    # Before the imports below: a module that takes the default at import gets this one.
    provider_config.DEFAULT_USER_CONFIG_ROOT = config_root

    from clagentic_loadout import child_sandbox
    from clagentic_loadout.repo_test import run_cmd

    child_sandbox.DEFAULT_USER_CONFIG_ROOT = config_root
    run_cmd.require_available = lambda *args, **kwargs: None
    run_cmd.sandboxed_argv = lambda argv, **kwargs: list(argv)

# Every loadout process a test starts keeps to the test's temp location.
if os.environ.get("LOADOUT_TEST_TEMP_PRIVATE") and any(
    "clagentic_loadout" in arg or os.path.basename(arg).startswith(("clagentic-loadout", "loadout-"))
    for arg in sys.orig_argv
):
    sys.path.append(os.environ["LOADOUT_TEST_TESTS_DIR"])
    import _temp_guard

    _temp_guard.install(setattr)
"""


@pytest.fixture(scope="session")
def _private_temp_root():
    """The directory that holds every test's temp location. Made in the temp
    location as it is before any test changes it, and reachable by another user,
    which pytest's own base directory is not."""
    from clagentic_loadout import child_sandbox

    root = tempfile.mkdtemp(prefix="loadout-test-tmp-", dir=child_sandbox.scratch_base())
    os.chmod(root, 0o711)
    yield Path(root)
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def _private_temp_location(monkeypatch, tmp_path, _private_temp_root):
    """Autouse repo-wide: TMPDIR is a directory of the test's own, here and in
    what it starts, and a run that would reach any other temp location fails
    (tests/_temp_guard.py). ``tmp_path`` is requested first so that pytest's own
    base directory is not made inside it."""
    import _temp_guard

    private = tempfile.mkdtemp(dir=_private_temp_root)
    os.chmod(private, 0o711)
    monkeypatch.setenv("TMPDIR", private)
    # Set, not reset: a test that only moves TMPDIR keeps this one in process.
    monkeypatch.setattr(tempfile, "tempdir", private)
    monkeypatch.setenv(_temp_guard.PRIVATE_ENV, private)
    monkeypatch.setenv(
        _temp_guard.ROOTS_ENV, os.pathsep.join(os.path.realpath(root) for root in (private, tmp_path.parent))
    )
    monkeypatch.setenv(_temp_guard.TESTS_DIR_ENV, str(Path(__file__).parent))
    _temp_guard.install(monkeypatch.setattr)


@pytest.fixture(autouse=True)
def _children_run_unsandboxed_unless_asked(request, monkeypatch, tmp_path):
    """Autouse repo-wide: the verbs that run a repository's declared command
    (test, lint and build run, push verification) start that command directly,
    without the sandbox of `child_sandbox`.

    Their tests drive the runner with throwaway commands that write marker files
    into the repository they run in, which the read-only sandbox filesystem would
    refuse; none of them is about the sandbox. The sandbox itself, its masks, its
    fail-closed reasons and the verbs' use of it are covered by
    `tests/test_child_sandbox.py`, which opts out with
    `@pytest.mark.real_child_sandbox` and so gets the real functions.

    Every test, opted out or not, gets a user config root and an output root of
    its own: no test reads the host's session profile or writes its runs."""
    from clagentic_loadout import child_sandbox
    from clagentic_loadout.push import verify_run
    from clagentic_loadout.repo_checks import run_cmd as checks_run_cmd
    from clagentic_loadout.repo_test import run_cmd as test_run_cmd

    config_root = tmp_path.parent / f"{tmp_path.name}-sandbox-config"
    monkeypatch.setattr(child_sandbox, "DEFAULT_USER_CONFIG_ROOT", config_root)
    # A detached run's supervisor, or a verb a test starts with -m, is a separate
    # process the patches here cannot reach; the shim is on every test's path for
    # the temp location.
    shim_dir = tmp_path.parent / f"{tmp_path.name}-sandbox-shim"
    # A detached child of an earlier test can recreate this sibling after its
    # cleanup, and pytest reuses the freed tmp_path number, so it may exist.
    shim_dir.mkdir(exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(_UNSANDBOXED_VERB_SITECUSTOMIZE)
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(filter(None, [str(shim_dir), os.environ.get("PYTHONPATH", "")]))
    )
    if "real_child_sandbox" in request.node.keywords:
        return
    monkeypatch.setattr(test_run_cmd, "require_available", lambda *args, **kwargs: None)
    monkeypatch.setattr(checks_run_cmd, "require_available", lambda *args, **kwargs: None)
    monkeypatch.setattr(test_run_cmd, "sandboxed_argv", lambda argv, **kwargs: list(argv))
    monkeypatch.setattr(verify_run, "sandboxed_argv", lambda argv, **kwargs: list(argv))
    monkeypatch.setenv("LOADOUT_TEST_SANDBOX_CONFIG_ROOT", str(config_root))


@pytest.fixture(autouse=True)
def _confine_git_discovery_to_tmp(monkeypatch, tmp_path):
    """Autouse repo-wide: git's upward repo discovery never leaves the
    pytest temp tree.

    Tests build bare temp directories and expect "no git repository here".
    Without a ceiling, `git rev-parse --show-toplevel` walks up through every
    ancestor, so a host whose filesystem root (or any ancestor of the temp
    base) is itself a git work tree turns "no git anchor" into a hit and
    changes the answer of anything that resolves a repo-config root. Pinning
    the ceiling to tmp_path's parent keeps tmp_path and everything below it
    discoverable while hiding every ancestor, so the suite's result does not
    depend on the host's filesystem. A test that needs a different ceiling
    sets its own, which wins."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))


@pytest.fixture(scope="session")
def _empty_git_template_dir(tmp_path_factory):
    """One template directory shared by the whole session, holding only the
    empty `hooks` and `info` directories. Tests install hook scripts straight
    into `.git/hooks` and expect that directory to exist, so it must still be
    created, just without the sample files. Reflogs are switched off in the
    template's config too: a reflog is one more file per ref per repo, and no
    test reads one."""
    template = tmp_path_factory.mktemp("empty-git-template")
    (template / "hooks").mkdir()
    (template / "info").mkdir()
    (template / "config").write_text("[core]\n\tlogAllRefUpdates = false\n", encoding="utf-8")
    return template


@pytest.fixture(autouse=True)
def _init_git_repos_from_empty_template(monkeypatch, _empty_git_template_dir):
    """Autouse repo-wide: `git init` copies no template into new repos.

    The stock template adds about 15 sample hooks, an info/exclude and a
    description to every repo, and the suite creates thousands of throwaway
    repos, so a full run wrote hundreds of thousands of files into the pytest
    base temp. None of those files affects what a test observes: sample hooks
    are inert and nothing here reads info/exclude or description. Git reads
    the template location from the environment, so every `git init` a test or
    a verb under test spawns inherits it. A test that sets its own
    GIT_TEMPLATE_DIR wins."""
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(_empty_git_template_dir))


_TMP_PATH_ATTR = "_loadout_tmp_path"


# The errors of a tree that something else changed while it was being deleted.
_CHANGED_WHILE_DELETING = (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST)
# Waited only after a failed try, never before the first: 0.35 seconds in total.
_CLEANUP_RETRY_WAITS = (0.05, 0.1, 0.2)
_LEFTOVERS = pytest.StashKey[list]()


def _remove_path(path):
    """Delete *path*. Returns None once it is gone, or the last error when other
    writes still keep it after every try. Any other error is raised."""
    for wait in (*_CLEANUP_RETRY_WAITS, None):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            return None
        except OSError as error:
            if not os.path.lexists(path):
                return None
            if error.errno not in _CHANGED_WHILE_DELETING:
                raise
            last = error
        if wait is not None:
            time.sleep(wait)
    return last


def _remove_tmp_path_and_siblings(tmp_path):
    """Returns (left behind, failed), each a list of "path: error" texts. Raises
    nothing: this runs in a report hook, where an exception ends the session."""
    left, failed = [], []
    try:
        doomed = [tmp_path, *tmp_path.parent.glob(f"{tmp_path.name}-*")]
    except OSError as error:
        return left, [f"{tmp_path.parent}: {error!r}"]
    for path in doomed:
        try:
            error = _remove_path(path)
        except Exception as raised:  # reported as this test's teardown failure, not hidden
            failed.append(f"{path}: {raised!r}")
        else:
            if error is not None:
                left.append(f"{path}: {error!r}")
    return left, failed


def pytest_terminal_summary(terminalreporter, config):
    for line in config.stash.get(_LEFTOVERS, []):
        terminalreporter.write_line(line)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Collect each phase's report on the item, and once the teardown report
    exists remove the test's tmp_path and its siblings if setup, call AND
    teardown all passed.

    The decision cannot live in a fixture's own teardown: that runs before the
    teardown phase has finished, so a later fixture's teardown failure would
    not be seen yet. pytest's own `tmp_path_retention_policy = "failed"` cannot
    make it either: it deletes tmp_path after a setup or a late teardown
    failure, losing the diagnostics of exactly those tests."""
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"rep_{call.when}", report)
    if call.when != "teardown":
        return
    tmp_path = getattr(item, _TMP_PATH_ATTR, None)
    if tmp_path is None:
        return
    phases = [getattr(item, f"rep_{phase}", None) for phase in ("setup", "call", "teardown")]
    if not all(rep is not None and rep.passed for rep in phases):
        return
    left, failed = _remove_tmp_path_and_siblings(tmp_path)
    item.config.stash.setdefault(_LEFTOVERS, []).extend(
        f"tmp_path clean-up of {item.nodeid} left behind {entry}" for entry in left
    )
    if failed:
        report.outcome = "failed"
        report.longrepr = f"tmp_path clean-up of {item.nodeid} failed: " + "; ".join(failed)


@pytest.fixture(autouse=True)
def _record_tmp_path_for_sibling_cleanup(request, tmp_path):
    """Autouse repo-wide: remember tmp_path so `pytest_runtest_makereport`
    can remove a fully passing test's tmp_path and `<tmp_path name>-*`
    siblings.

    Removing tmp_path frees its number for reuse by the next test whose
    truncated directory name matches. Some tests build a sibling directory
    next to tmp_path (a bare `-origin.git` remote, marker files); left
    behind, they would be found already present by the test that reuses the
    name. A test with any failed phase keeps tmp_path and siblings for
    diagnosis."""
    setattr(request.node, _TMP_PATH_ATTR, tmp_path)
    yield


# How long a process a test started may take to end by itself before it is killed.
_PROCESS_END_GRACE_SECONDS = 5.0


def _processes_using(tmp_path):
    """{pid: command line} of the other processes whose command line or working
    directory is in tmp_path or a `<tmp_path name>-*` sibling. A zombie has no
    command line. Empty where there is no /proc."""
    pattern = re.compile(re.escape(str(tmp_path)) + r"(?!\w)")
    found = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
    for name in names:
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                argv = handle.read().decode(errors="replace")
            if argv and (pattern.search(argv) or pattern.search(os.readlink(f"/proc/{name}/cwd"))):
                found[int(name)] = " ".join(argv.replace("\0", " ").split())[:160]
        except OSError:
            continue
    return found


@pytest.fixture
def processes_ended(request, tmp_path):
    """For the modules whose tests start processes that can outlive them: the test
    does not end while one of them can still write in its directories. A detached
    post-merge step records no pid, so they are found by what they run on. What is
    still running after the grace time is killed and named in the run's summary."""
    yield
    started = time.monotonic()
    deadline = started + _PROCESS_END_GRACE_SECONDS
    killed, waited = {}, 0.0
    try:
        while found := _processes_using(tmp_path):
            if time.monotonic() >= deadline + _PROCESS_END_GRACE_SECONDS:
                raise AssertionError(f"processes still use {tmp_path} after SIGKILL: {found}")
            if time.monotonic() >= deadline:
                waited = waited or time.monotonic() - started
                for pid, argv in found.items():
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
                        killed.setdefault(pid, argv)
            time.sleep(0.02)
    finally:
        if killed:
            named = "; ".join(f"pid {pid}: {argv}" for pid, argv in killed.items())
            request.config.stash.setdefault(_LEFTOVERS, []).append(
                f"{request.node.nodeid} waited {waited:.1f}s for its processes, then killed {named}"
            )


@pytest.fixture(scope="session")
def _stand_in_builder_dir(tmp_path_factory):
    from _install_support import stand_in_builder

    return stand_in_builder(tmp_path_factory.mktemp("stand-in-builder"))


@pytest.fixture
def stand_in_install(monkeypatch, _stand_in_builder_dir):
    """For a test about what the installer writes beside the release: installs run
    the installer script with a stand-in for pip and the environment builder
    (_install_support.stand_in_builder), so nothing is built or fetched."""
    monkeypatch.setenv("PATH", f"{_stand_in_builder_dir}{os.pathsep}{os.environ['PATH']}")


def _run_temp(request, tmp_path_factory):
    """The temp directory of the whole run, which all its workers share: under
    several workers the base temp is per worker and its parent is the run's."""
    base = tmp_path_factory.getbasetemp()
    return base.parent if hasattr(request.config, "workerinput") else base


@pytest.fixture(scope="session")
def _package_folder_dir(request, tmp_path_factory):
    from _install_support import package_folder

    return package_folder(_run_temp(request, tmp_path_factory) / "packages")


@pytest.fixture(scope="session")
def _copying_builder_dir(request, tmp_path_factory, _package_folder_dir):
    from _install_support import copying_builder, package_template

    template = package_template(_run_temp(request, tmp_path_factory) / "template", _package_folder_dir)
    return copying_builder(tmp_path_factory.mktemp("copying-builder"), template)


@pytest.fixture
def offline_packages(monkeypatch, _package_folder_dir):
    """For a test that does a real install: pip takes dependencies and build
    requirements from a folder built once per run, and reaches no index."""
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(_package_folder_dir))


@pytest.fixture
def copied_releases(monkeypatch, offline_packages, _copying_builder_dir):
    """For a test about releases rather than what pip does: installs run the
    installer script whole and each release is a complete copy of the run's one
    real install (_install_support.copying_builder). Code that differs from it is
    built for real, from the folder of packages."""
    monkeypatch.setenv("PATH", f"{_copying_builder_dir}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def scratch_tmp(tmp_path, monkeypatch):
    """A per-test directory standing in for the per-process TMPDIR, so tests can
    assert where a throwaway clone is created and that it is gone."""
    directory = tmp_path / "scratch-tmp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def pytest_configure(config: "pytest.Config") -> None:
    config.addinivalue_line(
        "markers",
        "no_caller_binding_autofill: opt this test out of the autouse "
        "identity-matches-caller default wrapper around every "
        "bind_caller-calling verb's main() (lr-82c385, extended lr-c75c9a) "
        "-- use the REAL, unwrapped resolve_identity chain instead.",
    )
    config.addinivalue_line(
        "markers",
        "no_post_input_autostage: call `loadout-review post` and `stage-inputs` as given, "
        "without staging the input files a `post` argv names first.",
    )
    config.addinivalue_line(
        "markers",
        "real_destination_rule: opt this test out of the accepted git hosts the "
        "suite adds, so only the user-level config decides.",
    )
    config.addinivalue_line(
        "markers",
        "real_child_sandbox: opt this test out of the autouse default that runs "
        "a verb's declared command without the child sandbox -- use the real "
        "sandbox functions and the host's sandbox executable.",
    )
