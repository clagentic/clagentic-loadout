"""merge.branches_verb -- `clagentic-loadout branches`: every branch of one
repository with what may become of it and why, deleted only when told to.

Listing sends GET requests only. A branch counts as merged, or closed without a
merge, only when no open pull request uses it and its tip is the commit one of
its pull requests had when it ended. Every keep reason and every deletion go
through merge.branch_cleanup, the guard loadout-merge and loadout-close-pr use.

With --delete the same namespace and merge-authority checks as loadout-close-pr
run first. The open pull requests are read at the start of the call; each branch
is read again right before its deletion.

No error text of another module or program is printed: a failure is named by
this verb's own sentence, an error's class and an HTTP status.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.merge import branch_cleanup, forgejo_backend, github_backend
from clagentic_loadout.merge.authority import (
    AuthorityProvider,
    StaticRoleAuthorityProvider,
    check_authority,
)
from clagentic_loadout.merge.errors import AuthorityDeniedError, GateFactUnavailableError
from clagentic_loadout.platform_detect import PLATFORM_FORGEJO, PLATFORM_GITHUB
from clagentic_loadout.push.errors import NamespaceDeniedError, RemoteResolutionError
from clagentic_loadout.push.git_coords import parse_owner_repo
from clagentic_loadout.push.namespace_guard import (
    ALLOWED_NAMESPACES_ENV_VAR,
    check_namespace_allowed,
    resolve_allowed_namespaces,
)
from clagentic_loadout.transport.attestation import AttestationError, resolve_bound_identity
from clagentic_loadout.transport.caller_binding import (
    CallerBindingError,
    bind_caller,
    resolve_for_binding,
)
from clagentic_loadout.transport.credential_provider import (
    CredentialProviderError,
    TokenProvider,
    resolve_token,
)
from clagentic_loadout.transport.destination_rule import (
    DestinationRefusedError,
    require_configured_git_host,
)
from clagentic_loadout.transport.git_host_api import resolve_git_host_base
from clagentic_loadout.transport.list_paging import (
    LIST_READ_ERRORS,
    ListIncompleteError,
    list_pulls,
)
from clagentic_loadout.transport.provider_config import resolve_platform_provider

_PROG = "clagentic-loadout branches"

#: Version of the JSON object's shape. Raised when a field is removed or changes
#: its meaning; a new field does not raise it.
SCHEMA_VERSION = 1

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_TOKEN_FETCH_FAILED = 140
EXIT_CALLER_INVOKER_MISMATCH = 141
EXIT_HOST_DENIED = 142
EXIT_NAMESPACE_DENIED = 143
EXIT_AUTHORITY_DENIED = 144
#: The default branch, the branch list or the pull request list could not be
#: read completely. Nothing was deleted.
EXIT_LIST_FAILED = 145
#: At least one branch is reported with outcome=error; the others were handled.
EXIT_DELETE_FAILED = 146

REASON_DELETE_FAILED = "delete-failed"

#: The authority seam is asked per pull request; a branch deletion has none.
_NO_PULL_REQUEST = 0


class _Refused(Exception):
    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: {message}\n")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=_PROG,
        description=(
            "List every branch of one repository with what may become of it: merged, closed "
            "without a merge, or kept with its reason. Deletes only with --delete."
        ),
        epilog=(
            "Kept: the default branch, a protected one, the base or head of an open pull "
            "request, one without a pull request, one of a fork only, and one whose tip is "
            "the head of none of its pull requests. Exit codes: 0 answered; 1 usage; "
            "140 no credential; 141 --role is not the attested identity; 142 git host "
            "refused; 143 namespace denied; 144 authority denied; 145 a list could not be "
            "read completely, nothing deleted; 146 a deletion failed."
        ),
    )
    parser.add_argument("--version", action="version", version=f"{_PROG} {get_version()}")
    parser.add_argument(
        "--platform", required=True, choices=(PLATFORM_GITHUB, PLATFORM_FORGEJO),
        help="The host the repository is on.",
    )
    parser.add_argument("--repo", required=True, help="owner/repo to read.")
    parser.add_argument(
        "--role",
        help="Role whose credential reads the host and, with --delete, whose authority is "
        "checked. Required; it must match the attested invoking identity.",
    )
    parser.add_argument(
        "--authorized-role", action="append", dest="authorized_roles",
        help="A role permitted to delete (repeatable), used with --delete when no external "
        "authority provider is configured.",
    )
    parser.add_argument(
        "--git-host-base-url",
        help="Base URL of the self-hosted git host. Ignored for GitHub.",
    )
    parser.add_argument(
        "--allowed-namespace", action="append", dest="allowed_namespaces",
        help="Restrict --delete to this owner namespace (repeatable). When omitted, "
        f"{ALLOWED_NAMESPACES_ENV_VAR} applies; with neither, no restriction.",
    )
    parser.add_argument(
        "--delete", action="store_true",
        help="Delete the branches of merged pull requests.",
    )
    parser.add_argument(
        "--include-closed", action="store_true",
        help="With --delete, also delete the branches of pull requests closed without a "
        "merge. Their work may exist nowhere else.",
    )
    parser.add_argument(
        "--branch", action="append", dest="names", metavar="NAME",
        help="Limit the call to this branch (repeatable).",
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON object.")
    return parser


def _failed(step: str, exc: BaseException) -> str:
    if isinstance(exc, ListIncompleteError):
        return str(exc)
    status = getattr(exc.__cause__, "http_status", None)
    with_status = f" (HTTP {status})" if isinstance(status, int) else ""
    return f"{step} failed with {type(exc).__name__}{with_status}"


def _bind_role(role: str, identity_provider) -> None:
    try:
        identity = resolve_for_binding(
            caller_explicit=True,
            caller=role,
            resolve_identity_fn=identity_provider or resolve_bound_identity,
        )
        bind_caller(role, caller_explicit=True, identity=identity)
    except (AttestationError, CallerBindingError) as exc:
        raise _Refused(
            f"--role {role!r} could not be matched to the attested invoking identity "
            f"({type(exc).__name__})",
            EXIT_CALLER_INVOKER_MISMATCH,
        ) from exc


def _check_may_delete(args, owner: str, repo: str, authority_provider) -> None:
    allowed = resolve_allowed_namespaces(
        frozenset(args.allowed_namespaces) if args.allowed_namespaces else None
    )
    try:
        check_namespace_allowed(owner, repo, allowed_namespaces=allowed)
    except NamespaceDeniedError as exc:
        raise _Refused(
            f"the owner {owner!r} is not an allowed namespace", EXIT_NAMESPACE_DENIED
        ) from exc
    provider = authority_provider or StaticRoleAuthorityProvider(
        frozenset(args.authorized_roles or ())
    )
    try:
        check_authority(args.role, owner, repo, _NO_PULL_REQUEST, provider)
    except AuthorityDeniedError as exc:
        raise _Refused(
            f"role {args.role!r} holds no merge authority over {owner}/{repo}; nothing "
            f"was deleted",
            EXIT_AUTHORITY_DENIED,
        ) from exc


def _token(args, slug: str, token_provider) -> str:
    provider = token_provider or resolve_platform_provider(args.platform)
    try:
        return resolve_token(args.role, provider, repo=slug)
    except CredentialProviderError as exc:
        raise _Refused(
            f"no credential for role {args.role!r} on {slug} ({type(exc).__name__})",
            EXIT_TOKEN_FETCH_FAILED,
        ) from exc


def _head_reader(platform: str, owner: str, repo: str, *, token, git_host_base, opener):
    """The commit a pull request had when it ended."""
    if platform == PLATFORM_GITHUB:
        def recorded(pr: dict) -> str:
            head = pr.get("head")
            return (head.get("sha") if isinstance(head, dict) else "") or ""

        return recorded

    def from_ref(pr: dict) -> str:
        return forgejo_backend.get_pull_head_ref_sha(
            git_host_base, owner, repo, pr["number"], token=token, opener=opener
        )

    return from_ref


def _head_ref(pr: dict) -> str:
    head = pr.get("head")
    ref = head.get("ref") if isinstance(head, dict) else None
    return ref if isinstance(ref, str) else ""


def _judge_all(
    platform: str,
    owner: str,
    repo: str,
    *,
    ops: dict[str, Callable[..., Any]],
    token: str,
    git_host_base: str,
    opener,
    names: list[str] | None,
) -> list[dict]:
    """One entry per branch, or per name asked for. Raises _Refused when the
    default branch or a list cannot be read completely."""
    try:
        default_branch = ops["get_default_branch"]()
        if platform == PLATFORM_GITHUB:
            branches = github_backend.list_branches(owner, repo, token=token, opener=opener)
        else:
            branches = forgejo_backend.list_branches(
                git_host_base, owner, repo, token=token, opener=opener
            )
        # The open ones are read last, nearest to the deletions.
        closed_pulls = list_pulls(
            platform, owner, repo, state="closed", token=token,
            forgejo_base=git_host_base, opener=opener,
        )
        open_pulls = ops["list_open_pulls"]()
    except (GateFactUnavailableError, *LIST_READ_ERRORS) as exc:
        raise _Refused(
            f"{_failed(f'reading {owner}/{repo}', exc)}; nothing was deleted", EXIT_LIST_FAILED
        ) from exc

    ended: dict[str, list[dict]] = {}
    for pr in closed_pulls:
        ended.setdefault(_head_ref(pr), []).append(pr)

    if names:
        wanted = dict.fromkeys(names)
        present = {name for name, _, _ in branches}
        branches = [row for row in branches if row[0] in wanted]
        missing = [name for name in wanted if name not in present]
    else:
        missing = []

    head_of = _head_reader(
        platform, owner, repo, token=token, git_host_base=git_host_base, opener=opener
    )
    entries = []
    for name, tip, protected in branches:
        judgement = branch_cleanup.judge_listed_branch(
            name,
            tip,
            protected,
            owner=owner,
            repo=repo,
            default_branch=default_branch,
            open_pulls=open_pulls,
            ended_pulls=ended.get(name, []),
            head_of=head_of,
        )
        entry = {"branch": name, "commit": tip, "status": judgement.status}
        if judgement.pull_request is not None:
            entry["pull_request"] = judgement.pull_request
        if judgement.reason:
            entry["reason"] = judgement.reason
        if judgement.detail:
            entry["detail"] = judgement.detail
        entries.append(entry)
    entries.extend(
        {
            "branch": name,
            "status": branch_cleanup.STATUS_KEPT,
            "reason": branch_cleanup.REASON_ALREADY_ABSENT,
        }
        for name in missing
    )
    return entries


def _delete(entry: dict, ops: dict[str, Callable[..., Any]], *, include_closed: bool) -> None:
    """Delete *entry*'s branch when its status allows, and record the outcome."""
    if entry["status"] == branch_cleanup.STATUS_KEPT:
        entry["outcome"] = branch_cleanup.OUTCOME_KEPT
        return
    if entry["status"] == branch_cleanup.STATUS_CLOSED and not include_closed:
        entry["outcome"] = branch_cleanup.OUTCOME_KEPT
        entry["reason"] = branch_cleanup.REASON_CLOSED_NOT_MERGED
        return
    result = branch_cleanup.delete_listed_branch(
        entry["branch"],
        expected_sha=entry["commit"],
        get_branch_state=ops["get_branch_state"],
        delete_branch=ops["delete_branch"],
    )
    entry["outcome"] = result.outcome
    if result.outcome == branch_cleanup.OUTCOME_ERROR:
        entry["reason"], entry["detail"] = REASON_DELETE_FAILED, result.reason
    elif result.outcome == branch_cleanup.OUTCOME_KEPT:
        entry["reason"] = result.reason
        if result.detail:
            entry["detail"] = result.detail


