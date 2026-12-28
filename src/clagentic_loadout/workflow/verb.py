"""workflow.verb -- ``clagentic-loadout workflow-dispatch``.

Start a named GitHub workflow on a ref of the repository a checkout belongs to,
with the credential of the calling role, and report the run the host names.

It is not enabled unless the checkout's own repo config lists the workflow and
the ref (see ``workflow.allowlist``). Each check refuses before the next one
runs: arguments, caller binding, origin, list, credential, then one request.

No message quotes another module's error text, the origin URL, or the value of
an input. Exit codes are in ``workflow.exits``.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
from pathlib import Path
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.ci.backend import clean_message
from clagentic_loadout.git_origin import OriginBindingError, read_origin_target
from clagentic_loadout.platform_detect import PLATFORM_GITHUB
from clagentic_loadout.transport.attestation import AttestationError
from clagentic_loadout.transport.attestation import resolve_bound_identity as _resolve_identity
from clagentic_loadout.transport.caller_binding import (
    CallerBindingError,
    bind_caller,
    describe_omitted_caller_behavior,
    resolve_for_binding,
)
from clagentic_loadout.transport.credential_provider import DEFAULT_ROLE, TokenProvider
from clagentic_loadout.transport.credential_provider import resolve_token as _resolve_token
from clagentic_loadout.transport.github_client import GITHUB_API_BASE, request_json
from clagentic_loadout.transport.provider_config import resolve_platform_provider
from clagentic_loadout.workflow import exits
from clagentic_loadout.workflow.allowlist import (
    CONFIG_KEY,
    WORKFLOW_FILE_RE,
    AllowlistError,
    read_allowlist,
)

_PROG = "clagentic-loadout workflow-dispatch"
_GITHUB_HOST = "github.com"
_REQUIRED_PERMISSION = "actions: write"
_RUN_NOT_NAMED_NOTE = "the host accepted the request but did not name the run it started"


class _Refused(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse quotes stray arguments, which may be input values.
        if not message.startswith("the following arguments are required"):
            message = "the arguments could not be parsed; see --help"
        self.print_usage(sys.stderr)
        print(f"{_PROG}: {message}", file=sys.stderr)
        raise SystemExit(exits.EXIT_USAGE)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=_PROG,
        allow_abbrev=False,
        description=(
            f"{_PROG} -- start a named GitHub workflow on a ref of the repository the "
            f"checkout belongs to, and report the run's id and URL. It is not enabled unless "
            f"the checkout's repo config lists the workflow and the ref under {CONFIG_KEY!r}."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            f"  {_PROG} --caller some-role \\\n"
            "      --workflow build.yml --ref main --input channel=stable\n"
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"{_PROG} {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    parser.add_argument(
        "--caller", default=None,
        help="Role whose credential is used. It must match this process's own attested "
        "invoking identity or the call is refused before any request. "
        f"{describe_omitted_caller_behavior()}",
    )
    parser.add_argument("--workflow", required=True, help="Workflow file name, such as build.yml.")
    parser.add_argument("--ref", required=True, help="Branch or tag to run the workflow on.")
    parser.add_argument(
        "--input", action="append", default=[], metavar="KEY=VALUE", dest="inputs",
        help="A workflow input, passed on as given and never printed (repeatable).",
    )
    parser.add_argument(
        "--repo-path", default=None,
        help="A directory in the checkout; its origin remote names the repository and its "
        "config holds the list. Default: the current directory.",
    )
    return parser


def _parse_inputs(pairs: list[str]) -> dict[str, str]:
    inputs: dict[str, str] = {}
    for position, pair in enumerate(pairs, start=1):
        key, separator, value = pair.partition("=")
        if not separator or not key:
            raise _Refused(exits.EXIT_USAGE, f"--input number {position} is not KEY=VALUE")
        if key in inputs:
            raise _Refused(exits.EXIT_USAGE, f"--input number {position} repeats a key")
        inputs[key] = value
    return inputs


def _bind(requested: str | None, identity_provider) -> str:
    try:
        attested = resolve_for_binding(
            caller_explicit=requested is not None,
            caller=requested or DEFAULT_ROLE,
            resolve_identity_fn=identity_provider or _resolve_identity,
        )
        caller = requested if requested is not None else attested.subject
        bind_caller(caller, caller_explicit=True, identity=attested)
    except (AttestationError, CallerBindingError):
        raise _Refused(
            exits.EXIT_CALLER_INVOKER_MISMATCH,
            f"--caller {requested!r} could not be bound to the attested invoking identity",
        ) from None
    return caller


def _target(repo_path: str | None):
    tree = repo_path or str(Path.cwd())
    try:
        target = read_origin_target(tree)
    except OriginBindingError:
        raise _Refused(
            exits.EXIT_ORIGIN_REFUSED,
            f"no {_GITHUB_HOST} repository can be read from the origin remote of the "
            f"checkout at {tree!r}",
        ) from None
    if target.host != _GITHUB_HOST:
        raise _Refused(
            exits.EXIT_ORIGIN_REFUSED,
            f"the origin of the checkout at {tree!r} is on host {target.host!r}, not "
            f"{_GITHUB_HOST!r}",
        )
    return target


def _require_listed(top_level: str, workflow: str, ref: str) -> None:
    try:
        path, listed = read_allowlist(top_level)
    except AllowlistError as exc:
        raise _Refused(exits.EXIT_ALLOWLIST_INVALID, str(exc)) from None
    if not listed:
        raise _Refused(
            exits.EXIT_NOT_ENABLED,
            f"starting workflows is not enabled for this repository; the list that would "
            f"enable it is the key {CONFIG_KEY!r} in {path}",
        )
    if ref not in listed.get(workflow, ()):
        raise _Refused(
            exits.EXIT_NOT_LISTED,
            f"{CONFIG_KEY} in {path} does not list workflow {workflow!r} with ref {ref!r}",
        )


def _host_words(body: Any, token: str, inputs: dict[str, str]) -> str:
    message = body.get("message") if isinstance(body, dict) else body
    if not isinstance(message, str):
        return ""
    # A host may quote an input back. Longest first, and before the cut, so no
    # part of a value survives.
    for value in sorted({v.strip() for v in inputs.values()} | {token}, key=len, reverse=True):
        if value:
            message = message.replace(value, "[redacted]")
    return clean_message(message, token)


def _dispatch(
    slug: str, workflow: str, ref: str, inputs: dict[str, str], *, caller: str, token: str, opener
) -> tuple[int, Any]:
    payload: dict[str, Any] = {"ref": ref, "return_run_details": True}
    if inputs:
        payload["inputs"] = inputs
    where = f"starting {workflow!r} on ref {ref!r} of {slug}"
    try:
        status, body = request_json(
            "POST", f"{GITHUB_API_BASE}/repos/{slug}/actions/workflows/{workflow}/dispatches",
            token, payload, parse_mode="content_type", opener=opener,
        )
    except (OSError, ValueError, http.client.HTTPException):
        raise _Refused(
            exits.EXIT_HOST_ERROR,
            f"{where}: no answer could be read from the host; the workflow may or may not "
            f"have started",
        ) from None
    if status in (200, 204):
        return status, body
    said = _host_words(body, token, inputs)
    failure = f"{where} failed: the host answered {status}" + (f": {said}" if said else "")
    if status == 403:
        raise _Refused(
            exits.EXIT_FORBIDDEN,
            f"{failure}. The credential of role {caller!r} may not start workflows "
            f"(GitHub permission {_REQUIRED_PERMISSION}).",
        )
    raise _Refused(exits.EXIT_HOST_ERROR, failure)


def _run_of(body: Any) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    run_id, url = body.get("workflow_run_id"), body.get("html_url")
    if type(run_id) is not int or not isinstance(url, str) or not url:
        return None
    return {"id": run_id, "url": url}


def _run(args: argparse.Namespace, *, token_provider, opener, identity_provider) -> None:
    if not WORKFLOW_FILE_RE.match(args.workflow):
        raise _Refused(exits.EXIT_USAGE, "--workflow must be a workflow file name, with no path")
    if not args.ref:
        raise _Refused(exits.EXIT_USAGE, "--ref must not be empty")
    inputs = _parse_inputs(args.inputs)
    caller = _bind(args.caller, identity_provider)
    target = _target(args.repo_path)
    _require_listed(target.top_level, args.workflow, args.ref)
    try:
        provider = token_provider or resolve_platform_provider(PLATFORM_GITHUB)
        token = _resolve_token(caller, provider, repo=target.slug)
    except ValueError:
        raise _Refused(
            exits.EXIT_TOKEN_FETCH_FAILED,
            f"no credential could be resolved for role {caller!r} and {target.slug}",
        ) from None
    status, body = _dispatch(
        target.slug, args.workflow, args.ref, inputs, caller=caller, token=token, opener=opener
    )
    run = _run_of(body)
    print(json.dumps({
        "platform": PLATFORM_GITHUB, "repo": target.slug, "workflow": args.workflow,
        "ref": args.ref, "status": status, "run": run,
        "note": None if run else _RUN_NOT_NAMED_NOTE,
    }))


def main(
    argv: list[str] | None = None,
    *,
    token_provider: TokenProvider | None = None,
    opener=None,
    identity_provider=None,
) -> int:
    """Returns the exit code. The keyword arguments are injection points."""
    try:
        args = _build_arg_parser().parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code
    try:
        _run(args, token_provider=token_provider, opener=opener, identity_provider=identity_provider)
    except _Refused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return exc.code
    return exits.EXIT_OK
