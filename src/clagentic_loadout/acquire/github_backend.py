"""acquire.github_backend — GitHub-side PR content-acquisition transport.

lr-c17040. Shares its GitHub HTTP transport shaping with review/push/merge's
own github_backend modules via transport.github_client.request_json()
(the same redirect-hardened opener, API base, and request/response
plumbing) — this module keeps its own endpoint shapes and response-field
extraction local, matching that extraction's established split.

Endpoint shapes (real, documented GitHub REST API):
  - GET /repos/{owner}/{repo}/pulls/{pull_number}
        Accept: application/vnd.github+json
        -> {"base": {"sha": ...}, "head": {"sha": ...}, ...}
  - GET /repos/{owner}/{repo}/pulls/{pull_number}
        Accept: application/vnd.github.v3.diff
        -> raw unified-diff text for the whole PR (base_sha..head_sha), NOT
           JSON — same endpoint, different Accept header, per GitHub's own
           "media types" convention for PRs
           (https://docs.github.com/rest/pulls/pulls#custom-media-types).
  - GET /repos/{owner}/{repo}/pulls/{pull_number}/files?per_page=&page=
        -> [{"filename", "status", "patch", ...}, ...], paged and read in full
           by transport.changed_file_paging — `patch` (a
           per-file unified-diff hunk) IS present here, unlike Gitea/
           Forgejo's equivalent endpoint.
  - GET /repos/{owner}/{repo}/compare/{base}...{head}
        -> {"status": "ahead"|"behind"|"diverged"|"identical", ...}; the same
           URL with the diff media type returns the net diff text. Used by
           fetch_range_diff only.
  - GET /repos/{owner}/{repo}/contents/{path}?ref={sha}
        -> {"content": "<base64>", "encoding": "base64", ...} for a text
           file; used only when include_file_contents=True (scanner-staging
           path, lr-c17040 comment #1).
  - GET /repos/{owner}/{repo}/git/trees/{sha}?recursive=1
        -> {"tree": [{"path", "type"}, ...], "truncated": bool}; with the
           contents endpoint above, the policy-file read of review.policy_reader.
  - GET /repos/{owner}/{repo}/issues/{pull_number}/comments?per_page=&page=
        -> [{"id", "user", "body", "created_at"}, ...], paged and read in full
           by transport.comment_paging; the verdict comments a PR already holds.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse

from clagentic_loadout.acquire.contract import (
    AcquiredPr,
    ChangedFile,
    IssueComment,
    RangeDiff,
    RangeFile,
    pr_changed_file_count,
    pr_text,
    repository_visibility,
    tree_file_paths,
)
from clagentic_loadout.acquire.errors import AcquireFetchError
from clagentic_loadout.transport import changed_file_paging, comment_paging
from clagentic_loadout.transport.github_client import (
    GITHUB_API_BASE,
    request_json,
    request_json_with_headers,
)
from clagentic_loadout.transport.redirect_guard import no_redirect_opener

#: Accept header requesting the raw unified diff instead of the ordinary
#: JSON PR representation — same PR endpoint, GitHub's own documented
#: media-type switch.
_DIFF_ACCEPT = "application/vnd.github.v3.diff"


def _github_get(
    url: str,
    token: str,
    *,
    accept: str = "application/vnd.github+json",
    opener=None,
):
    # request_json lets a malformed 2xx JSON body and network failures
    # propagate raw; translate both so every fetch here fails with the shared
    # AcquireFetchError, never a parser or socket exception.
    try:
        return request_json(
            "GET",
            url,
            token,
            accept=accept,
            parse_mode="content_type",
            opener=opener,
            opener_factory=no_redirect_opener,
        )
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise AcquireFetchError(f"GET {url} returned a body that is not valid JSON") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AcquireFetchError(f"GET {url} failed: {exc}") from exc


def _get_pr_info(owner: str, repo: str, pr_number: int, token: str, *, opener=None) -> dict:
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}"
    status, body = _github_get(url, token, opener=opener)
    if status != 200 or not isinstance(body, dict):
        raise AcquireFetchError(
            f"cannot read PR #{pr_number} in {owner}/{repo}: HTTP {status}"
        )
    return body


def _get_diff_text(owner: str, repo: str, pr_number: int, token: str, *, opener=None) -> str:
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}"
    status, body = _github_get(url, token, accept=_DIFF_ACCEPT, opener=opener)
    if status != 200:
        raise AcquireFetchError(
            f"cannot read diff for PR #{pr_number} in {owner}/{repo}: HTTP {status}"
        )
    return body if isinstance(body, str) else ""


def _get_changed_files(
    owner: str, repo: str, pr_number: int, token: str, *, opener=None
) -> list[ChangedFile]:
    def fetch_page(url: str):
        try:
            return request_json_with_headers(
                "GET",
                url,
                token,
                parse_mode="content_type",
                opener=opener,
                opener_factory=no_redirect_opener,
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AcquireFetchError(f"GET {url} returned a body that is not valid JSON") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AcquireFetchError(f"GET {url} failed: {exc}") from exc

    try:
        pages = changed_file_paging.list_github_changed_files(
            owner, repo, pr_number, fetch_page, api_base=GITHUB_API_BASE
        )
    except changed_file_paging.ChangedFilePageError as exc:
        raise AcquireFetchError(
            f"cannot read changed-file list for PR #{pr_number} in "
            f"{owner}/{repo}: {exc}"
        ) from exc
    body = pages.entries
    return [
        ChangedFile(
            filename=f.get("filename", "<unknown>"),
            status=f.get("status", ""),
            patch=f.get("patch", "") or "",
        )
        for f in body
        if isinstance(f, dict)
    ]


def _get_file_content(
    owner: str, repo: str, filepath: str, ref: str, token: str, *, opener=None
) -> str:
    """Fetch one file's post-change content at *ref* (base64-decoded).

    Returns "" on a 404 (the file was deleted in this PR) or on an
    undecodable/binary response, mirroring the Forgejo backend's contract
    exactly.
    """
    quoted_path = urllib.parse.quote(filepath, safe="/")
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{quoted_path}?ref={urllib.parse.quote(ref)}"
    status, body = _github_get(url, token, opener=opener)
    if status == 404:
        return ""
    if status != 200 or not isinstance(body, dict):
        raise AcquireFetchError(
            f"cannot read content of {filepath!r} at {ref!r} in "
            f"{owner}/{repo}: HTTP {status}"
        )
    encoded = body.get("content", "")
    if not encoded or body.get("encoding") != "base64":
        return ""
    try:
        return base64.b64decode(encoded).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


def fetch_tree_paths(owner: str, repo: str, ref: str, token: str, *, opener=None) -> list[str]:
    """Every file path in the tree at *ref*, from the recursive git-trees
    endpoint. A listing the host reports as truncated is a failure: policy
    markers read from a partial tree could be silently missing."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/{urllib.parse.quote(ref, safe='')}?recursive=1"
    status, body = _github_get(url, token, opener=opener)
    if status != 200 or not isinstance(body, dict):
        raise AcquireFetchError(f"the tree of {owner}/{repo} at {ref[:12]} returned HTTP {status}")
    entries = body.get("tree")
    if body.get("truncated") is not False or not isinstance(entries, list):
        raise AcquireFetchError(
            f"the tree of {owner}/{repo} at {ref[:12]} was truncated or not a complete listing"
        )
    return tree_file_paths(entries, f"the tree of {owner}/{repo} at {ref[:12]}")


