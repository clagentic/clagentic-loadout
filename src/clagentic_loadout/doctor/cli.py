"""cli.py — the `loadout-doctor` console script (lr-e625).

Runs the deployment-conformance check suite (doctor.checks) and prints a
per-check report to stdout, one line per CheckResult, plus a summary line.
Exits EXIT_OK only when every check passed; EXIT_CHECKS_FAILED when at least
one check's `ok` is False. This is a READ-ONLY verb by default: no check in
the DEFAULT set mutates config, mints a real credential, or writes to the
repo — running `loadout-doctor` with no flags is always safe to run
repeatedly, including in CI. Passing `--caller <role>` opts into ONE
additional check (`check_credential_validity`, lr-0eeb0c) that resolves and
probes a REAL credential for that caller — still never a write, never a
push, only a single cheap authenticated GET per configured git host — but
this is a deliberate, explicit opt-in a caller must request by name, never
part of the default no-argument run.

Reserved exit-code range for this verb (CLI-NAMING-STANDARD.md convention —
see push.verb / provisioning.cli for the same shape):

    0   EXIT_OK              every check passed.
    1   EXIT_USAGE           bad CLI usage (argparse-level).
    2   EXIT_CHECKS_FAILED   at least one check's `ok` is False.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from clagentic_loadout._version import get_version
from clagentic_loadout.doctor.checks import (
    CheckResult,
    check_attestation_source_configured,
    check_builder_identity_config,
    check_credential_validity,
    check_credentials,
    check_dead_foreign_post_merge_config,
    check_github_app_slugs_coverage,
    check_pre_checks_sandbox,
    check_repo_loadout_schema,
)
from clagentic_loadout.doctor.consumers_check import check_consumers_map
from clagentic_loadout.doctor.git_host_check import check_git_host_destination
from clagentic_loadout.doctor.identity_check import check_identity_provider
from clagentic_loadout.doctor.roles_groups_check import check_roles_and_groups

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_CHECKS_FAILED = 2


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="doctor",
        description=(
            "doctor -- deployment-conformance check suite. Validates "
            "token_command_* credential helpers (existence, permissions, a "
            "probe call), github_app.slugs coverage against the deployment's "
            "own role taxonomy, builder_identity / "
            "review.reviewer_logins deployment-tier config, "
            "the configured git host (which key names it, with a warning when "
            "an address in use is outside it), "
            "attestation source presence when github_app.callers is "
            "declared, and "
            "(inside a repo) per-repo .clagentic/loadout/config.yaml schema "
            "-- including merge.pre_checks / "
            "required_reviewer_roles / authorized_roles -- "
            "(WARNs on a legacy .loadout/ dir; a merge: section "
            "present but omitting required_reviewer_roles entirely is a "
            "FAIL -- declare real reviewer roles or an explicit "
            "required_reviewer_roles: [] opt-out; a gate role matching no "
            "key in the repo's own declared roles: section is also a FAIL "
            "-- an unsatisfiable gate; the same mismatch WARNs instead when "
            "the repo declares no roles: section at all, since that check "
            "falls back to a reference role taxonomy rather than this "
            "repo's own declaration). Checks the user-level role_classes "
            "section and the groups file for loadout-rules, and, inside a "
            "repo, reports a profile class that disagrees with the class the "
            "groups file assigns it as an advisory only. Also flags post_merge_steps or restore_steps declared "
            "in a file matching the deployment's merge.foreign_config_globs "
            "(user-level config; none by default) when the repo's own "
            ".clagentic/loadout/config.yaml does not declare that key -- it is "
            "never read from such a file and would silently never run. "
            "Read-only for the default check set: never mutates config, "
            "never mints a real credential. Passing --caller additionally "
            "resolves and probes a REAL credential for that caller against "
            "each configured git host (a cheap authenticated read only -- "
            "never a push), reporting whether the host accepts it, and, if "
            "not, whether the rejection is a malformed-token shape, an "
            "expired/revoked credential, an insufficient-scope refusal, or "
            "the host being unreachable. Exits "
            f"{EXIT_CHECKS_FAILED} if any check fails."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  doctor\n"
            "  doctor --repo-root .\n"
            "  doctor --config-root ~/.config/clagentic/loadout\n"
            "  doctor --caller some-role\n"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"doctor {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        dest="repo_root",
        help="Repo root to check .clagentic/loadout/config.yaml schema and "
        "resolve the role taxonomy (github_app.slugs coverage check) "
        "against. Omit to skip the repo-scoped checks and use only the "
        "built-in reference role mapping for slugs coverage.",
    )
    parser.add_argument(
        "--config-root",
        default=None,
        dest="config_root",
        help="Override the USER-LEVEL loadout config root (default: "
        "~/.config/clagentic/loadout). Mainly for tests/synthetic runs.",
    )
    parser.add_argument(
        "--caller",
        default=None,
        dest="caller",
        help="Role/caller name whose REAL credential is resolved and probed "
        "against each configured git host (a cheap authenticated read, "
        "never a push). Omit to skip this check entirely -- doctor's "
        "default run mints no credential.",
    )
    return parser


def _format_result_line(result: CheckResult) -> str:
    status = "OK  " if result.ok else "FAIL"
    return f"[{status}] {result.name}: {result.summary}"


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns the process exit code (does not call
    sys.exit itself — matches push.verb.main / provisioning.cli.main's own
    contract: --help is intercepted manually before parse_args, and any
    SystemExit parse_args/--version raises is caught and remapped to an
    int, rather than propagating)."""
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

    repo_root: str | None = args.repo_root
    config_root: str | None = args.config_root
    caller: str | None = args.caller

    results: list[CheckResult] = []
    results.extend(check_credentials(config_root=config_root))
    results.extend(
        check_credential_validity(
            caller=caller, config_root=config_root, repo_root=repo_root
        )
    )
    results.append(
        check_github_app_slugs_coverage(repo_root=repo_root, config_root=config_root)
    )
    results.append(check_builder_identity_config(config_root=config_root))
    results.append(check_attestation_source_configured(config_root=config_root))
    results.append(check_identity_provider(config_root=config_root))
    results.append(check_pre_checks_sandbox(config_root=config_root))
    results.append(
        check_roles_and_groups(
            Path(repo_root) if repo_root is not None else None, config_root=config_root
        )
    )
    results.append(check_consumers_map(config_root=config_root))
    results.append(check_git_host_destination(repo_root=repo_root, config_root=config_root))
    if repo_root is not None:
        results.append(check_repo_loadout_schema(Path(repo_root)))
        results.append(
            check_dead_foreign_post_merge_config(Path(repo_root), config_root=config_root)
        )

    for result in results:
        print(_format_result_line(result))

    failed = [r for r in results if not r.ok]
    passed_count = len(results) - len(failed)
    print(f"doctor: {passed_count}/{len(results)} checks passed.", file=sys.stderr)

    return EXIT_CHECKS_FAILED if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
