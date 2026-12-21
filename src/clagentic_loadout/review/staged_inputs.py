"""review.staged_inputs — the `stage-inputs` subcommand of `loadout-review`, and the read
side `post` runs on what it staged.

`post` runs outside the reviewer's shell sandbox, so a file path named on its command
line is read with no sandbox read bound. It therefore takes none: the review's input
files are staged in two steps. `stage-inputs` runs inside the sandbox (it is not a gate
verb, so the sandbox's read bounds apply to what it can copy): it binds the caller,
copies each named file byte for byte under a fixed name into a staging directory it
computes (never one the caller chooses), and writes a manifest of each copy's size and
sha256. `post` then opens only that computed directory. It takes every entry from one
opened descriptor that is checked (regular file, no symlink, one link, owned by the
effective user) before a byte is read, and checks the bytes against the manifest.

The seven inputs and the fixed name each is staged under::

    findings             --findings
    dropped              --dropped
    scanner_input        --scanner-input
    spec_coverage        --spec-coverage
    reject_justification --reject-justification-file
    state                --state-file
    resolved_findings    --resolved-findings

Exit codes of `stage-inputs`: 0 staged; 64 refused (an unusable --repo or --pr, a file
that is missing, unreadable or not a regular file, or no --findings), with nothing
written; 7 the caller is not the attested identity.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from clagentic_loadout._version import get_version
from clagentic_loadout.identity.delivery import add_identity_dir_argument
from clagentic_loadout.review.keep_evidence_verb import (
    EXIT_OK,
    Refused,
    check_repo,
    refuse,
)
from clagentic_loadout.review.stage_evidence_verb import (
    NotKept,
    read_staged_set,
    stage_files,
)
from clagentic_loadout.transport.body_env import resolve_staging_dir

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = 1
STAGE_COMMAND = "loadout-review stage-inputs"
_FILE_MODE = 0o600


@dataclass(frozen=True)
class StagedInput:
    """One review input: the fixed name it is staged under, the flag that names it on
    `stage-inputs`, and the argparse attribute that flag fills."""

    name: str
    flag: str
    dest: str


INPUTS: tuple[StagedInput, ...] = (
    StagedInput("findings", "--findings", "findings"),
    StagedInput("dropped", "--dropped", "dropped"),
    StagedInput("scanner_input", "--scanner-input", "scanner_input"),
    StagedInput("spec_coverage", "--spec-coverage", "spec_coverage"),
    StagedInput("reject_justification", "--reject-justification-file", "reject_justification_file"),
    StagedInput("state", "--state-file", "state_file"),
    StagedInput("resolved_findings", "--resolved-findings", "resolved_findings"),
)
_BY_NAME = {item.name: item for item in INPUTS}


class StagedInputError(Exception):
    """A staged input is absent or failed a check. Carries the input (or the staging
    directory) as `entry` and the failed `check`."""

    def __init__(self, entry: str, check: str) -> None:
        super().__init__(f"staged input {entry!r} {check}; stage the inputs again with {STAGE_COMMAND}")
        self.entry = entry
        self.check = check


def staged_inputs_dir(
    caller: str, repo: str, pr: int, *, env: dict[str, str] | None = None
) -> Path:
    """The directory the inputs for (*caller*, *repo*, *pr*) are staged in, beside the
    staged review body. Each key part is percent-encoded and the parts are joined with
    '+', which the encoding escapes, so two keys never share a name and no part can add
    a path separator."""
    key = "+".join(("inputs", quote(caller, safe=""), quote(repo, safe=""), f"pr{pr}"))
    return resolve_staging_dir(env=env) / key


def named_path_refusal(args: argparse.Namespace) -> str | None:
    """The usage error for a `post` that was given a path for any staged input, or
    None when it was given none. Nothing is read from such a path."""
    given = [item.flag for item in INPUTS if getattr(args, item.dest, None) is not None]
    if not given:
        return None
    return (
        f"{', '.join(given)} no longer name a file on `post`: it reads its input files only "
        f"from the set staged for this caller, repository and pull request. Run {STAGE_COMMAND} "
        "with the same file flags first, then run `post` without them"
    )


def add_stage_inputs_parser(
    subparsers: Any, *, caller_help: str, resolved_help: str
) -> None:
    stage = subparsers.add_parser(
        "stage-inputs",
        help="Stage the files a `post` reads, under fixed names, for that post.",
        description="Copies each named file, byte for byte, under its fixed name "
        "(findings, dropped, scanner_input, spec_coverage, reject_justification, state, "
        "resolved_findings) into a staging directory computed from the bound caller, --repo "
        "and --pr (mode 0700, files 0600), with a manifest of each copy's size and sha256, "
        "replacing any earlier staged set for the same key as a whole. `loadout-review post` "
        "for the same caller, repository and pull request reads these inputs only from that "
        "set, and refuses one that is missing or does not match its manifest. A missing or "
        "unreadable file, a file that is not a regular file, or no --findings writes nothing "
        "(exit 64). Prints one JSON object. Offline: no host read; the caller is bound to the "
        "attested identity before any file is read.",
    )
    stage.add_argument("--caller", default=argparse.SUPPRESS, help=caller_help)
    add_identity_dir_argument(stage)
    stage.add_argument("--repo", required=True, help="OWNER/NAME of the pull request.")
    stage.add_argument("--pr", required=True, type=int, help="Pull request number.")
    stage.add_argument(
        "--findings",
        default=None,
        help="Findings file: the merged output of `run`, or a JSON array of findings (then "
        "`post --head-sha` is required). Required.",
    )
    stage.add_argument(
        "--state-file",
        default=None,
        help="JSON object with the structured findings state to carry in the verdict fence: "
        "'findings_open' (id, rule_id, head), 'supersedes' (comment id), 'cleared_claims' "
        "(id, head, evidence) and 'scanners_run' (scanner, status, reason). Rendered by the "
        "tool inside the fence, never as body text; every field is optional.",
    )
    stage.add_argument(
        "--dropped",
        default=None,
        help="JSON file listing the candidate findings the reviewer examined and dropped: an "
        "array (or an object with a 'dropped' array) of objects with 'file', 'line', "
        "'rule_id', 'message' and 'reason', and optionally 'read_at'. Shown in a 'Dropped "
        "candidates' section, counted in the verdict header, and copied into the fence.",
    )
    stage.add_argument(
        "--scanner-input",
        default=None,
        help="JSON file of scanner results for the reviewed head (see the scanner input "
        "schema): per scanner its status and its hits. `post` decides, from the pull "
        "request's diff at the reviewed head, whether each hit is on a line the change adds. "
        "Cannot be combined with a scanners_run entry in --state-file.",
    )
    stage.add_argument("--resolved-findings", default=None, help=resolved_help)
    stage.add_argument(
        "--spec-coverage",
        default=None,
        help="JSON array marking each acceptance criterion of the `post --spec-hash` spec as "
        'met or unmet: [{"criterion": "<id>", "status": "met"|"unmet"}, ...]. It must name '
        "every criterion of the spec exactly once.",
    )
    stage.add_argument(
        "--reject-justification-file",
        default=None,
        metavar="PATH",
        help="The reason to reject the spec's docs-only justification, read from this UTF-8 "
        "file (one trailing newline removed), so the text never travels on a command line. "
        "The file is the one `apply-drops --reject-reason-out` writes.",
    )
    stage.add_argument(
        "--version",
        action="version",
        version=f"loadout-review {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )


def _read_source(flag: str, raw: str) -> bytes:
    """The bytes of one named file, from one opened descriptor that is checked to be a
    regular file."""
    path = Path(raw).expanduser()
    try:
        with open(path, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise Refused(f"{flag} {str(path.resolve())!r} is not a regular file")
            return handle.read()
    except OSError as exc:
        raise Refused(f"cannot read {flag} {str(path.resolve())!r}: {exc}") from exc


def _manifest(
    files: Mapping[str, bytes], *, caller: str, repo: str, pr: int
) -> dict[str, Any]:
    return {
        "schema": MANIFEST_SCHEMA,
        "caller": caller,
        "repo": repo,
        "pr": pr,
        "files": {
            name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()
        },
    }


def run_stage_inputs(
    args: argparse.Namespace, *, caller: str, env: dict[str, str] | None = None
) -> int:
    """*caller* is the identity-bound caller; *env* roots the staging directory in the
    verified delivery directory, as `post` roots its own."""
    try:
        repo = check_repo(args.repo)
        if args.pr <= 0:
            raise Refused(f"--pr must be a positive integer, got {args.pr!r}")
        if args.findings is None:
            raise Refused("--findings is required: a post is built from a findings file")
        files = {
            item.name: _read_source(item.flag, getattr(args, item.dest))
            for item in INPUTS
            if getattr(args, item.dest) is not None
        }
        manifest = _manifest(files, caller=caller, repo=repo, pr=args.pr)
        directory = staged_inputs_dir(caller, repo, args.pr, env=env)
        try:
            stage_files(
                directory,
                {**files, MANIFEST_NAME: json.dumps(manifest, sort_keys=True).encode("utf-8")},
            )
        except OSError as exc:
            raise Refused(
                f"cannot stage the inputs under {str(directory.parent)!r} "
                f"(errno {exc.errno}): {exc}"
            ) from exc
    except Refused as exc:
        return refuse(str(exc))
    print(
        json.dumps(
            {
                "result": "staged",
                "directory": str(directory),
                "files": [
                    {"name": name, **entry} for name, entry in manifest["files"].items()
                ],
            }
        )
    )
    return EXIT_OK


def _verified_files(
    files: dict[str, bytes], *, caller: str, repo: str, pr: int
) -> dict[str, bytes]:
    """*files*, the whole staged set, minus its manifest, once every entry matches it."""
    raw = files.pop(MANIFEST_NAME, None)
    if raw is None:
        raise StagedInputError(MANIFEST_NAME, "is missing")
    try:
        manifest = json.loads(raw.decode("utf-8"))
        listed = manifest["files"]
        bound = (manifest["schema"], manifest["caller"], manifest["repo"], manifest["pr"])
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise StagedInputError(MANIFEST_NAME, f"is not a staged-inputs manifest ({exc})") from exc
    if bound != (MANIFEST_SCHEMA, caller, repo, pr) or not isinstance(listed, dict):
        raise StagedInputError(MANIFEST_NAME, "is for another caller, repository or pull request")
    for name in sorted(set(files) | set(listed)):
        if name not in _BY_NAME:
            raise StagedInputError(name, "is not a review input")
        if name not in files:
            raise StagedInputError(name, "is listed in the manifest but not staged")
        entry = listed.get(name)
        if not isinstance(entry, dict):
            raise StagedInputError(name, "is staged but not listed in the manifest")
        if entry.get("sha256") != hashlib.sha256(files[name]).hexdigest() or entry.get(
            "bytes"
        ) != len(files[name]):
            raise StagedInputError(name, "does not match its manifest entry (changed after staging)")
    if "findings" not in files:
        raise StagedInputError("findings", "is not staged")
    return files


def load_staged_inputs(
    caller: str, repo: str, pr: int, *, env: dict[str, str] | None = None
) -> dict[str, bytes]:
    """The staged inputs (fixed name to bytes) for (*caller*, *repo*, *pr*), each read
    from one opened descriptor and matched to the manifest. Raises StagedInputError,
    naming the input, when nothing is staged or any check fails."""
    directory = staged_inputs_dir(caller, repo, pr, env=env)
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise StagedInputError(str(directory), "holds nothing: no inputs are staged") from exc
    except OSError as exc:
        raise StagedInputError(
            str(directory), f"is not a plain directory that can be opened (errno {exc.errno})"
        ) from exc
    try:
        try:
            files = read_staged_set(dir_fd, directory, os.geteuid())
        except NotKept as exc:
            raise StagedInputError(exc.entry, exc.check) from exc
        except OSError as exc:
            raise StagedInputError(
                str(directory), f"cannot be listed (errno {exc.errno})"
            ) from exc
    finally:
        os.close(dir_fd)
    return _verified_files(files, caller=caller, repo=repo, pr=pr)


def remove_staged_inputs(
    caller: str, repo: str, pr: int, *, env: dict[str, str] | None = None
) -> None:
    """Remove the set staged for (*caller*, *repo*, *pr*), as a posted review's staged
    body is removed, so the next post for the pull request cannot read this one's inputs.
    A set that cannot be removed is left in place: the next `stage-inputs` replaces it."""
    shutil.rmtree(staged_inputs_dir(caller, repo, pr, env=env), ignore_errors=True)


@contextlib.contextmanager
def materialized(inputs: Mapping[str, bytes]) -> Iterator[dict[str, Path]]:
    """Write the verified bytes of *inputs* into a private directory of this process
    (mode 0700, files 0600, removed on exit) and yield each input's path. The paths are
    ours, never the caller's, so the readers that take a path never reopen anything a
    caller can swap."""
    with tempfile.TemporaryDirectory(prefix="loadout-review-inputs-") as scratch:
        paths: dict[str, Path] = {}
        for name, data in inputs.items():
            path = Path(scratch) / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _FILE_MODE)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            paths[name] = path
        yield paths


def apply_paths(args: argparse.Namespace, paths: Mapping[str, Path]) -> None:
    """Point each input's argparse attribute at its materialized path (None when it was
    not staged), so the readers behind `post` see the staged copy and nothing else."""
    for item in INPUTS:
        path = paths.get(item.name)
        setattr(args, item.dest, str(path) if path is not None else None)


__all__ = [
    "INPUTS",
    "MANIFEST_NAME",
    "STAGE_COMMAND",
    "StagedInput",
    "StagedInputError",
    "add_stage_inputs_parser",
    "apply_paths",
    "load_staged_inputs",
    "materialized",
    "named_path_refusal",
    "remove_staged_inputs",
    "run_stage_inputs",
    "staged_inputs_dir",
]