def _printable(text: str) -> str:
    """Branch names come from outside and are printed to a terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _line(entry: dict) -> str:
    words = [entry.get("outcome") or entry["status"], entry["branch"], entry.get("commit", "-")]
    if "pull_request" in entry:
        words.append(f"#{entry['pull_request']}")
    if entry["status"] == branch_cleanup.STATUS_CLOSED:
        words.append("closed, not merged")
    elif "outcome" in entry and entry["status"] == branch_cleanup.STATUS_MERGED:
        words.append("merged")
    if "reason" in entry:
        words.append(f"({entry['reason']})")
    if "detail" in entry:
        words.append(f"- {entry['detail']}")
    return _printable("  ".join(words))


def _render_text(data: dict) -> str:
    entries = data["branches"]
    counted = [entry.get("outcome") or entry["status"] for entry in entries]
    summary = ", ".join(f"{counted.count(word)} {word}" for word in dict.fromkeys(counted))
    head = f"{data['repo']}: {len(entries)} branch(es)" + (f": {summary}" if summary else "")
    return "\n".join([head, *(_line(entry) for entry in entries)])


def _run(args, *, token_provider, authority_provider, opener, identity_provider) -> int:
    if not args.role:
        raise _Refused("name the role with --role; it has no default here", EXIT_USAGE)
    try:
        owner, repo = parse_owner_repo(args.repo)
    except RemoteResolutionError as exc:
        raise _Refused("--repo is not owner/repo", EXIT_USAGE) from exc
    _bind_role(args.role, identity_provider)
    if args.delete:
        _check_may_delete(args, owner, repo, authority_provider)

    git_host_base = resolve_git_host_base(args.git_host_base_url)
    if args.platform == PLATFORM_FORGEJO:
        try:
            require_configured_git_host(git_host_base)
        except DestinationRefusedError as exc:
            raise _Refused(
                "the git host address is not the configured git host", EXIT_HOST_DENIED
            ) from exc
    token = _token(args, f"{owner}/{repo}", token_provider)
    ops = branch_cleanup.host_branch_ops(
        args.platform, owner, repo, token=token, git_host_base=git_host_base, opener=opener
    )
    entries = _judge_all(
        args.platform, owner, repo, ops=ops, token=token,
        git_host_base=git_host_base, opener=opener, names=args.names,
    )
    if args.delete:
        for entry in entries:
            _delete(entry, ops, include_closed=args.include_closed)

    data = {
        "schema_version": SCHEMA_VERSION,
        "platform": args.platform,
        "repo": f"{owner}/{repo}",
        "delete": args.delete,
        "include_closed": args.include_closed,
        "branches": entries,
    }
    print(json.dumps(data) if args.json else _render_text(data))
    failed = any(e.get("outcome") == branch_cleanup.OUTCOME_ERROR for e in entries)
    return EXIT_DELETE_FAILED if failed else EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    token_provider: TokenProvider | None = None,
    authority_provider: AuthorityProvider | None = None,
    opener=None,
    identity_provider=None,
) -> int:
    """The keyword arguments are injection points for tests and deployments."""
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        return _run(
            args,
            token_provider=token_provider,
            authority_provider=authority_provider,
            opener=opener,
            identity_provider=identity_provider,
        )
    except _Refused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
