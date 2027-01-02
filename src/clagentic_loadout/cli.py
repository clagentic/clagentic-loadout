"""cli.py — the `clagentic-loadout` umbrella CLI: real verb dispatch.

lr-0b45 (install slice, gate for cutover-to-test). Before this, main()
ignored argv unconditionally (lr-5bf2 Slice 0 stub). This module now routes
`clagentic-loadout <verb> [<subverb>] ...` to each verb's own existing
argv-parsing entry point — it does not re-implement any verb's argument
handling, credential resolution, or gate logic; it is a thin registry +
dispatch layer only.

Reserved exit-code range for THIS module's own failures (never a child
verb's exit code, which is always passed through unchanged so scripts
depending on a verb's documented exit-code contract keep working whether
invoked via its own console script or via `clagentic-loadout <verb>`):

    0   OK (--help/--version handled, or dispatch delegated + verb returned 0)
    64  Unknown verb / no verb given (EX_USAGE, sysexits.h convention — chosen
        deliberately OUTSIDE every registered verb's own 0-27 range, per each
        verb module's own "Exit codes" table, so an umbrella-level usage
        error is never mistaken for a verb-level one by exit code alone).

A child verb's own exit code (e.g. push's EXIT_TOKEN_FETCH_FAILED = 2) is
returned to the OS completely unchanged — this module never remaps or
reinterprets it.
"""

from __future__ import annotations

import sys
from typing import Callable

from clagentic_loadout._source_commit import get_source_commit
from clagentic_loadout import gate_verbs
from clagentic_loadout._version import get_version
from clagentic_loadout.isolate import reexec_isolated

#: Reserved for this module's own usage failures — see module docstring.
EXIT_UMBRELLA_USAGE = 64

_PROG = "clagentic-loadout"


def _push_main(argv: list[str]) -> int:
    from clagentic_loadout.push.verb import main as push_main

    return push_main(argv)


def _review_post_main(argv: list[str]) -> int:
    from clagentic_loadout.review.verb import main as review_main

    return review_main(argv)


def _pr_review_main(argv: list[str]) -> int:
    from clagentic_loadout.review.cli import main as pr_review_main

    return pr_review_main(argv)


def _ruling_main(argv: list[str]) -> int:
    from clagentic_loadout.review.ruling_verb import main as ruling_main

    return ruling_main(argv)


def _profile_main(argv: list[str]) -> int:
    from clagentic_loadout.review.profile_verb import main as profile_main

    return profile_main(argv)


def _changeset_main(argv: list[str]) -> int:
    from clagentic_loadout.review.changeset_verb import main as changeset_main

    return changeset_main(argv)


def _merge_main(argv: list[str]) -> int:
    from clagentic_loadout.merge.verb import main as merge_main

    return merge_main(argv)


def _reviewer_login_main(argv: list[str]) -> int:
    from clagentic_loadout.merge.reviewer_login_verb import main as reviewer_login_main

    return reviewer_login_main(argv)


def _git_host_api_main(argv: list[str]) -> int:
    from clagentic_loadout.transport.git_host_api import main as git_host_api_main

    return git_host_api_main(argv)


def _stage_body_main(argv: list[str]) -> int:
    from clagentic_loadout.transport.stage_body_verb import main as stage_body_main

    return stage_body_main(argv)


def _release_dispatch_main(argv: list[str]) -> int:
    from clagentic_loadout.release.dispatch import main as release_dispatch_main

    return release_dispatch_main(argv)


def _release_check_main(argv: list[str]) -> int:
    from clagentic_loadout.release_check import main as release_check_main

    return release_check_main(argv)


def _release_detect_main(argv: list[str]) -> int:
    from clagentic_loadout.release.detector import main as release_detect_main

    return release_detect_main(argv)


def _wait_poll_main(argv: list[str]) -> int:
    from clagentic_loadout.wait.cli import poll_wait_main

    # poll_wait_main/scoped_test_wait_main call sys.exit() themselves and
    # return None (their console_scripts contract predates this umbrella —
    # see wait/cli.py's module docstring) rather than returning an int like
    # every other verb here. SystemExit is caught at the single dispatch
    # call site in main() below so both calling conventions terminate the
    # same way through this umbrella.
    poll_wait_main(argv)
    return 0  # unreachable in practice — poll_wait_main always calls sys.exit


def _wait_scoped_test_main(argv: list[str]) -> int:
    from clagentic_loadout.wait.cli import scoped_test_wait_main

    scoped_test_wait_main(argv)
    return 0  # unreachable in practice — scoped_test_wait_main always calls sys.exit


