"""transport.changed_file_paging -- the one pull-request changed-file reader per
platform, used by every loadout site that lists a PR's changed files.

Why this exists: both hosts return a single bounded page (30 entries by
default) from ``GET .../pulls/{n}/files``. A reader that issues one bare GET
sees only the first page, so on a larger pull request a file past it (an added
file included) never reaches the review stage manifest or the merge gate's
diff-scope cap. Every changed-file reader goes through this module instead.

Per-platform contract:
  - GitHub: ``per_page=100``, ``page=N``. The walk ends on a parsed empty page
    or a ``Link`` header without ``rel="next"``. The ``Link`` URL is never
    followed (the bearer token only goes to URLs this module built).
  - Forgejo: ``page=N`` with an explicit ``limit``. The walk ends on a parsed
    empty page. A short page is not an end signal: a host may cap a page below
    the requested limit, and stopping there would drop files silently.
  - Both: a page that adds no new entry (a host ignoring the page parameter) or
    reaching ``MAX_PAGES`` ends the walk.

A walk never refuses on what it finds. A later page that cannot be read, a
repeat page and the page bound all end the walk with the entries read so far and
``complete=False`` plus a ``note`` saying why; the caller's own comparison with
the host's stated file count reports the shortfall. Only the first page failing
is an error (``ChangedFilePageError``), because then nothing was read at all.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

#: Hard page cap for one walk.
MAX_PAGES = 100

#: GitHub allows up to 100 per page.
GITHUB_PER_PAGE = 100

#: Explicit Forgejo page size; a host may serve fewer.
FORGEJO_LIMIT = 50

_LINK_NEXT_RE = re.compile(r'<[^>]*>\s*;\s*rel="?next"?', re.IGNORECASE)


class ChangedFilePageError(Exception):
    """The first page of the changed-file list could not be read; the message
    is the reason, ready to follow a caller's own prefix."""


@dataclass(frozen=True)
class ChangedFilePages:
    """The entries a walk read, in host order and de-duplicated, and whether
    the walk ended on a proven end of list (``note`` says why when not)."""

    entries: list[Any]
    complete: bool = True
    note: str | None = None


def _entry_key(entry: Any) -> str:
    if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
        return f"name:{entry['filename']}"
    return "raw:" + json.dumps(entry, sort_keys=True, default=str)


def _absorb(page: list[Any], seen: set[str], collected: list[Any]) -> int:
    fresh = 0
    for entry in page:
        key = _entry_key(entry)
        if key in seen:
            continue
        seen.add(key)
        collected.append(entry)
        fresh += 1
    return fresh


def _walk(
    read_page: Callable[[int], tuple[list[Any], bool]],
    *,
    max_pages: int,
) -> ChangedFilePages:
    """Shared loop. *read_page(n)* returns ``(entries, last)`` for page *n*
    (``last`` True when the host proved this is the final page) or raises
    ChangedFilePageError."""
    collected: list[Any] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        try:
            entries, last = read_page(page)
        except ChangedFilePageError as exc:
            if page == 1:
                raise
            return ChangedFilePages(
                collected, False, f"page {page} could not be read ({exc}); {len(collected)} file(s) read"
            )
        if not entries:
            return ChangedFilePages(collected)
        if _absorb(entries, seen, collected) == 0:
            return ChangedFilePages(
                collected,
                False,
                f"page {page} repeated entries already read (the host ignores the page "
                f"parameter); {len(collected)} file(s) read",
            )
        if last:
            return ChangedFilePages(collected)
    return ChangedFilePages(
        collected, False, f"the list was still going after {max_pages} pages; {len(collected)} file(s) read"
    )


def list_github_changed_files(
    owner: str,
    repo: str,
    number: int | str,
    fetch_page: Callable[[str], tuple[int, Any, dict[str, str]]],
    *,
    api_base: str,
    max_pages: int = MAX_PAGES,
) -> ChangedFilePages:
    """Every changed-file entry of a GitHub PR.

    *fetch_page* takes a full URL and returns ``(status, parsed_body,
    lower-cased-headers)``; the caller owns auth, redirect hardening and
    network-error translation.
    """
    base = f"{api_base}/repos/{owner}/{repo}/pulls/{number}/files"

    def read_page(page: int) -> tuple[list[Any], bool]:
        status, body, headers = fetch_page(f"{base}?per_page={GITHUB_PER_PAGE}&page={page}")
        if status != 200:
            raise ChangedFilePageError(f"HTTP {status}")
        if not isinstance(body, list):
            raise ChangedFilePageError("the body is not a list")
        link = headers.get("link", "") if headers else ""
        return body, bool(link) and not _LINK_NEXT_RE.search(link)

    return _walk(read_page, max_pages=max_pages)


def list_forgejo_changed_files(
    request_fn: Callable[..., tuple[int, bytes]],
    api_base: str,
    owner: str,
    repo: str,
    number: int | str,
    token: str,
    *,
    opener=None,
    max_pages: int = MAX_PAGES,
) -> ChangedFilePages:
    """Every changed-file entry of a Forgejo PR.

    *request_fn* is ``transport.git_host_api.request`` (passed in so this
    module has no import cycle with it); its own errors (network failure,
    refused redirect) propagate unchanged.
    """
    path = f"/api/v1/repos/{owner}/{repo}/pulls/{number}/files"

    def read_page(page: int) -> tuple[list[Any], bool]:
        status, raw = request_fn(
            api_base, "GET", f"{path}?page={page}&limit={FORGEJO_LIMIT}", token, opener=opener
        )
        if status != 200:
            raise ChangedFilePageError(f"HTTP {status}")
        if not raw:
            return [], True
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ChangedFilePageError("the body is not valid JSON") from exc
        if not isinstance(parsed, list):
            raise ChangedFilePageError(
                f"the body is JSON of the wrong shape (expected a list, got {type(parsed).__name__})"
            )
        return parsed, False

    return _walk(read_page, max_pages=max_pages)


__all__ = [
    "FORGEJO_LIMIT",
    "GITHUB_PER_PAGE",
    "MAX_PAGES",
    "ChangedFilePageError",
    "ChangedFilePages",
    "list_forgejo_changed_files",
    "list_github_changed_files",
]
