"""merge.branch_cleanup — the one guard over deleting a branch.

Three ways delete through it: loadout-merge and loadout-close-pr
(--delete-branch, after the merge or close is confirmed by readback) and
`clagentic-loadout branches --delete`. None of them deletes unless asked, and
the first two never let the outcome change their own result: it is reported as
a separate BranchDeletion record.

A branch is deleted only when ALL of these hold, each read through the host
API under the same credential:
  - the head repository is the PR's own repository (never a fork);
  - the branch is neither the PR's base branch nor the repository default;
  - no open pull request has it as its base or its head, and the list of open
    pull requests could be read completely;
  - the branch is not protected;
  - the branch tip still equals the expected head SHA.
Any failed condition keeps the branch and names the reason.

The expected head SHA is the PR head as read BEFORE the merge or close call
and passed in by the caller; it is never re-read afterwards, so a push landing
in between is compared against the merged or closed head, not against itself.
Without an expected SHA nothing is deleted.

REMAINING RACE: neither host offers a delete conditional on an expected SHA.
The tip is read immediately before the delete call, so a push landing in the
window between that read and the delete is still lost. The window is one HTTP
round trip; it cannot be closed from the client side. A pull request opened on
the branch after the open ones were listed is not seen either:
`branches --delete` lists them once for the whole call.
"""

from __future__ import annotations

import http.client
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from clagentic_loadout.merge import forgejo_backend, github_backend
from clagentic_loadout.merge.errors import GateFactUnavailableError, MergeExecutionError
from clagentic_loadout.platform_detect import PLATFORM_GITHUB
from clagentic_loadout.transport import git_host_api
from clagentic_loadout.transport.list_paging import (
    LIST_READ_ERRORS,
    ListIncompleteError,
    list_pulls,
)

OUTCOME_DELETED = "deleted"
OUTCOME_KEPT = "kept"
OUTCOME_ERROR = "error"

REASON_HEAD_REPO_UNAVAILABLE = "head-repo-unavailable"
REASON_FORK_HEAD = "fork-head"
REASON_BASE_BRANCH = "base-branch"
REASON_DEFAULT_BRANCH = "default-branch"
REASON_PROTECTED = "protected"
REASON_HEAD_ADVANCED = "head-advanced"
REASON_ALREADY_ABSENT = "branch-absent"
REASON_HEAD_UNKNOWN = "head-unknown"
REASON_BASE_OF_OPEN_PULL = "open-pr-base"
REASON_HEAD_OF_OPEN_PULL = "open-pr-head"
REASON_OPEN_PULLS_UNREADABLE = "open-prs-unreadable"
REASON_HEAD_UNREADABLE = "head-unreadable"
REASON_NO_PULL = "no-pull-request"
REASON_CLOSED_NOT_MERGED = "closed-not-merged"

STATUS_MERGED = "merged"
STATUS_CLOSED = "closed"
STATUS_KEPT = "kept"

#: What a host call of the guard can raise. The first two carry this
#: package's own sentences.
_HOST_ERRORS = (
    GateFactUnavailableError,
    MergeExecutionError,
    git_host_api.GitHostApiError,
    http.client.HTTPException,
    OSError,
    ValueError,
)


@dataclass(frozen=True)
class BranchDeletion:
    """Result of one head-branch deletion attempt. `outcome` is one of
    deleted | kept | error; `reason` is a stable token for kept and a
    human-readable message for error; `detail` carries resolved values and
    `commit` the commit id of a deleted branch."""

    outcome: str
    branch: str
    reason: str = ""
    detail: str = ""
    commit: str = ""

    def to_dict(self) -> dict[str, str]:
        out = {"outcome": self.outcome, "branch": self.branch}
        if self.reason:
            out["reason"] = self.reason
        if self.detail:
            out["detail"] = self.detail
        if self.commit:
            out["commit"] = self.commit
        return out

    def describe(self, owner: str, repo: str) -> str:
        where = f"branch {self.branch!r} in {owner}/{repo}" if self.branch else f"in {owner}/{repo}"
        text = f"branch deletion {self.outcome} -- {where}"
        if self.reason:
            text += f" ({self.reason})"
        if self.detail:
            text += f": {self.detail}"
        return text


def _full_name(repo_obj: Any) -> str:
    name = repo_obj.get("full_name") if isinstance(repo_obj, dict) else None
    return name.lower() if isinstance(name, str) else ""


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def open_pull_use(
    branch: str,
    open_pulls: list[dict],
    owner: str,
    repo: str,
    *,
    own_number: int | None = None,
) -> tuple[str, str, int] | None:
    """(reason, detail, pull request number) when an open pull request uses
    *branch*, else None. A head in another repository is not this branch; a
    head whose repository the host no longer names counts, so that doubt keeps
    the branch."""
    slug = f"{owner}/{repo}".lower()
    for pr in open_pulls:
        number = pr.get("number")
        if _dict(pr.get("base")).get("ref") == branch:
            return REASON_BASE_OF_OPEN_PULL, f"pull request #{number} is open with this base", number
        head = _dict(pr.get("head"))
        if (
            number != own_number
            and head.get("ref") == branch
            and (_full_name(head.get("repo")) or slug) == slug
        ):
            return REASON_HEAD_OF_OPEN_PULL, f"pull request #{number} is open from it", number
    return None


