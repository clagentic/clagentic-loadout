"""merge.tag_release_verb — loadout-tag-release: create one release tag.

Creates a single ``vMAJOR.MINOR.PATCH[-prerelease]`` tag at a full-sha commit on
the repository's default branch, under the merger role's own credential. It does
not bump versions, write changelogs, publish artifacts or dispatch a workflow.

WHY A DEDICATED VERB: a tag is not a PR action, so it does not belong inside the
merge procedure verb; ``merge.close_verb`` already establishes the pattern of a
PR-adjacent terminal verb with its own CLI surface and exit-code range, and this
verb follows it. The guard chain is the same, in the same order:
  1. Namespace guard (``push.namespace_guard``) — before any credential or
     network call.
  2. Merge-authority check (``merge.authority``) — the same
     ``AuthorityProvider`` seam. A tag has no PR, so the check is made with
     pull-request number 0.
  3. Platform guard, both directions, then credential resolution.
Then, before any write, the refusals that need the host: the default branch is
read from the API (never assumed), the commit must be reachable from it, and the
tag must not already exist. Refusals that need no host (a name that is not
v-prefixed semver, a commit that is not a full 40-hex sha) are made before the
platform guard and the credential. Every refusal names the resolved value.

Last, the rules ``release_check.judge`` holds: the version is newer than the last
one of its channel (the caller names it with ``--last-version``, otherwise it is
read from the host's tags), and what the caller gave beside it (the product's
version, the channel, the page text) is in order. The result names the rules
that were not checked because nothing was given for them.

After creation the tag is read back from the host and must resolve to the
commit; otherwise the verb fails with its own exit code. ``--dry-run`` runs every
check and prints the plan, and writes nothing.
"""

from __future__ import annotations

import argparse
import json
import sys

from clagentic_loadout import release_check
from clagentic_loadout._version import get_version
from clagentic_loadout.merge import forgejo_backend, github_backend, tag_backend
from clagentic_loadout.merge.authority import (
    AuthorityProvider,
    StaticRoleAuthorityProvider,
    check_authority,
)
from clagentic_loadout.merge.errors import (
    AuthorityDeniedError,
    GateFactUnavailableError,
    MergeExecutionError,
    MergeUsageError,
    PlatformMismatchError,
)
from clagentic_loadout.platform_detect import PLATFORM_FORGEJO, PLATFORM_GITHUB
from clagentic_loadout.push.errors import NamespaceDeniedError, RemoteResolutionError
from clagentic_loadout.push.git_coords import parse_owner_repo
from clagentic_loadout.push.namespace_guard import (
    ALLOWED_NAMESPACES_ENV_VAR,
    check_namespace_allowed,
    resolve_allowed_namespaces,
)
from clagentic_loadout.sha import FULL_SHA_RE
from clagentic_loadout.transport.attestation import (
    AttestationError,
    resolve_bound_identity as _resolve_identity,
)
from clagentic_loadout.transport.caller_binding import (
    CallerBindingError,
    bind_caller,
    describe_omitted_caller_behavior as _describe_omitted_caller,
    resolve_for_binding as _resolve_for_binding,
)
from clagentic_loadout.transport.credential_provider import (
    CredentialProviderError,
    DEFAULT_ROLE,
    TokenProvider,
    resolve_token as _resolve_token,
)
from clagentic_loadout.transport.destination_rule import (
    DestinationRefusedError,
    require_configured_git_host,
)
from clagentic_loadout.transport.git_host_api import (
    DEFAULT_GIT_HOST_BASE_URL,
    GIT_HOST_BASE_URL_ENV_VAR,
    _resolve_git_host_base,
)
from clagentic_loadout.transport.provider_config import resolve_platform_provider
from clagentic_loadout.transport.readback_envelope import (
    READBACK_ENVELOPE_KEY,
    READBACK_SOURCE_API_GET,
    READBACK_SOURCE_READ_UNAVAILABLE,
    READBACK_SOURCE_VERIFY_FAILED,
    Readback,
)
from clagentic_loadout.transport.seam_binding import provider_fields

