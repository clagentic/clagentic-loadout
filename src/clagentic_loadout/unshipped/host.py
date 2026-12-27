"""host -- every open pull request of a repository, all pages, GET only."""

from __future__ import annotations

import json

from clagentic_loadout.platform_detect import PLATFORM_GITHUB
from clagentic_loadout.transport import git_host_api
from clagentic_loadout.transport.github_client import GITHUB_API_BASE, request_json_with_headers
from clagentic_loadout.unshipped.report import reason_of

#: A list still going after this many pages is refused, never cut short.
MAX_PAGES = 100
_PAGE_SIZE = 100


class PullListError(Exception):
    """The list of open pull requests cannot be read completely."""


def list_open_pulls(
    platform: str, owner: str, repo: str, *, token: str, forgejo_base: str, opener=None
) -> list[dict]:
    """Raises PullListError."""
    found: dict[int, dict] = {}
    for page in range(1, MAX_PAGES + 1):
        try:
            if platform == PLATFORM_GITHUB:
                status, body, headers = request_json_with_headers(
                    "GET",
                    f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls"
                    f"?state=open&per_page={_PAGE_SIZE}&page={page}",
                    token,
                    opener=opener,
                )
                link = headers.get("link")
            else:
                status, raw = git_host_api.request(
                    forgejo_base,
                    "GET",
                    f"/api/v1/repos/{owner}/{repo}/pulls?state=open&limit={_PAGE_SIZE}&page={page}",
                    token,
                    opener=opener,
                )
                body = json.loads(raw) if status == 200 else None
                link = None
        except Exception as exc:  # a transport or parse failure is one reason
            raise PullListError(f"the open pull requests could not be read: {reason_of(exc)}") from exc
        if status != 200:
            raise PullListError(f"the open pull requests could not be read: HTTP {status}")
        if not isinstance(body, list) or not all(
            isinstance(p, dict) and isinstance(p.get("number"), int) for p in body
        ):
            raise PullListError("the host returned something that is not a list of pull requests")
        fresh = [p for p in body if p["number"] not in found]
        if not fresh:
            # Forgejo may cap a page below the size asked, so only an empty
            # page ends its list.
            if body:
                raise PullListError(f"the pull request list stopped advancing at page {page}")
            return list(found.values())
        found.update((p["number"], p) for p in fresh)
        if link is not None and 'rel="next"' not in link:
            return list(found.values())
    raise PullListError(f"more than {MAX_PAGES} pages of open pull requests")