@dataclass(frozen=True)
class BranchJudgement:
    """What may become of one listed branch. `status` is merged, closed or
    kept; `reason` is a stable word and only a kept branch carries one."""

    status: str
    reason: str = ""
    detail: str = ""
    pull_request: int | None = None


def judge_listed_branch(
    branch: str,
    tip: str,
    protected: bool,
    *,
    owner: str,
    repo: str,
    default_branch: str,
    open_pulls: list[dict],
    ended_pulls: list[dict],
    head_of: Callable[[dict], str],
) -> BranchJudgement:
    """Judge a branch that exists. *ended_pulls* are the merged and closed
    pull requests whose head is named *branch*; *head_of* gives the commit one
    of them had when it ended."""

    def kept(reason: str, detail: str = "", pull_request: int | None = None) -> BranchJudgement:
        return BranchJudgement(STATUS_KEPT, reason, detail, pull_request)

    if branch == default_branch:
        return kept(REASON_DEFAULT_BRANCH)
    if protected:
        return kept(REASON_PROTECTED)
    use = open_pull_use(branch, open_pulls, owner, repo)
    if use:
        return kept(use[0], use[1], use[2])

    slug = f"{owner}/{repo}".lower()
    own = [p for p in ended_pulls if _full_name(_dict(p.get("head")).get("repo")) == slug]
    if not own:
        if not ended_pulls:
            return kept(REASON_NO_PULL)
        if any(_full_name(_dict(p.get("head")).get("repo")) for p in ended_pulls):
            return kept(REASON_FORK_HEAD, "only pull requests from a fork use this name")
        return kept(REASON_HEAD_REPO_UNAVAILABLE, "the pull request names no head repository")

    # Merged ones first: a tip that is both a merged and a closed head has landed.
    own.sort(key=lambda p: (not _is_merged(p), -p["number"]))
    unreadable: tuple[str, int] | None = None
    for pr in own:
        number = pr["number"]
        try:
            head_sha = head_of(pr)
        except _HOST_ERRORS as exc:
            unreadable = unreadable or (_failure_text("reading the head", exc), number)
            continue
        if head_sha != tip:
            continue
        if _dict(pr.get("base")).get("ref") == branch:
            return kept(REASON_BASE_BRANCH, "", number)
        status = STATUS_MERGED if _is_merged(pr) else STATUS_CLOSED
        return BranchJudgement(status, pull_request=number)
    if unreadable:
        return kept(REASON_HEAD_UNREADABLE, unreadable[0], unreadable[1])
    return kept(REASON_HEAD_ADVANCED, "the branch tip is the head of none of its pull requests")


def _is_merged(pr: dict) -> bool:
    return bool(pr.get("merged_at")) or pr.get("merged") is True


def _failure_text(step: str, exc: BaseException) -> str:
    """A sentence about a failed host call that holds no error text of another
    module or program."""
    status = getattr(exc.__cause__, "http_status", None)
    with_status = f" (HTTP {status})" if isinstance(status, int) else ""
    return f"{step} failed with {type(exc).__name__}{with_status}"


def delete_if_unchanged(
    branch: str,
    *,
    expected_sha: str,
    get_branch_state: Callable[[str], tuple[str, bool] | None],
    delete_branch: Callable[[str], None],
) -> BranchDeletion:
    """Read the branch and delete it only if it exists, is not protected and
    its tip is *expected_sha*. A host failure is raised."""
    state = get_branch_state(branch)
    if state is None:
        return BranchDeletion(OUTCOME_KEPT, branch, REASON_ALREADY_ABSENT)
    tip, protected = state
    if protected:
        return BranchDeletion(OUTCOME_KEPT, branch, REASON_PROTECTED)
    if tip != expected_sha:
        return BranchDeletion(
            OUTCOME_KEPT, branch, REASON_HEAD_ADVANCED,
            f"branch tip {tip} differs from PR head {expected_sha}",
        )
    delete_branch(branch)
    return BranchDeletion(
        OUTCOME_DELETED, branch, detail=f"head {expected_sha}", commit=expected_sha
    )


def delete_listed_branch(
    branch: str,
    *,
    expected_sha: str,
    get_branch_state: Callable[[str], tuple[str, bool] | None],
    delete_branch: Callable[[str], None],
) -> BranchDeletion:
    """delete_if_unchanged with a host failure reported as outcome=error, in
    words that hold no other module's error text."""
    try:
        return delete_if_unchanged(
            branch,
            expected_sha=expected_sha,
            get_branch_state=get_branch_state,
            delete_branch=delete_branch,
        )
    except _HOST_ERRORS as exc:
        return BranchDeletion(OUTCOME_ERROR, branch, _failure_text("the deletion", exc))


