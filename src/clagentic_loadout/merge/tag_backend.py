"""merge.tag_backend — platform-specific request shaping for tag creation.

Backs ``merge.tag_release_verb`` (``loadout-tag-release``). It provides only the
host calls the verb needs, bound once per (platform, repo, token) into a
``TagHost``, so the verb's gate chain stays platform-agnostic and never
branches on a URL shape.

GitHub:  an annotated tag is ``POST git/tags`` (the tag object) followed by
         ``POST git/refs`` (``refs/tags/<tag>`` pointing at that object); a
         lightweight tag is ``POST git/refs`` alone, pointing at the commit.
Forgejo: ``POST tags`` with ``tag_name``, ``target`` and, for an annotated tag,
         ``message``. A host that does not expose that endpoint is refused
         with ``TagHostUnsupportedError`` naming the host, never worked around.

Reads reuse the existing default-branch readers of ``merge.github_backend`` and
``merge.forgejo_backend``; every HTTP call goes through the same redirect-guarded
transports those modules use. A read that cannot be completed raises
``GateFactUnavailableError``; a write that fails raises ``MergeExecutionError``.
The list of all tags is read through ``transport.list_paging``, which refuses a
list it cannot read whole.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from clagentic_loadout.merge import forgejo_backend, github_backend
from clagentic_loadout.merge.errors import GateFactUnavailableError, MergeExecutionError
from clagentic_loadout.platform_detect import PLATFORM_FORGEJO, PLATFORM_GITHUB
from clagentic_loadout.transport import git_host_api, list_paging
from clagentic_loadout.transport.github_client import GITHUB_API_BASE, request_json
from clagentic_loadout.transport.redirect_guard import no_redirect_opener

#: HTTP statuses a Forgejo-family host answers on ``POST .../tags`` when it does
#: not implement tag creation (route absent or method not allowed).
_UNSUPPORTED_STATUSES = frozenset({404, 405, 501})

#: GitHub ``compare`` statuses meaning the commit is the default branch tip or
#: an ancestor of it (the default branch is identical to, or ahead of, it).
_GITHUB_REACHABLE_STATUSES = frozenset({"identical", "behind"})


class TagHostUnsupportedError(Exception):
    """The host does not expose an API this verb needs to create a tag."""


@dataclass(frozen=True)
class TagHost:
    """The host calls one tag creation needs, bound to a repo and a token.

    ``host`` is a label for messages (the API host). ``commit_reachable`` is
    True only when the host positively confirms the commit is on the default
    branch's history; a commit the host does not know is simply not reachable.
    ``create_tag`` returns the host's identifier for what it created, and
    ``tag_commit`` resolves an existing tag to the commit it points at.
    ``list_tags`` is the name of every tag, all pages.
    """

    host: str
    get_default_branch: Callable[[], str]
    commit_reachable: Callable[[str, str], bool]
    tag_exists: Callable[[str], bool]
    create_tag: Callable[[str, str, str | None], str]
    tag_commit: Callable[[str], str]
    list_tags: Callable[[], list[str]]


def _tag_names(
    platform: str, owner: str, repo: str, *, token: str, forgejo_base: str, opener
) -> list[str]:
    """Every tag name of the repository, or GateFactUnavailableError."""
    fetch = list_paging.page_fetcher(
        platform,
        f"/repos/{owner}/{repo}/tags",
        "",
        token=token,
        forgejo_base=forgejo_base,
        opener=opener,
    )
    try:
        tags = list_paging.read_all(
            fetch, key="name", key_type=str, noun="tag", plural="tags", what="tags"
        )
    except list_paging.LIST_READ_ERRORS as exc:
        raise GateFactUnavailableError(f"cannot read the tags of {owner}/{repo}: {exc}") from exc
    return [item["name"] for item in tags]


def github_tag_host(owner: str, repo: str, *, token: str, opener=None) -> TagHost:
    """TagHost for a GitHub repository."""
    base = f"{GITHUB_API_BASE}/repos/{owner}/{repo}"

    def call(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        return request_json(
            method, f"{base}{path}", token, payload, opener=opener, timeout=30,
            opener_factory=no_redirect_opener,
        )

    def read(path: str, what: str) -> tuple[int, Any]:
        try:
            return call("GET", path)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise GateFactUnavailableError(f"cannot read {what} in {owner}/{repo}: {exc}") from exc

    def write(path: str, payload: dict[str, Any], what: str) -> Any:
        try:
            status, body = call("POST", path, payload)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MergeExecutionError(f"GitHub {what} FAILED in {owner}/{repo}: {exc}") from exc
        if status != 201:
            message = body.get("message", "") if isinstance(body, dict) else ""
            detail = f": {message}" if message else ""
            raise MergeExecutionError(
                f"GitHub {what} FAILED in {owner}/{repo}: HTTP {status}{detail}"
            )
        return body

    def ref(tag: str) -> dict[str, Any] | None:
        status, body = read(f"/git/ref/tags/{urllib.parse.quote(tag, safe='')}", f"tag {tag!r}")
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise GateFactUnavailableError(f"cannot read tag {tag!r} in {owner}/{repo}: HTTP {status}")
        return body

    def commit_reachable(commit: str, default_branch: str) -> bool:
        branch = urllib.parse.quote(default_branch, safe="/")
        status, body = read(f"/compare/{branch}...{commit}", f"commit {commit!r}")
        if status in (404, 422):
            return False
        if status != 200 or not isinstance(body, dict):
            raise GateFactUnavailableError(
                f"cannot compare commit {commit!r} with {default_branch!r} in "
                f"{owner}/{repo}: HTTP {status}"
            )
        return body.get("status") in _GITHUB_REACHABLE_STATUSES

    def create_tag(tag: str, commit: str, message: str | None) -> str:
        target = commit
        if message is not None:
            tag_object = write(
                "/git/tags",
                {"tag": tag, "message": message, "object": commit, "type": "commit"},
                f"tag object creation for {tag!r}",
            )
            target = tag_object.get("sha") if isinstance(tag_object, dict) else None
            if not isinstance(target, str) or not target:
                raise MergeExecutionError(
                    f"GitHub tag object creation for {tag!r} in {owner}/{repo} "
                    f"returned no object sha"
                )
        created = write(
            "/git/refs", {"ref": f"refs/tags/{tag}", "sha": target}, f"ref creation for {tag!r}"
        )
        obj = created.get("object") if isinstance(created, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        return sha if isinstance(sha, str) else ""

    def tag_commit(tag: str) -> str:
        found = ref(tag)
        obj = found.get("object") if found else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if not isinstance(sha, str) or not sha:
            raise GateFactUnavailableError(f"tag {tag!r} does not resolve in {owner}/{repo}")
        if obj.get("type") != "tag":
            return sha
        status, body = read(f"/git/tags/{sha}", f"tag object {sha!r}")
        inner = body.get("object") if status == 200 and isinstance(body, dict) else None
        commit = inner.get("sha") if isinstance(inner, dict) else None
        if not isinstance(commit, str) or not commit:
            raise GateFactUnavailableError(
                f"cannot resolve annotated tag {tag!r} in {owner}/{repo}: HTTP {status}"
            )
        return commit

    return TagHost(
        host=urllib.parse.urlsplit(GITHUB_API_BASE).netloc,
        get_default_branch=lambda: github_backend.get_default_branch(
            owner, repo, token=token, opener=opener
        ),
        commit_reachable=commit_reachable,
        tag_exists=lambda tag: ref(tag) is not None,
        create_tag=create_tag,
        tag_commit=tag_commit,
        list_tags=lambda: _tag_names(
            PLATFORM_GITHUB, owner, repo, token=token, forgejo_base="", opener=opener
        ),
    )


def forgejo_tag_host(api_base: str, owner: str, repo: str, *, token: str, opener=None) -> TagHost:
    """TagHost for a Forgejo repository served at *api_base*."""
    host = urllib.parse.urlsplit(api_base).netloc or api_base
    prefix = f"/api/v1/repos/{owner}/{repo}"

    def read(path: str, what: str) -> tuple[int, Any]:
        try:
            status, raw = git_host_api.request(api_base, "GET", f"{prefix}{path}", token, opener=opener)
        except git_host_api.GitHostApiError as exc:
            raise GateFactUnavailableError(f"cannot read {what} in {owner}/{repo}: {exc}") from exc
        return status, git_host_api.parse_json_body(raw) if status == 200 else {}

    def read_tag(tag: str) -> dict[str, Any] | None:
        status, body = read(f"/tags/{urllib.parse.quote(tag, safe='')}", f"tag {tag!r}")
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise GateFactUnavailableError(f"cannot read tag {tag!r} in {owner}/{repo}: HTTP {status}")
        return body

    def commit_reachable(commit: str, default_branch: str) -> bool:
        branch = urllib.parse.quote(default_branch, safe="/")
        status, body = read(f"/compare/{branch}...{commit}", f"commit {commit!r}")
        if status in (404, 422):
            return False
        total = body.get("total_commits") if isinstance(body, dict) else None
        if status != 200 or not isinstance(total, int):
            raise GateFactUnavailableError(
                f"cannot compare commit {commit!r} with {default_branch!r} in "
                f"{owner}/{repo}: HTTP {status}, no total_commits in the response"
            )
        return total == 0

    def create_tag(tag: str, commit: str, message: str | None) -> str:
        payload: dict[str, str] = {"tag_name": tag, "target": commit}
        if message is not None:
            payload["message"] = message
        try:
            _status, raw = git_host_api.request(
                api_base, "POST", f"{prefix}/tags", token,
                body_bytes=json.dumps(payload).encode("utf-8"), opener=opener,
            )
        except git_host_api.GitHostApiError as exc:
            status = re.search(r"returned HTTP (\d+)", str(exc))
            if status and int(status.group(1)) in _UNSUPPORTED_STATUSES:
                raise TagHostUnsupportedError(
                    f"host {host} does not expose a tag-creation API "
                    f"(POST {prefix}/tags answered HTTP {status.group(1)}); "
                    f"refusing to create {tag!r} in {owner}/{repo}"
                ) from exc
            raise MergeExecutionError(
                f"Forgejo tag creation FAILED for {tag!r} in {owner}/{repo}: {exc}"
            ) from exc
        created = git_host_api.parse_json_body(raw)
        ident = created.get("id") if isinstance(created, dict) else None
        return ident if isinstance(ident, str) else ""

    def tag_commit(tag: str) -> str:
        found = read_tag(tag)
        commit = found.get("commit") if found else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not sha:
            raise GateFactUnavailableError(f"tag {tag!r} does not resolve in {owner}/{repo}")
        return sha

    return TagHost(
        host=host,
        get_default_branch=lambda: forgejo_backend.get_default_branch(
            api_base, owner, repo, token=token, opener=opener
        ),
        commit_reachable=commit_reachable,
        tag_exists=lambda tag: read_tag(tag) is not None,
        create_tag=create_tag,
        tag_commit=tag_commit,
        list_tags=lambda: _tag_names(
            PLATFORM_FORGEJO, owner, repo, token=token, forgejo_base=api_base, opener=opener
        ),
    )


__all__ = [
    "TagHost",
    "TagHostUnsupportedError",
    "forgejo_tag_host",
    "github_tag_host",
]
