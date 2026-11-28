"""Tests for transport.changed_file_paging and the four changed-file readers built
on it (acquire and merge, each on both platforms).

The regression shape: a PR with more changed files than one API page, where the
file that matters (an added file sorting last) is on the second page. A
single-page reader sees only the first 30 entries and never lists it.

All HTTP goes through injected fake openers that model the hosts: a page window
honoring ``page`` and the requested size (``per_page`` on GitHub, ``limit`` on
Forgejo), held to the host's own cap -- no network.
"""

from __future__ import annotations

import json
import urllib.parse

import pytest

from clagentic_loadout.acquire import forgejo_backend as acquire_forgejo
from clagentic_loadout.acquire import github_backend as acquire_github
from clagentic_loadout.acquire.errors import AcquireFetchError
from clagentic_loadout.merge import forgejo_backend as merge_forgejo
from clagentic_loadout.merge import github_backend as merge_github
from clagentic_loadout.merge.errors import GateFactUnavailableError
from clagentic_loadout.transport import changed_file_paging as paging

_API_BASE = "http://git-host.example.com"
_NAMES = [f"src/f{i:03d}.py" for i in range(30)] + ["tests/test_added.py"]


class _Resp:
    def __init__(self, body: bytes, headers: dict | None = None, status: int = 200):
        self.status = status
        self._body = body
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _entries(names):
    return [{"filename": n, "status": "added" if "added" in n else "modified"} for n in names]