def _provision_allowlist_main(argv: list[str]) -> int:
    from clagentic_loadout.provisioning.cli import main as provision_allowlist_main

    return provision_allowlist_main(argv)


def _doctor_main(argv: list[str]) -> int:
    from clagentic_loadout.doctor.cli import main as doctor_main

    return doctor_main(argv)


def _test_main(argv: list[str]) -> int:
    from clagentic_loadout.repo_test.verb import main as test_main

    return test_main(argv)


def _lint_main(argv: list[str]) -> int:
    from clagentic_loadout.repo_checks.verb import main as checks_main

    return checks_main(argv, block="lint")


def _build_main(argv: list[str]) -> int:
    from clagentic_loadout.repo_checks.verb import main as checks_main

    return checks_main(argv, block="build")


def _record_main(argv: list[str]) -> int:
    from clagentic_loadout.verdict_record.verb import main as record_main

    return record_main(argv)


def _spec_main(argv: list[str]) -> int:
    from clagentic_loadout.spec.verb import main as spec_main

    return spec_main(argv)


def _interface_main(argv: list[str]) -> int:
    from clagentic_loadout.interface.verb import main as interface_main

    return interface_main(argv)


def _identity_main(argv: list[str]) -> int:
    from clagentic_loadout.identity.verb import main as identity_main

    return identity_main(argv)


def _transcript_main(argv: list[str]) -> int:
    from clagentic_loadout.transcript.verb import main as transcript_main

    return transcript_main(argv)


def _update_main(argv: list[str]) -> int:
    from clagentic_loadout.update.verb import main as update_main

    return update_main(argv)


def _rules_main(argv: list[str]) -> int:
    from clagentic_loadout.rules.verb import main as rules_main

    return rules_main(argv)


def _workfile_main(argv: list[str]) -> int:
    from clagentic_loadout.workfile.verb import main as workfile_main

    return workfile_main(argv)


def _unshipped_main(argv: list[str]) -> int:
    from clagentic_loadout.unshipped.verb import main as unshipped_main

    return unshipped_main(argv)


def _branches_main(argv: list[str]) -> int:
    from clagentic_loadout.merge.branches_verb import main as branches_main

    return branches_main(argv)


def _session_layer_main(argv: list[str]) -> int:
    from clagentic_loadout.session.verb import main as session_main

    return session_main(["layer", *argv])


def _session_launch_main(argv: list[str]) -> int:
    from clagentic_loadout.session.verb import main as session_main

    return session_main(["launch", *argv])


def _workflow_dispatch_main(argv: list[str]) -> int:
    from clagentic_loadout.workflow.verb import main as workflow_dispatch_main

    return workflow_dispatch_main(argv)


def _config_show_main(argv: list[str]) -> int:
    from clagentic_loadout.config_show.verb import main as config_main

    return config_main(["show", *argv])


def _config_set_main(argv: list[str]) -> int:
    from clagentic_loadout.config_show.verb import main as config_main

    return config_main(["set", *argv])


def _ci_rerun_main(argv: list[str]) -> int:
    from clagentic_loadout.ci.verb import rerun_main

    return rerun_main(argv)


def _ci_cancel_main(argv: list[str]) -> int:
    from clagentic_loadout.ci.verb import cancel_main

    return cancel_main(argv)