def delete_head_branch(
    owner: str,
    repo: str,
    *,
    expected_head_sha: str,
    get_pr_info: Callable[[], dict[str, Any]],
    get_default_branch: Callable[[], str],
    get_branch_state: Callable[[str], tuple[str, bool] | None],
    delete_branch: Callable[[str], None],
    list_open_pulls: Callable[[], list[dict]],
) -> BranchDeletion:
    """Apply the guard chain and delete the PR's head branch when it passes.
    `expected_head_sha` is the PR head SHA read before the merge or close;
    empty means that read failed, and the branch is kept. Never raises for a
    host failure: that is reported as outcome=error, and a list of open pull
    requests that cannot be read keeps the branch."""
    branch = ""
    try:
        pr = get_pr_info()
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        branch = head.get("ref") or ""
        post_close_sha = head.get("sha") or ""
        if not branch:
            return BranchDeletion(OUTCOME_ERROR, branch, "the PR record carries no head branch")
        if not expected_head_sha:
            return BranchDeletion(
                OUTCOME_KEPT, branch, REASON_HEAD_UNKNOWN,
                "the PR head SHA could not be read before the merge or close",
            )
        pr_sha = expected_head_sha
        if post_close_sha and post_close_sha != pr_sha:
            return BranchDeletion(
                OUTCOME_KEPT, branch, REASON_HEAD_ADVANCED,
                f"PR head {post_close_sha} differs from the merged or closed head {pr_sha}",
            )

        head_repo = _full_name(head.get("repo"))
        if not head_repo:
            return BranchDeletion(
                OUTCOME_KEPT, branch, REASON_HEAD_REPO_UNAVAILABLE,
                "the PR record names no head repository",
            )
        base_repo = _full_name(base.get("repo")) or f"{owner}/{repo}".lower()
        if head_repo != base_repo or head_repo != f"{owner}/{repo}".lower():
            return BranchDeletion(
                OUTCOME_KEPT, branch, REASON_FORK_HEAD,
                f"head repository {head_repo!r} is not {owner}/{repo}",
            )

        if branch == base.get("ref"):
            return BranchDeletion(OUTCOME_KEPT, branch, REASON_BASE_BRANCH)
        default_branch = get_default_branch()
        if branch == default_branch:
            return BranchDeletion(OUTCOME_KEPT, branch, REASON_DEFAULT_BRANCH)

        try:
            open_pulls = list_open_pulls()
        except LIST_READ_ERRORS as exc:
            return BranchDeletion(
                OUTCOME_KEPT, branch, REASON_OPEN_PULLS_UNREADABLE,
                str(exc) if isinstance(exc, ListIncompleteError)
                else _failure_text("reading the open pull requests", exc),
            )
        use = open_pull_use(branch, open_pulls, owner, repo, own_number=pr.get("number"))
        if use:
            return BranchDeletion(OUTCOME_KEPT, branch, use[0], use[1])

        return delete_if_unchanged(
            branch,
            expected_sha=pr_sha,
            get_branch_state=get_branch_state,
            delete_branch=delete_branch,
        )
    except (GateFactUnavailableError, MergeExecutionError) as exc:
        return BranchDeletion(OUTCOME_ERROR, branch, str(exc))
    except _HOST_ERRORS as exc:
        return BranchDeletion(OUTCOME_ERROR, branch, _failure_text("the deletion", exc))


def host_branch_ops(
    platform: str,
    owner: str,
    repo: str,
    *,
    token: str,
    git_host_base: str,
    opener=None,
) -> dict[str, Callable[..., Any]]:
    """The host calls delete_head_branch takes, for one repository under one
    token. Nothing is called here."""
    if platform == PLATFORM_GITHUB:
        backend, at = github_backend, (owner, repo)
    else:
        backend, at = forgejo_backend, (git_host_base, owner, repo)
    auth = {"token": token, "opener": opener}
    return {
        "get_default_branch": lambda: backend.get_default_branch(*at, **auth),
        "get_branch_state": lambda branch: backend.get_branch_state(*at, branch, **auth),
        "delete_branch": lambda branch: backend.delete_branch(*at, branch, **auth),
        "list_open_pulls": lambda: list_pulls(
            platform, owner, repo, state="open", token=token,
            forgejo_base=git_host_base, opener=opener,
        ),
    }


__all__ = [
    "BranchDeletion",
    "BranchJudgement",
    "OUTCOME_DELETED",
    "OUTCOME_ERROR",
    "OUTCOME_KEPT",
    "delete_head_branch",
    "delete_listed_branch",
    "host_branch_ops",
    "judge_listed_branch",
    "open_pull_use",
]
