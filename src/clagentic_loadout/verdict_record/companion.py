"""verdict_record.companion — the private part of a review record.

A review record is readable by every user of the host. What a review kept out of
its comment must not be: the candidates it withheld, in full, and the reasons it
gave for settling earlier ones. They are written to a file of their own beside
the record, ``<head sha>/<comment id>.private.json``, readable by the user that
wrote it and no other from the moment it is created. The record itself states
only numbers and ids.

It is written with the store's own writer and its refusals (a symlinked head
directory, a root inside an untrusted checkout). Its name is not a record's, so
no listing or lookup of records takes it for one.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from clagentic_loadout.artifact_store import StoreError, write_into_head_dir
from clagentic_loadout.verdict_record.review_record import (
    COMMENT_ID_RE,
    review_records_kind,
    review_records_root,
)

_SUFFIX = ".private.json"
_MAX_BYTES = 8 * 1024 * 1024


class CompanionUnreadableError(StoreError):
    """The companion of a comment cannot be read; the message says why."""


def companion_name(comment_id: str) -> str:
    if COMMENT_ID_RE.match(comment_id) is None:
        raise StoreError(f"{comment_id!r} is not a comment id (expected decimal digits)")
    return f"{comment_id}{_SUFFIX}"


def write_companion(
    *,
    config_root: str | Path | None,
    head_sha: str,
    comment_id: Any,
    content: Mapping[str, Any],
    untrusted_roots: Sequence[Path] = (),
) -> dict[str, Any]:
    """Write *content* as the companion of *comment_id* and return ``{"written":
    true, "path"}``, or ``{"written": false, "reason"}``. The comment is already
    posted, so a failure is reported (here on stderr) and never raised.

    A comment can be written for twice, because an identical body is not posted
    again. The entries already there are kept and the new ones that differ are
    added; a companion that cannot be read is not overwritten."""
    # Imported here for the reason artifact_store gives: the review package
    # imports the verbs that write records.
    from clagentic_loadout.review.atomic_io import PRIVATE_FILE_MODE

    try:
        comment = str(comment_id)
        content = _with_earlier(
            content, config_root=config_root, head_sha=head_sha, comment_id=comment
        )
        path = write_into_head_dir(
            review_records_root(config_root=config_root),
            head_sha,
            companion_name(comment),
            json.dumps({**content, "comment_id": comment}, indent=2, sort_keys=True).encode("utf-8"),
            kind=review_records_kind(),
            description=f"the private companion of comment {comment}",
            untrusted_roots=untrusted_roots,
            mode=PRIVATE_FILE_MODE,
        )
    except (StoreError, OSError, TypeError, ValueError, RecursionError) as exc:
        reason = f"no private companion was written for comment {comment_id}: {exc}"
        print(f"loadout-review: WARNING -- {reason}", file=sys.stderr)
        return {"written": False, "reason": reason}
    return {"written": True, "path": str(path)}


def _with_earlier(
    content: Mapping[str, Any], *, config_root: str | Path | None, head_sha: str, comment_id: str
) -> Mapping[str, Any]:
    """*content* with the lists of the companion already written for this comment
    in front. Raises CompanionUnreadableError when a file is there and cannot be
    read; an object that states no list has no entry to keep."""
    path = review_records_root(config_root=config_root) / head_sha / companion_name(comment_id)
    if not os.path.lexists(path):
        return content
    earlier = _load(path)
    if not isinstance(earlier, dict):
        raise CompanionUnreadableError("the private companion is not one")
    merged = dict(content)
    for key in ("withheld", "settled"):
        kept = earlier.get(key) if isinstance(earlier.get(key), list) else []
        merged[key] = [*kept, *(item for item in content.get(key, []) if item not in kept)]
    return merged


def read_companion(
    *, config_root: str | Path | None, head_sha: str, comment_id: Any
) -> dict[str, Any]:
    """The companion of *comment_id* at *head_sha*. Raises
    CompanionUnreadableError when there is none, this user may not read it, or it
    is not one."""
    name = companion_name(str(comment_id))
    data = _load(review_records_root(config_root=config_root) / head_sha / name)
    if not isinstance(data, dict) or not isinstance(data.get("withheld"), list):
        raise CompanionUnreadableError("the private companion is not one")
    return data


def _load(path: Path) -> Any:
    """The JSON in the companion file at *path*, never through a symlink. Raises
    CompanionUnreadableError when it cannot be had."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            data = json.loads(handle.read(_MAX_BYTES).decode("utf-8"))
    except FileNotFoundError as exc:
        raise CompanionUnreadableError("there is no private companion of that comment") from exc
    except PermissionError as exc:
        raise CompanionUnreadableError("this user may not read the private companion") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise CompanionUnreadableError(f"the private companion cannot be read: {exc}") from exc
    return data


def withheld_candidate(
    *, config_root: str | Path | None, head_sha: str, comment_id: Any, withheld_id: str
) -> dict[str, Any]:
    """``{"candidate": <entry>}`` for the candidate *comment_id* withheld as
    *withheld_id*, or ``{"candidate": null, "candidate_unavailable": <why>}``."""
    try:
        data = read_companion(config_root=config_root, head_sha=head_sha, comment_id=comment_id)
    except StoreError as exc:
        return {"candidate": None, "candidate_unavailable": str(exc)}
    for entry in data["withheld"]:
        if isinstance(entry, dict) and entry.get("withheld_id") == withheld_id:
            return {"candidate": entry}
    return {"candidate": None, "candidate_unavailable": "the private companion does not hold it"}


__all__ = [
    "CompanionUnreadableError",
    "companion_name",
    "read_companion",
    "withheld_candidate",
    "write_companion",
]