#: verb name -> (one-line summary, entry-point callable taking the verb's
#: own argv and returning its process exit code). A verb with a
#: single-word name (push, merge) dispatches directly; a verb with a
#: subcommand (release dispatch, release detect, wait poll, wait
#: scoped-test) is registered under "release" / "wait" and demuxes on its
#: own next argv token below.
_SIMPLE_VERBS: dict[str, tuple[str, Callable[[list[str]], int]]] = {
    "push": ("Push a branch, open or update a PR.", _push_main),
    "review": ("Post one review comment and verify it landed.", _review_post_main),
    "pr-review": (
        "Run a PR review end to end (run), then post it (post).",
        _pr_review_main,
    ),
    "ruling": ("Record and list per-PR rulings on kept findings.", _ruling_main),
    "profile": (
        "Validate a repo profile, draft one, or print it shaped for a role (check, init, brief).",
        _profile_main,
    ),
    "changeset": (
        "Classify a change as docs-only or code (classify); state its net test:code ratio (ratio).",
        _changeset_main,
    ),
    "release-check": (
        "Say whether a release's tag, version, channel and page text are in order.",
        _release_check_main,
    ),
    "rules": ("Print the group rules that apply to a repository.", _rules_main),
    "merge": ("Run the merge-gate chain, then merge a PR.", _merge_main),
    "reviewer-login": (
        "Print the platform login each named reviewer posts under.",
        _reviewer_login_main,
    ),
    "git-host-api": ("Make one authenticated Forgejo REST call.", _git_host_api_main),
    "stage-body": (
        "Stage a --body-env body + identity stamp (write side).",
        _stage_body_main,
    ),
    "provision-allowlist": (
        "Emit a role's Bash permission-allowlist fragment.",
        _provision_allowlist_main,
    ),
    "doctor": (
        "Run the deployment-conformance check suite (read-only).",
        _doctor_main,
    ),
    "test": (
        "Run a repo's declared tests (run); read results by run id (report).",
        _test_main,
    ),
    "lint": (
        "Run a repo's declared lint commands (run); read results by run id (report).",
        _lint_main,
    ),
    "build": (
        "Run a repo's declared build commands (run); read results by run id (report).",
        _build_main,
    ),
    "record": ("Read the verdict records gates left for a commit (show, list) and the review records kept by comment id (review).", _record_main),
    "spec": ("Create, seal and read the standard spec (new, seal, show).", _spec_main),
    "interface": (
        "Diff a repo's declared interface (diff); list who consumes its elements (consumers).",
        _interface_main,
    ),
    "update": (
        "Install a release built from a source checkout via the verified venv switch.",
        _update_main,
    ),
    "workfile": (
        "Keep a working file under a key until it ends (put, get, list, remove, sweep).",
        _workfile_main,
    ),
    "unshipped": (
        "List finished work that has not reached its users (read-only).",
        _unshipped_main,
    ),
    "branches": (
        "List a repository's branches and why each may go or stays; delete only with --delete.",
        _branches_main,
    ),
    "workflow-dispatch": (
        "Start a listed GitHub workflow on a ref; not enabled unless the repo config lists it.",
        _workflow_dispatch_main,
    ),
    "identity": ("Show the resolved identity, or verify an assertion token (whoami, verify).", _identity_main),
    "transcript": (
        "Read a session transcript: permission decisions by class (decisions).",
        _transcript_main,
    ),
}

#: Parent verb name -> {subverb name: (summary, callable)}.
_GROUPED_VERBS: dict[str, dict[str, tuple[str, Callable[[list[str]], int]]]] = {
    "config": {
        "show": (
            "Print the user-level config file loadout reads, secret values masked.",
            _config_show_main,
        ),
        "set": (
            "Set keys of the user config file in one atomic write; prints key paths, never values.",
            _config_set_main,
        ),
    },
    "ci": {
        "rerun": (
            "Re-run a CI run, or only its failed jobs (--failed-jobs).",
            _ci_rerun_main,
        ),
        "cancel": ("Cancel a CI run that is queued or running.", _ci_cancel_main),
    },
    "release": {
        "dispatch": ("Fire a signed 'task shipped' release event.", _release_dispatch_main),
        "detect": ("Scan a v*-tag commit range and dispatch per-task.", _release_detect_main),
    },
    "session": {
        "layer": (
            "Print a role's runtime settings layer (--write stores it and prints its path).",
            _session_layer_main,
        ),
        "launch": (
            "Write a role's settings layer, then exec the runtime with it.",
            _session_launch_main,
        ),
    },
    "wait": {
        "poll": ("Poll a file for a line-count/grep condition.", _wait_poll_main),
        "scoped-test": ("Run a scoped test command with a timeout.", _wait_scoped_test_main),
    },
}


def _iter_all_verb_labels() -> list[str]:
    labels = list(_SIMPLE_VERBS)
    for parent, children in _GROUPED_VERBS.items():
        labels.extend(f"{parent} {child}" for child in children)
    return sorted(labels)