# ---------------------------------------------------------------------------
# Exit codes — this verb's own reserved range. 20/21 keep the meaning they have
# on loadout-merge and loadout-close-pr; the 40s are pre-write refusals and
# failures specific to tag creation.
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_TOKEN_FETCH_FAILED = 2
EXIT_WRONG_PLATFORM = 4
EXIT_NAMESPACE_DENIED = 20
EXIT_AUTHORITY_DENIED = 21
#: The tag name is not v-prefixed semver.
EXIT_TAG_NAME_INVALID = 40
#: The commit is not a full 40-character lowercase hex sha.
EXIT_COMMIT_NOT_FULL_SHA = 41
#: A tag of that name already exists on the host.
EXIT_TAG_EXISTS = 42
#: The commit is not on the default branch's history.
EXIT_COMMIT_OFF_DEFAULT_BRANCH = 43
#: The host exposes no API to create a tag (Forgejo-family hosts without it).
EXIT_HOST_UNSUPPORTED = 44
#: A host fact the checks need (default branch, tag, compare) could not be read.
EXIT_HOST_FACT_UNAVAILABLE = 45
#: A create call was refused or failed.
EXIT_TAG_CREATE_FAILED = 46
#: The create calls succeeded but a fresh read of the tag does not resolve to
#: the commit. A caller must not report success when this fires.
EXIT_TAG_READBACK_FAILED = 47
#: An explicit --role does not match the attested invoking identity; refused
#: before any I/O (transport.caller_binding.bind_caller).
EXIT_CALLER_INVOKER_MISMATCH = 48
#: The Forgejo address is not the configured git host; refused before any token
#: is minted.
EXIT_HOST_DENIED = 49
#: A release rule is not met; every fault is named.
EXIT_NOT_IN_ORDER = 50
#: A --text file cannot be read or is no text.
EXIT_TEXT_UNREADABLE = 51

#: The form of a tag name, shared with the release rules.
TAG_NAME_RE = release_check.TAG_NAME_RE

#: The pull-request number handed to the authority seam: a tag has no PR.
_NO_PR = 0


