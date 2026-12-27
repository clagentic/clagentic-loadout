"""`clagentic-loadout unshipped` -- list finished work that has not reached its
users. It reads and changes nothing."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from clagentic_loadout._version import get_version
from clagentic_loadout.platform_detect import PLATFORM_FORGEJO
from clagentic_loadout.transport.attestation import resolve_bound_identity
from clagentic_loadout.transport.caller_binding import bind_caller, resolve_for_binding
from clagentic_loadout.transport.credential_provider import DEFAULT_ROLE, resolve_token
from clagentic_loadout.transport.destination_rule import require_configured_git_host
from clagentic_loadout.transport.git_host_api import resolve_git_host_base
from clagentic_loadout.transport.provider_config import resolve_platform_provider
from clagentic_loadout.unshipped import config, report
from clagentic_loadout.unshipped.exits import EXIT_CONFIG, EXIT_OK, EXIT_USAGE
from clagentic_loadout.unshipped.git_read import Checkout
from clagentic_loadout.unshipped.host import list_open_pulls
from clagentic_loadout.unshipped.installed import not_installed
from clagentic_loadout.unshipped.origin import (
    Origin,
    OriginError,
    RemoteRefs,
    list_remote_refs,
    read_origin,
)
from clagentic_loadout.unshipped.unpushed import never_pushed
from clagentic_loadout.unshipped.waits import PullRequestWaits

_PROG = "clagentic-loadout unshipped"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: {message}\n")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=_PROG,
        description=(
            "List finished work that has not reached its users: open pull requests and what "
            "each waits for, commits on the default branch that the installed version does not "
            "have, and commits in worktrees and local branches that were never pushed. Oldest "
            "first. Reads only: no fetch, and nothing in a checkout or on a host is changed."
        ),
        epilog=(
            "Repositories come from the user-level config file, section `unshipped`: `repos`, a "
            "mapping of a short name to `path` (the checkout) and, optionally, `version_command` "
            "(an argv list run without a shell, 20 second limit, whose output holds the "
            "installed commit id). Exit codes: 0 answered, unknown parts included; 1 usage; "
            "3 the user config is malformed."
        ),
    )
    parser.add_argument("--version", action="version", version=f"{_PROG} {get_version()}")
    parser.add_argument(
        "--repo-path",
        help="Read this checkout only. Without it, every configured repository is read.",
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON object.")
    parser.add_argument(
        "--caller", help="Role whose credential reads the host. Default: the default role."
    )
    parser.add_argument(
        "--git-host-base-url", help="Base URL of the self-hosted git host, for its repositories."
    )
    return parser


class _Credential:
    """The token of one repository, resolved on first use and only once."""

    def __init__(self, resolve: Callable[[], str]) -> None:
        self._resolve = resolve
        self._result: tuple[str | None, str] | None = None

    def __call__(self) -> str:
        if self._result is None:
            try:
                self._result = (self._resolve(), "")
            except Exception as exc:  # every way of having no credential is a reason
                why = report.reason_for("resolving the credential", exc, report.DOCTOR)
                self._result = (None, f"no credential: {why}")
        token, reason = self._result
        if token is None:
            raise OriginError(reason)
        return token


def _token_for(origin: Origin, args: argparse.Namespace, *, token_provider, identity_provider) -> str:
    identity = resolve_for_binding(
        caller_explicit=args.caller is not None,
        caller=args.caller or DEFAULT_ROLE,
        resolve_identity_fn=identity_provider or resolve_bound_identity,
    )
    role = args.caller if args.caller is not None else identity.subject
    bind_caller(role, caller_explicit=True, identity=identity)
    provider = token_provider or resolve_platform_provider(origin.platform)
    return resolve_token(role, provider, repo=origin.slug)


def _part(step: str, see: str, read: Callable[[], report.Part]) -> report.Part:
    """One part's failure is that part's reason, never another's."""
    try:
        return read()
    except Exception as exc:  # said as unknown with its reason, never dropped
        return report.Part.unknown(report.reason_for(step, exc, see))


def _pull_requests(
    origin: Origin, checkout: Checkout, token: _Credential, *, forgejo_base: str, opener, now: float
) -> report.Part:
    if origin.platform is None:
        return report.Part.unknown(
            "the origin is on neither GitHub nor the configured git host, so no host is asked"
        )
    if origin.platform == PLATFORM_FORGEJO:
        require_configured_git_host(forgejo_base)
    secret = token()
    pulls = list_open_pulls(
        origin.platform,
        origin.owner,
        origin.name,
        token=secret,
        forgejo_base=forgejo_base,
        opener=opener,
    )
    judge = PullRequestWaits(
        origin, checkout, token=secret, forgejo_base=forgejo_base, opener=opener
    )
    part = report.Part()
    for pr in pulls:
        waits = judge.judge(pr)
        part.entries.append(
            {
                "number": pr["number"],
                "title": pr.get("title") or "",
                "url": pr.get("html_url") or "",
                "head": (pr.get("head") or {}).get("sha") or "",
                "draft": bool(pr.get("draft")),
                "waits_for": waits.waits_for,
                "unknown": waits.unknown,
                "required_reviewers": waits.required_reviewers,
                "age_seconds": _age_of(pr.get("created_at"), now),
            }
        )
    return part