def fetch_file_bytes(
    owner: str, repo: str, path: str, ref: str, token: str, *, opener=None
) -> bytes:
    """The bytes of *path* at *ref*. Anything but an inline base64 file body is
    a failure, a missing file and a file too large for the endpoint included."""
    quoted_path = urllib.parse.quote(path, safe="/")
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{quoted_path}?ref={urllib.parse.quote(ref)}"
    status, body = _github_get(url, token, opener=opener)
    if status != 200 or not isinstance(body, dict):
        raise AcquireFetchError(f"{path} in {owner}/{repo} at {ref[:12]} returned HTTP {status}")
    encoded = body.get("content")
    if body.get("encoding") != "base64" or not isinstance(encoded, str):
        raise AcquireFetchError(f"{path} in {owner}/{repo} at {ref[:12]} was not returned inline")
    try:
        return base64.b64decode(encoded)
    except ValueError as exc:
        raise AcquireFetchError(
            f"{path} in {owner}/{repo} at {ref[:12]} is not valid base64"
        ) from exc


#: The compare endpoint lists at most this many files; a list that long may be
#: cut short, so it is not trusted as complete.
_COMPARE_FILES_CAP = 300


def _range_files(body: dict) -> tuple[RangeFile, ...] | None:
    """The compare response's structured per-file list, or None when it is
    absent, malformed, or long enough to have been cut at the endpoint's cap."""
    listed = body.get("files")
    if not isinstance(listed, list) or len(listed) >= _COMPARE_FILES_CAP:
        return None
    files = []
    for item in listed:
        if not isinstance(item, dict):
            return None
        name, added, removed = item.get("filename"), item.get("additions"), item.get("deletions")
        counts = (added, removed)
        if not isinstance(name, str) or not name or any(
            isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts
        ):
            return None
        files.append(RangeFile(name, added, removed))
    return tuple(files)


