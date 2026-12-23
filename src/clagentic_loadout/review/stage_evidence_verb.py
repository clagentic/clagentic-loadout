"""review.stage_evidence_verb — the `stage-evidence` subcommand of `loadout-review`, and
the read side `post` runs on what it staged.

A reviewer's shell sandbox may grant no write root on the review evidence store, so the
files a review was built from are staged in two steps. `stage-evidence` runs inside the
sandbox: it binds the caller, copies the named files byte for byte into a staged-evidence
directory it computes (never one the caller chooses) under the staging directory the
staged review body already uses, and writes nothing under the store. `post`, which runs
outside the sandbox, then moves that set into the store under the comment id it has just
verified (``keep_staged_evidence``). Neither verb reads a path the caller names across the
sandbox boundary on `post`'s side: `post` opens only the computed directory, and takes
each entry from one opened descriptor that is checked before a byte is read.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from clagentic_loadout._version import get_version
from clagentic_loadout.artifact_store import StoreError
from clagentic_loadout.identity.delivery import add_identity_dir_argument
from clagentic_loadout.review.atomic_io import PRIVATE_FILE_MODE
from clagentic_loadout.review.keep_evidence_verb import (
    EXIT_OK,
    EXIT_REFUSED,
    Refused,
    check_target,
    read_files,
    refuse,
)
from clagentic_loadout.review.withheld import holds_withheld_text
from clagentic_loadout.transport.body_env import resolve_staging_dir
from clagentic_loadout.verdict_record.review_evidence import describe_files, keep_files

DIR_MODE = 0o700
FILE_MODE = 0o600
_READ_CHUNK = 1 << 16

RESULT_KEPT = "kept"
RESULT_NONE_STAGED = "none_staged"
RESULT_NOT_KEPT = "not_kept"


def add_stage_evidence_parser(subparsers: Any, *, caller_help: str) -> None:
    stage = subparsers.add_parser(
        "stage-evidence",
        help="Stage a review's files for `post` to keep under the comment it lands as.",
        description="Copies each --file, byte for byte, into a staged-evidence directory "
        "computed from the bound caller, --repo, --pr and --head-sha (mode 0700, files 0600), "
        "replacing any earlier staged set for the same key as a whole. Nothing is written "
        "under the review evidence store: the next `loadout-review post` for the same caller, "
        "repository, pull request and head moves the staged set into it under the id of the "
        "comment it verifies. A missing or unreadable file, two files with one name, or an "
        "unusable --repo, --pr or --head-sha writes nothing (exit 64). Prints one JSON object. "
        "Offline: no host read; the caller is bound to the attested identity before any file "
        "is read.",
    )
    stage.add_argument("--caller", default=argparse.SUPPRESS, help=caller_help)
    add_identity_dir_argument(stage)
    stage.add_argument("--repo", required=True, help="OWNER/NAME of the pull request.")
    stage.add_argument("--pr", required=True, type=int, help="Pull request number.")
    stage.add_argument("--head-sha", required=True, help="The full head SHA that was reviewed.")
    stage.add_argument(
        "--file",
        action="append",
        required=True,
        default=None,
        dest="files",
        metavar="PATH",
        help="A file to stage. Repeatable; the file names must differ.",
    )
    stage.add_argument(
        "--version",
        action="version",
        version=f"loadout-review {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )


def staged_evidence_dir(
    caller: str, repo: str, pr: int, head_sha: str, *, env: dict[str, str] | None = None
) -> Path:
    """The directory the set for (*caller*, *repo*, *pr*, *head_sha*) is staged in, beside
    the staged review body. Each key part is percent-encoded and the parts are joined with
    '+', which the encoding escapes, so two keys never share a name and no part can add a
    path separator."""
    key = "+".join(("evidence", quote(caller, safe=""), quote(repo, safe=""), f"pr{pr}", head_sha))
    return resolve_staging_dir(env=env) / key


def _write_set(fresh: Path, files: Mapping[str, bytes]) -> None:
    fresh.mkdir(mode=DIR_MODE)
    os.chmod(fresh, DIR_MODE)
    for name, data in files.items():
        fd = os.open(
            fresh / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, FILE_MODE
        )
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), FILE_MODE)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())


def _swap_in(fresh: Path, final: Path) -> None:
    try:
        earlier_mode = os.lstat(final).st_mode
    except FileNotFoundError:
        os.rename(fresh, final)
        return
    if not stat.S_ISDIR(earlier_mode):
        # A link or a file in the way is removed as itself, never followed.
        os.unlink(final)
        os.rename(fresh, final)
        return
    earlier = final.parent / f".{final.name}.{uuid.uuid4().hex}.old"
    os.rename(final, earlier)
    try:
        os.rename(fresh, final)
    except BaseException:
        os.rename(earlier, final)
        raise
    shutil.rmtree(earlier, ignore_errors=True)


def stage_files(directory: Path, files: Mapping[str, bytes]) -> None:
    """Write *files* as the whole staged set at *directory*, replacing an earlier one; the
    earlier set survives any failure. Raises OSError."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    fresh = directory.parent / f".{directory.name}.{uuid.uuid4().hex}.new"
    try:
        _write_set(fresh, files)
        _swap_in(fresh, directory)
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise


