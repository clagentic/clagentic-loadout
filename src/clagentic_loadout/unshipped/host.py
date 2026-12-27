"""host -- every open pull request of a repository, all pages, GET only."""

from __future__ import annotations

from clagentic_loadout.transport.list_paging import ListIncompleteError, list_pulls
from clagentic_loadout.unshipped.report import DOCTOR, Reason

#: A list still going after this many pages is refused, never cut short.
MAX_PAGES = 100


def list_open_pulls(
    platform: str, owner: str, repo: str, *, token: str, forgejo_base: str, opener=None
) -> list[dict]:
    """Raises Reason when the list cannot be read completely; what the request
    itself raises is passed on."""
    try:
        return list_pulls(
            platform,
            owner,
            repo,
            state="open",
            token=token,
            forgejo_base=forgejo_base,
            opener=opener,
            max_pages=MAX_PAGES,
        )
    except ListIncompleteError as exc:
        raise Reason(f"{exc}; {DOCTOR}" if exc.status is not None else str(exc)) from exc