def fetch_range_diff(
    owner: str, repo: str, base_sha: str, head_sha: str, token: str, *, opener=None
) -> RangeDiff:
    """Net diff between two commits via GitHub's compare endpoint. Its JSON
    `status` names the relation ("ahead" is a strict fast-forward); the diff
    media type of the same URL carries the text, fetched only for "ahead"."""
    base = urllib.parse.quote(base_sha, safe="")
    head = urllib.parse.quote(head_sha, safe="")
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/compare/{base}...{head}"
    status, body = _github_get(url, token, opener=opener)
    if status != 200 or not isinstance(body, dict):
        raise AcquireFetchError(
            f"cannot compare {base_sha[:12]}...{head_sha[:12]} in {owner}/{repo}: HTTP {status}"
        )
    if body.get("status") != "ahead":
        return RangeDiff(base_sha=base_sha, head_sha=head_sha, fast_forward=False)
    status, text = _github_get(url, token, accept=_DIFF_ACCEPT, opener=opener)
    if status != 200:
        raise AcquireFetchError(
            f"cannot read the diff of {base_sha[:12]}...{head_sha[:12]} in "
            f"{owner}/{repo}: HTTP {status}"
        )
    return RangeDiff(
        base_sha=base_sha,
        head_sha=head_sha,
        fast_forward=True,
        diff_text=text if isinstance(text, str) else "",
        files=_range_files(body),
    )


def _merge_base_sha(
    owner: str, repo: str, base_sha: str, other: str, token: str, *, opener=None
) -> str:
    """The merge base of *base_sha* and *other*, from the compare response's
    `merge_base_commit`. A response without one is a failure, never a guess."""
    url = (
        f"{GITHUB_API_BASE}/repos/{owner}/{repo}/compare/"
        f"{urllib.parse.quote(base_sha, safe='')}...{urllib.parse.quote(other, safe='')}"
    )
    status, body = _github_get(url, token, opener=opener)
    if status != 200 or not isinstance(body, dict):
        raise AcquireFetchError(
            f"cannot compare {base_sha[:12]}...{other[:12]} in {owner}/{repo}: HTTP {status}"
        )
    commit = body.get("merge_base_commit")
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not sha:
        raise AcquireFetchError(
            f"compare {base_sha[:12]}...{other[:12]} in {owner}/{repo} returned no merge base"
        )
    return sha


def fetch_base_merged(
    owner: str,
    repo: str,
    base_sha: str,
    since_head: str,
    head_sha: str,
    token: str,
    *,
    opener=None,
) -> bool:
    """Whether the base was merged into the branch between *since_head* and
    *head_sha*: the merge base with the base differs at the two heads."""
    return _merge_base_sha(
        owner, repo, base_sha, head_sha, token, opener=opener
    ) != _merge_base_sha(owner, repo, base_sha, since_head, token, opener=opener)