def _age_of(stamp: object, now: float) -> int | None:
    try:
        return max(0, int(now - datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()))
    except ValueError:
        return None


def read_repository(
    spec: config.RepoSpec,
    args: argparse.Namespace,
    *,
    opener,
    token_provider,
    identity_provider,
    remote_refs: Callable[[str, Callable[[], str | None]], RemoteRefs],
    now: float,
) -> dict[str, report.Part]:
    """The parts of one repository. What fails before any part can be read is
    raised."""
    forgejo_base = resolve_git_host_base(args.git_host_base_url)
    checkout = Checkout(spec.path)
    origin = read_origin(checkout, forgejo_base=forgejo_base)
    token = _Credential(
        lambda: _token_for(
            origin, args, token_provider=token_provider, identity_provider=identity_provider
        )
    )
    pulls = _part(
        "reading the open pull requests",
        report.DOCTOR,
        lambda: _pull_requests(
            origin, checkout, token, forgejo_base=forgejo_base, opener=opener, now=now
        ),
    )
    refs, refs_failure = None, ""
    see = report.git_shows(spec.path, "ls-remote", "origin")
    try:
        refs = remote_refs(origin.url, token if origin.platform else lambda: None)
    except Exception as exc:  # said as the reason of the parts that need the refs
        refs_failure = report.reason_for("reading the origin's refs", exc)
        refs_failure = f"{refs_failure}; {see}"

    def installed() -> report.Part:
        if refs is None and spec.version_command:
            raise OriginError(refs_failure)
        return not_installed(checkout, refs or RemoteRefs({}), spec.version_command, now=now)

    def unpushed() -> report.Part:
        if refs is None:
            raise OriginError(refs_failure)
        return never_pushed(checkout, refs, now=now)

    checkout_see = report.git_shows(spec.path)
    return {
        report.PART_PULL_REQUESTS: pulls,
        report.PART_NOT_INSTALLED: _part("reading the installed version", checkout_see, installed),
        report.PART_NEVER_PUSHED: _part("reading the local branches", checkout_see, unpushed),
    }


def _report(spec: config.RepoSpec, args: argparse.Namespace, **kwargs) -> report.RepositoryReport:
    """*spec*'s parts; a failure before them is the reason of all three."""
    try:
        parts = read_repository(spec, args, **kwargs)
    except Exception as exc:  # one repository's failure never stops the others
        why = report.reason_for("reading the repository", exc, report.git_shows(spec.path))
        parts = {p: report.Part.unknown(why) for p in report.PARTS}
    return report.RepositoryReport(spec.name, str(spec.path), parts)


def _selected(repo_path: str | None, configured: tuple[config.RepoSpec, ...]) -> tuple[config.RepoSpec, ...]:
    """The repositories to read. A --repo-path that a configured entry names is
    read as that entry, so its version command applies."""
    if repo_path is None:
        return configured
    wanted = Path(repo_path).expanduser().resolve()
    for spec in configured:
        if spec.path.resolve() == wanted:
            return (spec,)
    return (config.RepoSpec(wanted.name, wanted),)


def main(
    argv: list[str] | None = None,
    *,
    opener=None,
    token_provider=None,
    identity_provider=None,
    remote_refs=list_remote_refs,
    config_root: str | Path | None = None,
    now: float | None = None,
) -> int:
    """The keyword arguments are injection points for tests."""
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        configured = config.load_repos(config_root)
    except config.ConfigInvalidError as exc:
        # The config reader's own message: it gives positions and key names only.
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:
        why = report.reason_for("reading the user-level config file", exc)
        print(f"{_PROG}: {why}", file=sys.stderr)
        return EXIT_CONFIG
    specs = _selected(args.repo_path, configured)
    if not specs:
        print(
            f"{_PROG}: no repository to read. Pass --repo-path, or name repositories under "
            f"`{config.CONFIG_SECTION}.{config.KEY_REPOS}` in the user-level config file.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    moment = time.time() if now is None else now
    reports = [
        _report(
            spec,
            args,
            opener=opener,
            token_provider=token_provider,
            identity_provider=identity_provider,
            remote_refs=remote_refs,
            now=moment,
        )
        for spec in specs
    ]
    data = report.document(reports)
    print(json.dumps(data, indent=2) if args.json else report.render_text(data))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