class _Host:
    """Serves GET .../pulls/N/files in windows of at most *cap* entries."""

    def __init__(self, platform: str, entries, *, cap: int = 30, ignore_page: bool = False):
        self.platform = platform
        self.entries = entries
        self.cap = cap
        self.ignore_page = ignore_page
        self.urls: list[str] = []

    def __call__(self, req, timeout=30):
        self.urls.append(req.full_url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        asked = int((query.get("per_page") or query.get("limit") or ["30"])[0])
        size = min(asked, self.cap)
        page = 1 if self.ignore_page else int(query.get("page", ["1"])[0])
        window = self.entries[(page - 1) * size : page * size]
        headers = {"Content-Type": "application/json"}
        if self.platform == "github":
            more = page * size < len(self.entries)
            headers["Link"] = '<http://x/?page=2>; rel="next"' if more else '<http://x/?page=1>; rel="prev"'
        return _Resp(json.dumps(window).encode(), headers)


def _acquire_forgejo(opener):
    files = acquire_forgejo._get_changed_files(_API_BASE, "tok", "o", "r", 5, opener=opener)
    return [f.filename for f in files]


def _acquire_github(opener):
    return [f.filename for f in acquire_github._get_changed_files("o", "r", 5, "tok", opener=opener)]


def _merge_forgejo(opener):
    return merge_forgejo.fetch_changed_files(_API_BASE, "o", "r", 5, token="tok", opener=opener)


def _merge_github(opener):
    return merge_github.fetch_changed_files("o", "r", 5, token="tok", opener=opener)


_SITES = [
    ("forgejo", _acquire_forgejo, AcquireFetchError),
    ("github", _acquire_github, AcquireFetchError),
    ("forgejo", _merge_forgejo, GateFactUnavailableError),
    ("github", _merge_github, GateFactUnavailableError),
]
_SITE_IDS = ["acquire-forgejo", "acquire-github", "merge-forgejo", "merge-github"]


@pytest.mark.parametrize("platform,read,_error", _SITES, ids=_SITE_IDS)
def test_every_site_reads_every_page_of_a_list_longer_than_the_host_page(platform, read, _error):
    host = _Host(platform, _entries(_NAMES))

    assert read(host) == _NAMES
    assert len(host.urls) >= 2


@pytest.mark.parametrize("platform,read,_error", _SITES, ids=_SITE_IDS)
def test_a_host_that_ignores_the_page_parameter_returns_what_it_served_and_refuses_nothing(
    platform, read, _error
):
    host = _Host(platform, _entries(_NAMES), ignore_page=True)

    assert read(host) == _NAMES[:30]


@pytest.mark.parametrize("platform,read,error", _SITES, ids=_SITE_IDS)
def test_an_unreadable_first_page_is_the_sites_own_error(platform, read, error):
    def opener(req, timeout=30):
        return _Resp(b"{}", status=500)

    with pytest.raises(error, match="HTTP 500"):
        read(opener)


def _github_fetch(pages, links=None):
    """A fetch_page serving *pages* in order; *links* gives each page's Link."""

    def fetch(url):
        page = int(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["page"][0])
        if page > len(pages):
            return 200, [], {}
        headers = {"link": links[page - 1]} if links and links[page - 1] else {}
        return 200, pages[page - 1], headers

    return fetch


def _forgejo_request(pages, *, fail_from=None):
    def request(base, method, path, token, *, opener=None):
        page = int(urllib.parse.parse_qs(urllib.parse.urlparse(path).query)["page"][0])
        if fail_from is not None and page >= fail_from:
            return 502, b""
        body = pages[page - 1] if page <= len(pages) else []
        return 200, json.dumps(body).encode()

    return request


_P1 = [{"filename": "a"}, {"filename": "b"}]
_P2 = [{"filename": "c"}]
_NEXT = '<http://x/?page=2>; rel="next"'
_LAST = '<http://x/?page=1>; rel="prev"'


def _github_walk(pages, links=None, **kw):
    return paging.list_github_changed_files("o", "r", 5, _github_fetch(pages, links), api_base="b", **kw)


def _forgejo_walk(pages, **kw):
    return paging.list_forgejo_changed_files(_forgejo_request(pages, **kw), _API_BASE, "o", "r", 5, "t")


@pytest.mark.parametrize(
    "walk,complete,names,note",
    [
        (lambda: _github_walk([_P1, _P2], [_NEXT, _LAST]), True, ["a", "b", "c"], None),
        (lambda: _github_walk([_P1, _P2]), True, ["a", "b", "c"], None),
        (lambda: _github_walk([_P1], [_LAST]), True, ["a", "b"], None),
        (lambda: _github_walk([_P1, _P1]), False, ["a", "b"], "repeated entries"),
        (lambda: _github_walk([_P1, _P2], [_NEXT, _NEXT], max_pages=2), False, ["a", "b", "c"], "after 2 pages"),
        (lambda: _forgejo_walk([_P1, _P2]), True, ["a", "b", "c"], None),
        (lambda: _forgejo_walk([_P1, []]), True, ["a", "b"], None),
        (lambda: _forgejo_walk([_P1, _P1]), False, ["a", "b"], "repeated entries"),
        (lambda: _forgejo_walk([_P1, _P2], fail_from=2), False, ["a", "b"], "page 2 could not be read (HTTP 502)"),
    ],
    ids=[
        "github-link-next",
        "github-no-link-until-empty",
        "github-link-without-next",
        "github-repeat-page",
        "github-page-bound",
        "forgejo-two-pages",
        "forgejo-empty-second-page",
        "forgejo-repeat-page",
        "forgejo-later-page-unreadable",
    ],
)
def test_the_walk_ends_on_a_proven_end_or_reports_why_it_did_not(walk, complete, names, note):
    pages = walk()

    assert [e["filename"] for e in pages.entries] == names
    assert pages.complete is complete
    assert (note is None and pages.note is None) or note in pages.note


def test_the_forgejo_walk_names_a_page_and_a_limit_the_host_can_read():
    seen: list[str] = []

    def request(base, method, path, token, *, opener=None):
        seen.append(path)
        return 200, b"[]"

    paging.list_forgejo_changed_files(request, _API_BASE, "o", "r", 5, "t")

    assert seen == [f"/api/v1/repos/o/r/pulls/5/files?page=1&limit={paging.FORGEJO_LIMIT}"]