def fetch_issue_comments(
    owner: str, repo: str, pr_number: int, token: str, *, opener=None
) -> list[dict]:
    """Every comment on the PR, all pages (GET .../issues/{n}/comments), through
    the one paged reader every comment site shares. An incomplete list is a
    failure, never a shorter answer."""

    def fetch_page(url: str):
        try:
            return request_json_with_headers(
                "GET",
                url,
                token,
                parse_mode="content_type",
                opener=opener,
                opener_factory=no_redirect_opener,
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AcquireFetchError(f"GET {url} returned a body that is not valid JSON") from exc

    try:
        return comment_paging.list_github_issue_comments(
            owner, repo, pr_number, fetch_page, api_base=GITHUB_API_BASE
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AcquireFetchError(
            f"cannot read comments for PR #{pr_number} in {owner}/{repo}: {exc}"
        ) from exc
    except comment_paging.CommentListError as exc:
        raise AcquireFetchError(
            f"cannot read comments for PR #{pr_number} in {owner}/{repo}: {exc}"
        ) from exc


def fetch_pr_content(
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    *,
    include_file_contents: bool = False,
    opener=None,
) -> AcquiredPr:
    """Fetch one PR's diff/content from the GitHub API — never a local
    working tree. See acquire.contract.AcquireBackend.fetch_pr_content for
    the full contract.
    """
    pr_info = _get_pr_info(owner, repo, pr_number, token, opener=opener)
    base = pr_info.get("base", {}) if isinstance(pr_info.get("base"), dict) else {}
    head = pr_info.get("head", {}) if isinstance(pr_info.get("head"), dict) else {}
    base_sha = base.get("sha", "") or ""
    head_sha = head.get("sha", "") or ""

    diff_text = _get_diff_text(owner, repo, pr_number, token, opener=opener)
    changed_files = _get_changed_files(owner, repo, pr_number, token, opener=opener)

    if include_file_contents:
        changed_files = [
            cf
            if cf.status == "removed"
            else ChangedFile(
                filename=cf.filename,
                status=cf.status,
                patch=cf.patch,
                content=_get_file_content(
                    owner, repo, cf.filename, head_sha, token, opener=opener
                ),
            )
            for cf in changed_files
        ]

    return AcquiredPr(
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        base_sha=base_sha,
        policy_base_sha=base_sha,
        head_sha=head_sha,
        diff_text=diff_text,
        changed_files=tuple(changed_files),
        title=pr_text(pr_info, "title"),
        body=pr_text(pr_info, "body"),
        repo_visibility=repository_visibility(pr_info),
        changed_file_count=pr_changed_file_count(pr_info),
    )


class GithubAcquireBackend:
    """AcquireBackend Protocol implementation for GitHub.

    Constructed with a resolved token — this class does not own token
    minting, mirroring every other GitHub backend's shape in this package.
    `opener` injects a urllib opener's .open callable for tests.
    """

    def __init__(self, token: str, *, opener=None) -> None:
        self._token = token
        self._opener = opener

    def fetch_pr_content(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        include_file_contents: bool = False,
    ) -> AcquiredPr:
        return fetch_pr_content(
            owner,
            repo,
            pr_number,
            self._token,
            include_file_contents=include_file_contents,
            opener=self._opener,
        )

    def fetch_range_diff(
        self, *, owner: str, repo: str, base_sha: str, head_sha: str
    ) -> RangeDiff:
        return fetch_range_diff(
            owner, repo, base_sha, head_sha, self._token, opener=self._opener
        )

    def fetch_base_merged(
        self, *, owner: str, repo: str, base_sha: str, since_head: str, head_sha: str
    ) -> bool:
        return fetch_base_merged(
            owner, repo, base_sha, since_head, head_sha, self._token, opener=self._opener
        )

    def fetch_tree_paths(self, *, owner: str, repo: str, ref: str) -> list[str]:
        return fetch_tree_paths(owner, repo, ref, self._token, opener=self._opener)

    def fetch_file_bytes(self, *, owner: str, repo: str, path: str, ref: str) -> bytes:
        return fetch_file_bytes(owner, repo, path, ref, self._token, opener=self._opener)

    def fetch_issue_comments(
        self, *, owner: str, repo: str, pr_number: int
    ) -> list[IssueComment]:
        return fetch_issue_comments(owner, repo, pr_number, self._token, opener=self._opener)


__all__ = [
    "GithubAcquireBackend",
    "fetch_base_merged",
    "fetch_issue_comments",
    "fetch_file_bytes",
    "fetch_pr_content",
    "fetch_tree_paths",
    "fetch_range_diff",
]