def run_stage_evidence(
    args: argparse.Namespace, *, caller: str, env: dict[str, str] | None = None
) -> int:
    """*caller* is the identity-bound caller; *env* roots the staging directory in the
    verified delivery directory, as `post` roots its own."""
    try:
        repo = check_target(args.repo, args.pr, args.head_sha)
        files = read_files(args.files)
        directory = staged_evidence_dir(caller, repo, args.pr, args.head_sha, env=env)
        try:
            stage_files(directory, files)
        except OSError as exc:
            raise Refused(
                f"cannot stage the evidence under {str(directory.parent)!r} "
                f"(errno {exc.errno}): {exc}"
            ) from exc
    except Refused as exc:
        return refuse(str(exc))
    print(
        json.dumps(
            {"result": "staged", "directory": str(directory), "files": describe_files(files)}
        )
    )
    return EXIT_OK


class NotKept(Exception):
    def __init__(self, entry: str, check: str) -> None:
        super().__init__(f"{entry}: {check}")
        self.entry = entry
        self.check = check


def _read_entry(dir_fd: int, name: str, uid: int) -> bytes:
    """The bytes of one entry of the staged directory, read from the one descriptor that
    was checked: a symlink is not followed, a special file does not block the open."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        raise NotKept(name, f"cannot be opened without following a link (errno {exc.errno})")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotKept(name, "is not a regular file")
        if info.st_nlink != 1:
            raise NotKept(name, f"has {info.st_nlink} hard links, expected 1")
        if info.st_uid != uid:
            raise NotKept(name, "is not owned by the effective user")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    except OSError as exc:
        raise NotKept(name, f"cannot be read (errno {exc.errno})")
    finally:
        os.close(fd)


def read_staged_set(dir_fd: int, directory: Path, uid: int) -> dict[str, bytes]:
    info = os.fstat(dir_fd)
    if not stat.S_ISDIR(info.st_mode):
        raise NotKept(str(directory), "is not a directory")
    if info.st_uid != uid:
        raise NotKept(str(directory), "is not owned by the effective user")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise NotKept(str(directory), "is writable by its group or others")
    names = sorted(os.listdir(dir_fd))
    if not names:
        raise NotKept(str(directory), "holds no files")
    return {name: _read_entry(dir_fd, name, uid) for name in names}


def _remove_set(dir_fd: int, directory: Path, names: list[str]) -> bool:
    try:
        for name in names:
            os.unlink(name, dir_fd=dir_fd)
        os.rmdir(directory)
    except OSError:
        return False
    return True


def keep_staged_evidence(
    directory: Path, *, evidence_root: Path, head_sha: str, comment_id: str, private: bool = False
) -> dict[str, Any]:
    """Move the set staged at *directory* into the review evidence store under
    *comment_id*, and return the ``evidence`` report of the post result: kept,
    none_staged (nothing is staged), or not_kept with the entry and the check it failed.
    All or nothing: a failed check keeps nothing and leaves the staged set in place.
    With *private*, or when the files themselves hold withheld text, every kept
    file is owner only.
    Never raises, so the evidence outcome cannot change the post's exit code."""
    uid = os.geteuid()
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {"result": RESULT_NONE_STAGED}
    except OSError as exc:
        return _not_kept(
            str(directory), f"is not a plain directory that can be opened (errno {exc.errno})"
        )
    try:
        try:
            files = read_staged_set(dir_fd, directory, uid)
        except NotKept as exc:
            return _not_kept(exc.entry, exc.check)
        except OSError as exc:
            return _not_kept(str(directory), f"cannot be listed (errno {exc.errno})")
        try:
            private = private or holds_withheld_text(files.values())
            mode = {"mode": PRIVATE_FILE_MODE} if private else {}
            kept = keep_files(evidence_root, head_sha, comment_id, files, **mode)
        except StoreError as exc:
            return _not_kept(str(evidence_root), f"evidence store refused the set: {exc}")
        return {
            "result": RESULT_KEPT,
            "directory": str(kept),
            "comment_id": comment_id,
            "files": [{"name": f["name"], "bytes": f["bytes"]} for f in describe_files(files)],
            "staged_removed": _remove_set(dir_fd, directory, list(files)),
        }
    finally:
        os.close(dir_fd)


def _not_kept(entry: str, check: str) -> dict[str, Any]:
    reason = f"{entry} {check}"
    print(f"loadout-review: staged evidence not kept: {reason}", file=sys.stderr)
    return {"result": RESULT_NOT_KEPT, "entry": entry, "check": check, "reason": reason}


__all__ = [
    "EXIT_OK",
    "EXIT_REFUSED",
    "RESULT_KEPT",
    "RESULT_NONE_STAGED",
    "RESULT_NOT_KEPT",
    "NotKept",
    "add_stage_evidence_parser",
    "keep_staged_evidence",
    "read_staged_set",
    "run_stage_evidence",
    "stage_files",
    "staged_evidence_dir",
]