def _print_help() -> None:
    lines = [
        f"{_PROG} — role-scoped agent tooling: verbs, attested identity, and",
        "merge-gate enforcement for autonomous coding agents.",
        "",
        f"Usage: {_PROG} <verb> [<subverb>] [args...]",
        f"       {_PROG} --help | --version | --source-commit",
        f"       {_PROG} --check-install [--json]",
        "",
        "--source-commit prints the commit this install was built from as",
        "commit=<40-hex sha|unknown> and dirty=<true|false|unknown> lines. It",
        "reads a record scripts/install.sh writes into each venv-tier release;",
        "an editable install, an uninstalled checkout or a source without git",
        "metadata reports unknown. Always exits 0.",
        "",
        "--check-install is a read-only check that every declared dependency is",
        "installed and imports, every module imports and the schema validator",
        "resolves, in the interpreter running this command. It lists each",
        "dependency with its import status (one JSON object with --json) and",
        "exits 0 when the install is complete, 65 when it is not.",
        "",
        "Verbs:",
    ]
    for name, (summary, _fn) in sorted(_SIMPLE_VERBS.items()):
        lines.append(f"  {name:<24} {summary}")
    for parent, children in sorted(_GROUPED_VERBS.items()):
        for child, (summary, _fn) in sorted(children.items()):
            label = f"{parent} {child}"
            lines.append(f"  {label:<24} {summary}")
    lines.append("")
    lines.append(f"Run `{_PROG} <verb> --help` for a verb's own arguments.")
    print("\n".join(lines))


def _group_usage(group: str) -> str:
    children = _GROUPED_VERBS[group]
    lines = [
        f"Usage: {_PROG} {group} <subverb> [args...]",
        "",
        "Subverbs:",
    ]
    for child, (summary, _fn) in sorted(children.items()):
        lines.append(f"  {child:<16} {summary}")
    lines.append("")
    lines.append(f"Run `{_PROG} {group} <subverb> --help` for a subverb's own arguments.")
    return "\n".join(lines)


def _group_entry(group: str, rest: list[str]) -> int | None:
    """Answer a grouped parent verb that names no subverb: help on stdout
    (exit 0), or usage on stderr with EXIT_UMBRELLA_USAGE. None when *rest*
    leads with a known subverb, so normal dispatch proceeds."""
    if rest and rest[0] in _GROUPED_VERBS[group]:
        return None
    if rest and rest[0] in ("--help", "-h"):
        print(_group_usage(group))
        return 0
    if rest:
        print(f"{_PROG}: {group} {rest[0]} is not a {group} subverb.", file=sys.stderr)
    else:
        print(f"{_PROG}: {group} needs a subverb.", file=sys.stderr)
    print(_group_usage(group), file=sys.stderr)
    return EXIT_UMBRELLA_USAGE


def _resolve_dispatch(argv: list[str]) -> tuple[Callable[[list[str]], int], list[str]] | None:
    """Resolve *argv* to (entry_point_callable, remaining_argv), or None if
    *argv* does not name a registered verb (including the empty-argv and
    unknown-verb cases)."""
    if not argv:
        return None
    verb = argv[0]
    if verb in _SIMPLE_VERBS:
        return _SIMPLE_VERBS[verb][1], argv[1:]
    if verb in _GROUPED_VERBS:
        children = _GROUPED_VERBS[verb]
        if len(argv) >= 2 and argv[1] in children:
            return children[argv[1]][1], argv[2:]
        return None
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the `clagentic-loadout` console script.

    Returns the process exit code (does not call sys.exit itself, except
    when delegating to a verb whose own entry point calls sys.exit directly
    — see the `_wait_*` wrappers above — in which case that SystemExit is
    allowed to propagate unchanged, matching how that verb behaves when
    invoked via its own standalone console script).
    """
    if argv is None:
        argv = sys.argv[1:]

    if gate_verbs.is_gate_verb([_PROG, *argv]):
        # A verb that writes a store a gate reads runs outside a role's shell
        # sandbox: restart it as isolated Python from a cleaned environment.
        reexec_isolated()

    if not argv or argv[0] in ("--help", "-h"):
        _print_help()
        return 0

    if argv[0] == "--version":
        print(f"{_PROG} {get_version()}")
        return 0

    if argv[0] == "--source-commit":
        print(get_source_commit().render())
        return 0

    if argv[0] == "--check-install":
        from clagentic_loadout._install_check import main as check_install_main

        return check_install_main(argv[1:])

    if argv[0] in _GROUPED_VERBS:
        group_rc = _group_entry(argv[0], argv[1:])
        if group_rc is not None:
            return group_rc

    resolved = _resolve_dispatch(argv)
    if resolved is None:
        verb_label = " ".join(argv[:2]) if len(argv) >= 2 else argv[0]
        print(
            f"{_PROG}: unknown verb {verb_label!r}. Known verbs: "
            f"{', '.join(_iter_all_verb_labels())}. Run `{_PROG} --help` for details.",
            file=sys.stderr,
        )
        return EXIT_UMBRELLA_USAGE

    entry_point, remaining_argv = resolved
    return entry_point(remaining_argv)


if __name__ == "__main__":
    sys.exit(main())