class TagReleaseError(Exception):
    """A failure that ends the process with a specific exit code, `.code`."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _fail(message: str, code: int) -> None:
    raise TagReleaseError(message, code)


def check_tag_arguments(tag: str, commit: str) -> None:
    """Refuse a tag name or commit of the wrong shape, naming the value."""
    if not TAG_NAME_RE.match(tag):
        _fail(
            f"tag name {tag!r} is not v-prefixed semantic version "
            f"(vMAJOR.MINOR.PATCH with an optional -prerelease)",
            EXIT_TAG_NAME_INVALID,
        )
    if not FULL_SHA_RE.match(commit):
        _fail(
            f"commit {commit!r} is not a full 40-character lowercase hex sha; "
            f"an abbreviated or symbolic reference is not accepted",
            EXIT_COMMIT_NOT_FULL_SHA,
        )


def _resolve_tag_host(
    platform: str,
    *,
    owner: str,
    repo: str,
    role: str,
    git_host_base: str,
    token_provider: TokenProvider | None,
    opener,
) -> tag_backend.TagHost:
    """Platform guard (always before token resolution, both platforms), then
    for Forgejo the configured-git-host rule, then the credential, then the host
    calls bound to both."""
    if platform == PLATFORM_GITHUB:
        github_backend.assert_platform_is_github(owner, repo, explicit_platform=platform)
    elif platform == PLATFORM_FORGEJO:
        forgejo_backend.assert_platform_is_forgejo(owner, repo, explicit_platform=platform)
    else:
        _fail(
            f"--platform {platform!r} not recognized. Expected "
            f"{PLATFORM_GITHUB!r} or {PLATFORM_FORGEJO!r}.",
            EXIT_USAGE,
        )

    if platform == PLATFORM_FORGEJO:
        try:
            require_configured_git_host(git_host_base)
        except DestinationRefusedError as exc:
            _fail(str(exc), EXIT_HOST_DENIED)

    print(f"tag-release: resolving token for role={role!r}", file=sys.stderr)
    active_provider = (
        token_provider if token_provider is not None else resolve_platform_provider(platform)
    )
    try:
        token = _resolve_token(role, active_provider, repo=f"{owner}/{repo}")
    except CredentialProviderError as exc:
        _fail(f"token resolution FAILED -- {exc}", EXIT_TOKEN_FETCH_FAILED)

    if platform == PLATFORM_GITHUB:
        return tag_backend.github_tag_host(owner, repo, token=token, opener=opener)
    return tag_backend.forgejo_tag_host(git_host_base, owner, repo, token=token, opener=opener)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loadout-tag-release",
        description=(
            "loadout-tag-release -- create one v-prefixed semver release tag at "
            "a full-sha commit on the repository's default branch. Runs the same "
            "namespace and merge-authority gate a merge would, refuses an "
            "existing tag, a non-semver name, a non-full sha or an off-default-"
            "branch commit before any write, and a version that is not newer than "
            "the last one of its channel, then creates the tag through the "
            "GitHub or Forgejo API and reads it back. Does not bump versions, "
            "write changelogs or publish artifacts."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  loadout-tag-release --role merger --platform github \\\n"
            "      --repo some-owner/some-repo --tag v0.1.0 \\\n"
            "      --commit 0123456789abcdef0123456789abcdef01234567 \\\n"
            "      --authorized-role merger\n"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"loadout-tag-release {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    parser.add_argument(
        "--platform",
        required=True,
        choices=(PLATFORM_GITHUB, PLATFORM_FORGEJO),
        help="Platform hosting the repository (mandatory; resolved independently "
        "of the repo name).",
    )
    parser.add_argument(
        "--role",
        default=None,
        help="Role whose merge authority is checked and whose token is resolved "
        "via the credential provider. It must match this process's own attested "
        "invoking identity or the call is refused before any I/O. "
        f"{_describe_omitted_caller(flag_name='--role')}",
    )
    parser.add_argument(
        "--authorized-role",
        action="append",
        dest="authorized_roles",
        default=None,
        help="A role permitted to hold merge authority (repeatable). Used to "
        "build the standalone StaticRoleAuthorityProvider when no external "
        "AuthorityProvider is injected.",
    )
    parser.add_argument("--repo", required=True, help="owner/repo to tag.")
    parser.add_argument(
        "--tag",
        required=True,
        help="Tag name: vMAJOR.MINOR.PATCH with an optional -prerelease.",
    )
    parser.add_argument(
        "--commit",
        required=True,
        help="Full 40-character lowercase hex sha of the commit to tag. It must "
        "be on the default branch's history.",
    )
    parser.add_argument(
        "--annotated",
        action="store_true",
        help="Create an annotated tag (requires --message). Without it the tag "
        "is lightweight.",
    )
    parser.add_argument("--message", default=None, help="Annotated tag message (with --annotated).")
    parser.add_argument(
        "--product-version",
        help="The version in the product's own file; refused unless it is the tag's. "
        f"{release_check.NONE} when there is no such file.",
    )
    parser.add_argument(
        "--channel",
        choices=(release_check.STABLE, release_check.PRERELEASE),
        help="Where the release goes; a prerelease is refused on the stable channel. "
        "Without it the last version is read for the channel the tag's form names.",
    )
    parser.add_argument(
        "--last-version",
        help="The last version of the channel, for example to tag a maintenance version "
        f"of an older line ({release_check.NONE} for a first release). Without it the "
        "newest version tag of the channel is read from the host.",
    )
    parser.add_argument(
        "--text",
        action="append",
        metavar="FILE",
        help="The text of the release page as a file; refused when too long. "
        "Repeatable; the files are joined.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=release_check.DEFAULT_LIMIT,
        help="Longest text in characters (default: %(default)s, a GitHub release page).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Run every check and print the plan; write nothing.",
    )
    parser.add_argument(
        "--git-host-base-url",
        default=None,
        help=f"Forgejo API base URL (default: ${GIT_HOST_BASE_URL_ENV_VAR}, a "
        f"configurable compat-alias env var, or {DEFAULT_GIT_HOST_BASE_URL!r}). "
        f"Ignored for GitHub.",
    )
    parser.add_argument(
        "--allowed-namespace",
        action="append",
        dest="allowed_namespaces",
        default=None,
        help="Restrict the tag target owner to this namespace (repeatable). When "
        f"omitted, falls back to {ALLOWED_NAMESPACES_ENV_VAR} (comma-separated); "
        "when neither is set, no namespace restriction is enforced.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    token_provider: TokenProvider | None = None,
    authority_provider: AuthorityProvider | None = None,
    opener=None,
    identity_provider=None,
) -> int:
    """CLI entrypoint; returns the exit code and never calls sys.exit itself.

    `token_provider`, `authority_provider`, `opener` and `identity_provider` are
    injection points for tests and for a deployment wiring its own providers;
    each defaults to the real path.
    """
    if argv is None:
        argv = sys.argv[1:]

    if any(arg in ("--help", "-h") for arg in argv):
        _build_arg_parser().print_help()
        return EXIT_OK

    try:
        args = _build_arg_parser().parse_args(argv)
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
    except TagReleaseError as exc:
        print(f"tag-release: {exc}", file=sys.stderr)
        return exc.code
    except MergeUsageError as exc:
        print(f"tag-release: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except CallerBindingError as exc:
        print(f"tag-release: {exc}", file=sys.stderr)
        return EXIT_CALLER_INVOKER_MISMATCH


def _run(
    args: argparse.Namespace,
    *,
    token_provider: TokenProvider | None,
    authority_provider: AuthorityProvider | None,
    opener,
    identity_provider=None,
) -> int:
    try:
        owner, repo = parse_owner_repo(args.repo)
    except RemoteResolutionError as exc:
        raise MergeUsageError(str(exc)) from exc
    if args.annotated and not args.message:
        raise MergeUsageError("--annotated requires a non-empty --message")
    if args.message is not None and not args.annotated:
        raise MergeUsageError("--message is only meaningful with --annotated")

    # The role is bound to the attested identity before any I/O, exactly as on
    # loadout-merge and loadout-close-pr.
    resolve_identity_fn = identity_provider if identity_provider is not None else _resolve_identity
    try:
        attested_identity = _resolve_for_binding(
            caller_explicit=args.role is not None,
            caller=args.role or DEFAULT_ROLE,
            resolve_identity_fn=resolve_identity_fn,
        )
    except AttestationError as exc:
        _fail(f"attested-identity resolution FAILED -- {exc}", EXIT_CALLER_INVOKER_MISMATCH)
    role = args.role if args.role is not None else attested_identity.subject
    bind_caller(role, caller_explicit=True, identity=attested_identity)
    # Only now, so that a refused caller has no file read for it.
    product_version, last_version, text = _given_for_the_rules(args)

    git_host_base = _resolve_git_host_base(args.git_host_base_url)

    # 1. Namespace guard — first, before any credential or network call.
    allowed_namespaces = resolve_allowed_namespaces(
        frozenset(args.allowed_namespaces) if args.allowed_namespaces else None
    )
    try:
        check_namespace_allowed(owner, repo, allowed_namespaces=allowed_namespaces)
    except NamespaceDeniedError as exc:
        _fail(str(exc), EXIT_NAMESPACE_DENIED)

    # 2. Merge-authority check — fail-closed provider seam.
    provider = authority_provider or StaticRoleAuthorityProvider(
        frozenset(args.authorized_roles) if args.authorized_roles else frozenset()
    )
    try:
        check_authority(role, owner, repo, _NO_PR, provider)
    except AuthorityDeniedError as exc:
        _fail(str(exc), EXIT_AUTHORITY_DENIED)

    # Host-free refusals: the name and the commit shape.
    check_tag_arguments(args.tag, args.commit)

    # 3. Platform guard (both directions) -> credential -> host calls.
    try:
        host = _resolve_tag_host(
            args.platform,
            owner=owner,
            repo=repo,
            role=role,
            git_host_base=git_host_base,
            token_provider=token_provider,
            opener=opener,
        )
    except PlatformMismatchError as exc:
        _fail(str(exc), EXIT_WRONG_PLATFORM)

    # 4. Host-backed refusals, all before any write.
    try:
        default_branch = host.get_default_branch()
        if not host.commit_reachable(args.commit, default_branch):
            _fail(
                f"commit {args.commit!r} is not on the history of the default branch "
                f"{default_branch!r} of {owner}/{repo}",
                EXIT_COMMIT_OFF_DEFAULT_BRANCH,
            )
        if host.tag_exists(args.tag):
            _fail(f"tag {args.tag!r} already exists in {owner}/{repo}", EXIT_TAG_EXISTS)
        if args.last_version is None:
            last_version = release_check.newest_of_channel(
                host.list_tags(), args.channel or release_check.channel_of(args.tag)
            )
    except GateFactUnavailableError as exc:
        _fail(str(exc), EXIT_HOST_FACT_UNAVAILABLE)

    # 5. The release rules, on everything at once.
    verdict = release_check.judge(
        args.tag,
        product_version=product_version,
        channel=args.channel,
        last_version=last_version,
        # The host has just said that the tag is not there.
        existing_tags=(),
        text=text,
        limit=args.limit,
    )
    if verdict.faults:
        _fail(
            f"not in order, nothing written: "
            f"{'; '.join(message for _rule, message in verdict.faults)}",
            EXIT_NOT_IN_ORDER,
        )

    annotated = bool(args.annotated)
    plan = {
        "repo": f"{owner}/{repo}",
        "tag": args.tag,
        "commit": args.commit,
        "annotated": annotated,
        "default_branch": default_branch,
        "platform": args.platform,
        "not_checked": [rule for rule, _reason in verdict.not_checked],
    }
    if args.dry_run:
        print(
            f"tag-release: dry run -- would create {'annotated ' if annotated else ''}tag "
            f"{args.tag!r} at {args.commit} on the default branch {default_branch!r} of "
            f"{owner}/{repo}; nothing written",
            file=sys.stderr,
        )
        print(json.dumps({**plan, "dry_run": True, **provider_fields(attested_identity)}))
        return EXIT_OK

    # 6. Create, then read back.
    print(
        f"tag-release: creating tag {args.tag!r} at {args.commit} in {owner}/{repo} "
        f"(platform={args.platform!r})",
        file=sys.stderr,
    )
    try:
        response_id = host.create_tag(args.tag, args.commit, args.message if annotated else None)
    except tag_backend.TagHostUnsupportedError as exc:
        _fail(str(exc), EXIT_HOST_UNSUPPORTED)
    except MergeExecutionError as exc:
        _fail(str(exc), EXIT_TAG_CREATE_FAILED)

    readback = _read_back(host, args.tag, args.commit)
    if not readback.verified:
        _fail(
            f"post-create readback FAILED for tag {args.tag!r} in {owner}/{repo} -- "
            f"{readback.detail.get('reason', '')} The create call reported success; "
            f"this independent re-read could not confirm it.",
            EXIT_TAG_READBACK_FAILED,
        )
    print(f"tag-release: readback CONFIRMED -- {args.tag!r} resolves to {args.commit}", file=sys.stderr)
    print(
        json.dumps(
            {
                **plan,
                "dry_run": False,
                "readback_sha": readback.detail["readback_sha"],
                "platform_response_id": response_id,
                READBACK_ENVELOPE_KEY: readback.to_dict(),
                **provider_fields(attested_identity),
            }
        )
    )
    return EXIT_OK


def _given_for_the_rules(args: argparse.Namespace) -> tuple[str | None, str | None, str | None]:
    """The product version, last version and text the caller gave for the release
    rules, refused here when they are unusable: before any credential or call."""
    none = release_check.NONE
    if args.product_version == "" or args.last_version == "":
        raise MergeUsageError(f"an empty value was given; for what does not exist, say {none}")
    last_version = None if args.last_version in (None, none) else args.last_version
    if last_version is not None and not release_check.is_version(last_version):
        raise MergeUsageError(f"--last-version {last_version!r} is no semantic version")
    if args.limit < 1:
        raise MergeUsageError("--limit has to be a positive number")
    try:
        text = release_check.read_text(args.text) if args.text else None
    except ValueError as exc:
        raise MergeUsageError(str(exc)) from exc
    except release_check.UnreadableInputError as exc:
        _fail(str(exc), EXIT_TEXT_UNREADABLE)
    product_version = None if args.product_version == none else args.product_version
    return product_version, last_version, text


def _read_back(host: tag_backend.TagHost, tag: str, commit: str) -> Readback:
    """Re-read the tag and confirm it resolves to *commit*. Never raises."""
    try:
        resolved = host.tag_commit(tag)
    except GateFactUnavailableError as exc:
        return Readback(False, READBACK_SOURCE_READ_UNAVAILABLE, {"reason": str(exc)})
    if resolved != commit:
        return Readback(
            False,
            READBACK_SOURCE_VERIFY_FAILED,
            {
                "reason": (
                    f"tag {tag!r} resolves to {resolved!r}, expected {commit!r}."
                ),
                "readback_sha": resolved,
            },
        )
    return Readback(True, READBACK_SOURCE_API_GET, {"readback_sha": resolved})


if __name__ == "__main__":
    sys.exit(main())
