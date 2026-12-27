"""transport.list_paging -- read a repository's whole list from a host, or
refuse: pull requests (both platforms) and the page loop the branch readers
share with it. GET only.

A list that stops advancing, passes the page limit, or fails on one page raises
ListIncompleteError; a short list is never returned as if it were whole.
Forgejo caps a page below the size asked, so only an empty page (or, on
GitHub, a Link header without rel="next") ends a list.
"""

from __future__ import annotations

import http.client
from collections.abc import Callable
from typing import Any

from clagentic_loadout.platform_detect import PLATFORM_GITHUB
from clagentic_loadout.transport import git_host_api
from clagentic_loadout.transport.github_client import GITHUB_API_BASE, request_json_with_headers

PAGE_SIZE = 100
MAX_PAGES = 1000
#: Reads of a list of open pull requests before a deletion gives up on it.
MAX_PASSES = 4

#: One page: (HTTP status, parsed body, Link header or None).
Page = tuple[int, Any, str | None]


class ListIncompleteError(Exception):
    """The list could not be read completely. The text is written here and holds
    no error text of the host; `status` is the HTTP status when that was the
    failure."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


#: Everything reading a list can raise.
LIST_READ_ERRORS = (
    ListIncompleteError,
    git_host_api.GitHostApiError,
    http.client.HTTPException,
    OSError,
    ValueError,
)


def read_all(
    fetch_page: Callable[[int], Page],
    *,
    key: str,
    key_type: type,
    noun: str,
    plural: str,
    what: str,
    max_pages: int = MAX_PAGES,
) -> list[dict]:
    """Every item of the list *fetch_page* serves, one per distinct `item[key]`.
    What the request itself raises is passed on."""
    found: dict[Any, dict] = {}
    for page in range(1, max_pages + 1):
        status, body, link = fetch_page(page)
        if status != 200:
            raise ListIncompleteError(f"reading the {what} failed with HTTP {status}", status=status)
        if not isinstance(body, list) or not all(
            isinstance(item, dict) and isinstance(item.get(key), key_type) for item in body
        ):
            raise ListIncompleteError(f"the host returned something that is not a list of {plural}")
        fresh = [item for item in body if item[key] not in found]
        if not fresh:
            if body:
                raise ListIncompleteError(f"the {noun} list stopped advancing at page {page}")
            return list(found.values())
        found.update((item[key], item) for item in fresh)
        if link is not None and 'rel="next"' not in link:
            return list(found.values())
    raise ListIncompleteError(f"more than {max_pages} pages of {what}")


def page_fetcher(
    platform: str,
    path: str,
    query: str,
    *,
    token: str,
    forgejo_base: str,
    opener=None,
) -> Callable[[int], Page]:
    """A fetch_page for read_all. *path* is below the host's REST root (it
    starts with /repos/); *query* is the part before the paging parameters and
    is empty or ends in '&'."""

    def fetch(page: int) -> Page:
        if platform == PLATFORM_GITHUB:
            status, body, headers = request_json_with_headers(
                "GET",
                f"{GITHUB_API_BASE}{path}?{query}per_page={PAGE_SIZE}&page={page}",
                token,
                opener=opener,
            )
            return status, body, headers.get("link")
        status, raw = git_host_api.request(
            forgejo_base,
            "GET",
            f"/api/v1{path}?{query}limit={PAGE_SIZE}&page={page}",
            token,
            opener=opener,
        )
        return status, git_host_api.decode_json_body(raw) if status == 200 else None, None

    return fetch


def list_pulls(
    platform: str,
    owner: str,
    repo: str,
    *,
    state: str,
    token: str,
    forgejo_base: str,
    opener=None,
    max_pages: int = MAX_PAGES,
) -> list[dict]:
    """The pull requests of *owner*/*repo* in *state* (open, closed or all)."""
    fetch = _pull_fetcher(
        platform, owner, repo, state=state, token=token,
        forgejo_base=forgejo_base, opener=opener,
    )
    return _read_pulls(fetch, state=state, max_pages=max_pages)


def list_open_pulls_for_deletion(
    platform: str,
    owner: str,
    repo: str,
    *,
    token: str,
    forgejo_base: str,
    opener=None,
) -> list[dict]:
    """The open pull requests, for deciding a deletion. Pages are read by
    offset, so one that closes between two pages can hide one that is still
    open: a list that spans more than one page is read again until two passes
    in a row name the same pull requests, and ListIncompleteError after
    MAX_PASSES passes. A list of one page is read once."""
    fetch = _pull_fetcher(
        platform, owner, repo, state="open", token=token,
        forgejo_base=forgejo_base, opener=opener,
    )
    spans_pages = False

    def watched(page: int) -> Page:
        nonlocal spans_pages
        status, body, link = fetch(page)
        # Never judged by the size of page 1: Forgejo caps a page below the
        # size asked. A further page with items, or one the host announces, is.
        if (page > 1 and body) or (link is not None and 'rel="next"' in link):
            spans_pages = True
        return status, body, link

    previous: set[int] | None = None
    for _ in range(MAX_PASSES):
        pulls = _read_pulls(watched, state="open", max_pages=MAX_PAGES)
        numbers = {pr["number"] for pr in pulls}
        if not spans_pages or numbers == previous:
            return pulls
        previous = numbers
    raise ListIncompleteError(
        f"the open pull requests changed while they were read: no two of {MAX_PASSES} "
        "reads in a row named the same ones"
    )


def _pull_fetcher(
    platform: str,
    owner: str,
    repo: str,
    *,
    state: str,
    token: str,
    forgejo_base: str,
    opener,
) -> Callable[[int], Page]:
    return page_fetcher(
        platform,
        f"/repos/{owner}/{repo}/pulls",
        f"state={state}&",
        token=token,
        forgejo_base=forgejo_base,
        opener=opener,
    )


def _read_pulls(fetch: Callable[[int], Page], *, state: str, max_pages: int) -> list[dict]:
    return read_all(
        fetch,
        key="number",
        key_type=int,
        noun="pull request",
        plural="pull requests",
        what="pull requests" if state == "all" else f"{state} pull requests",
        max_pages=max_pages,
    )


def branch_rows(fetch_page: Callable[[int], Page], *, sha_key: str) -> list[tuple[str, str, bool]]:
    """(name, tip commit id, protected) of every branch *fetch_page* serves.
    *sha_key* is the host's name for the commit id in a branch's commit."""
    rows: list[tuple[str, str, bool]] = []
    for item in read_all(
        fetch_page, key="name", key_type=str, noun="branch", plural="branches", what="branches"
    ):
        commit = item.get("commit")
        sha = commit.get(sha_key) if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not sha:
            raise ListIncompleteError("the host returned a branch without a commit")
        rows.append((item["name"], sha, item.get("protected") is True))
    return rows
