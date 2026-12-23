"""review.keep_evidence_verb — the `keep-evidence` subcommand of `loadout-review`.

Copies the files a review was built from under the review evidence store
(verdict_record.review_evidence), filed by the id of the comment the review
landed as. Only the comment ids on the bound caller's own review records at the head
can be kept: the id is given and must be one of them, or is the newest. Offline: it
reads no host, but the caller is bound to the attested identity before any file or
store is touched (exit 7 on a mismatch), so a caller can replace evidence only for a
review it posted. It never refuses a review or a verdict; the only refusal is of an
unusable input, exit 64, with nothing written.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.artifact_store import StoreError
from clagentic_loadout.identity.delivery import add_identity_dir_argument
from clagentic_loadout.review.atomic_io import PRIVATE_FILE_MODE
from clagentic_loadout.review.withheld import holds_withheld_text
from clagentic_loadout.verdict_record.record import is_full_sha
from clagentic_loadout.verdict_record.review_evidence import (
    describe_files,
    keep_files,
    review_evidence_root,
)
from clagentic_loadout.verdict_record.review_record import (
    COMMENT_ID_RE,
    find_review_records,
    review_records_root,
)

EXIT_OK = 0
EXIT_REFUSED = 64

#: One path segment of a repository slug. '.' and '..' match this shape and are
#: refused by name; a leading dot is allowed (an org profile repository).
_NAME_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_RESERVED_NAMES = (".", "..")


def add_keep_evidence_parser(subparsers: Any, *, caller_help: str) -> None:
    keep = subparsers.add_parser(
        "keep-evidence",
        help="Keep a review's files under the id of the comment it landed as.",
        description="Copies each --file, byte for byte, to <review evidence root>/<head sha>/"
        "<comment id>/<file name>. The comment id must be on one of the bound caller's own "
        "review records `post` wrote for this repository and pull request at --head-sha: "
        "without --comment-id it is the newest such record, with it a comment id that is not "
        "on one of them is refused. Run again for the same comment it replaces the earlier "
        "copy as a whole, and the earlier copy survives any failure of the replacement. A "
        "missing or unreadable file, two files with one name, or no matching review record "
        "writes nothing (exit 64). Prints one JSON object. Offline: no host read; the caller "
        "is bound to the attested identity before any file or store is touched.",
    )
    keep.add_argument("--caller", default=argparse.SUPPRESS, help=caller_help)
    add_identity_dir_argument(keep)
    keep.add_argument("--repo", required=True, help="OWNER/NAME of the pull request.")
    keep.add_argument("--pr", required=True, type=int, help="Pull request number.")
    keep.add_argument("--head-sha", required=True, help="The full head SHA that was reviewed.")
    keep.add_argument(
        "--role",
        default=None,
        help="Kept for compatibility. When given it must equal the bound caller; when "
        "omitted it is the bound caller.",
    )
    keep.add_argument(
        "--comment-id",
        default=None,
        help="The comment id (decimal digits) of one of the bound caller's own review "
        "records at --head-sha. When omitted it is read from the newest such record.",
    )
    keep.add_argument(
        "--file",
        action="append",
        required=True,
        default=None,
        dest="files",
        metavar="PATH",
        help="A file to keep. Repeatable; the file names must differ.",
    )
    keep.add_argument(
        "--version",
        action="version",
        version=f"loadout-review {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )


class Refused(Exception):
    """An input is unusable; nothing was written. Shared with `stage-evidence`."""


def refuse(message: str) -> int:
    print(f"loadout-review: {message}", file=sys.stderr)
    return EXIT_REFUSED


def check_repo(value: str) -> str:
    parts = value.strip().split("/")
    if len(parts) != 2 or not all(
        part and _NAME_RE.match(part) and part not in _RESERVED_NAMES for part in parts
    ):
        raise Refused(
            f"--repo must be OWNER/NAME with each part made of letters, digits, '.', '_' or "
            f"'-' and neither part '.' or '..', got {value!r}"
        )
    return "/".join(parts)


def check_target(repo_value: str, pr: int, head_sha: str) -> str:
    """The checked ``owner/name`` of *repo_value*; *pr* and *head_sha* are checked too."""
    repo = check_repo(repo_value)
    if pr <= 0:
        raise Refused(f"--pr must be a positive integer, got {pr!r}")
    if not is_full_sha(head_sha):
        raise Refused(
            f"--head-sha must be a full commit sha (40 or 64 lowercase hex digits), got "
            f"{head_sha!r}"
        )
    return repo


def read_files(paths: list[str]) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    named: dict[str, str] = {}
    for raw in paths:
        path = Path(raw).expanduser()
        if path.name in ("", ".", ".."):
            raise Refused(f"--file {raw!r} does not name a file")
        resolved = str(path.resolve())
        if path.name in named:
            raise Refused(
                f"two --file values have the file name {path.name!r}: {named[path.name]!r} "
                f"and {resolved!r}"
            )
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise Refused(f"cannot read --file {resolved!r}: {exc}") from exc
        named[path.name] = resolved
        files[path.name] = data
    return files


def _comment_id(
    args: argparse.Namespace, repo: str, caller: str, config_root
) -> tuple[str, str, bool]:
    """The comment to keep under, where its id came from, and whether its record
    states that the review withheld or settled a candidate."""
    if args.comment_id is not None and COMMENT_ID_RE.match(args.comment_id) is None:
        raise Refused(f"--comment-id must be decimal digits, got {args.comment_id!r}")
    root = review_records_root(config_root=config_root)
    try:
        records = find_review_records(root, head=args.head_sha, repo=repo, pr=args.pr, role=caller)
    except StoreError as exc:
        raise Refused(str(exc)) from exc
    if args.comment_id is None:
        if not records:
            raise Refused(
                f"no review record under {str(root)!r} for repo {repo!r}, pr {args.pr}, role "
                f"{caller!r} at head {args.head_sha}; post the review first"
            )
        return records[0]["comment_id"], "review record", "withheld" in records[0]
    matching = [record for record in records if record["comment_id"] == args.comment_id]
    if not matching:
        raise Refused(
            f"--comment-id {args.comment_id!r} is not on a review record of caller {caller!r} "
            f"for repo {repo!r}, pr {args.pr} at head {args.head_sha} under {str(root)!r}; "
            f"evidence is kept only for a review this caller posted"
        )
    return args.comment_id, "argument", any("withheld" in record for record in matching)


def run_keep_evidence(args: argparse.Namespace, *, caller: str, config_root=None) -> int:
    """*caller* is the identity-bound caller; the review records it owns are the only
    comments whose evidence is written."""
    try:
        repo = check_target(args.repo, args.pr, args.head_sha)
        if args.role is not None and args.role != caller:
            raise Refused(
                f"--role {args.role!r} differs from the bound caller {caller!r}; evidence is "
                f"kept only for the caller's own reviews"
            )
        files = read_files(args.files)
        comment_id, source, private = _comment_id(args, repo, caller, config_root)
        private = private or holds_withheld_text(files.values())
        mode = {"mode": PRIVATE_FILE_MODE} if private else {}
        directory = keep_files(
            review_evidence_root(config_root=config_root), args.head_sha, comment_id, files, **mode
        )
    except (Refused, StoreError) as exc:
        return refuse(str(exc))
    print(
        json.dumps(
            {
                "result": "kept",
                "directory": str(directory),
                "comment_id": comment_id,
                "comment_id_source": source,
                "files": describe_files(files),
            }
        )
    )
    return EXIT_OK


__all__ = ["EXIT_OK", "EXIT_REFUSED", "add_keep_evidence_parser", "run_keep_evidence"]
