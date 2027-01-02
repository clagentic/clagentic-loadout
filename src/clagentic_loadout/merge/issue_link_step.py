"""merge.issue_link_step -- the merge's part of the issue link.

`decide` runs after the gates and writes nothing: it takes the answer given by
hand, or looks the issue up, and refuses when neither can be had. `ensure` runs
right before the merge and makes the pull request hold the closing link.

Off unless the user config names a lookup command, except that an answer given
with --issue counts either way.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass

from clagentic_loadout.issue_lookup import (
    STATUS_ADDED,
    STATUS_ISSUE,
    STATUS_LOOKUP_FAILED,
    STATUS_NO_WORK_ITEM,
    STATUS_PRESENT,
    Finding,
    LookupFailed,
    choose_work_item,
    find_issue,
    load_settings,
)
from clagentic_loadout.push.errors import PrOpenError
from clagentic_loadout.push.issue_link import (
    RepoRef,
    add_closing_link,
    closing_issue_numbers,
    parse_issue_number,
)

NO_ISSUE_ANSWER = "none"
LOOKUP_ATTEMPTS = 3
LOOKUP_PAUSE_SECONDS = 1.0

_AGAIN = "Nothing was merged. The merge can be run again"
_BY_HAND = f"--issue <n> or --issue {NO_ISSUE_ANSWER} gives the answer by hand"


class IssueLinkRefused(Exception):
    """The merge stops: the link of a known issue is not there, or whether
    there is an issue cannot be told."""


class IssueLinkHeadMoved(Exception):
    """The head changed while the link was written. The message says so."""


@dataclass(frozen=True)
class Decision:
    """*issue* is the number the pull request must name, or None. *by_hand* is
    the answer as given with --issue, for the record of the merge. *looked_up*
    says a lookup ran, which takes time the head can move in."""

    issue: int | None = None
    by_hand: str | None = None
    looked_up: bool = False


def issue_answer(text: str) -> "int | str":
    """The --issue value: a positive issue number, or 'none'."""
    if text.strip().lower() == NO_ISSUE_ANSWER:
        return NO_ISSUE_ANSWER
    number = parse_issue_number(text)
    if number is not None:
        return number
    raise argparse.ArgumentTypeError(f"{text!r} is not an issue number or {NO_ISSUE_ANSWER!r}")


def decide(
    *,
    by_hand: "int | str | None",
    issue_task: str | None,
    task_id: str | None,
    repo: RepoRef,
    token: str,
    read_body: Callable[[], str],
    say: Callable[[str], None],
) -> Decision:
    """What the merge has to ensure. *read_body* is read only when a lookup is
    made; *say* takes a line for the caller. Raises IssueLinkRefused."""
    if by_hand == NO_ISSUE_ANSWER:
        say("issue given by hand: none; nothing is added")
        return Decision(by_hand=f"--issue {NO_ISSUE_ANSWER}")
    if by_hand is not None:
        say(f"issue given by hand: #{by_hand}")
        return Decision(issue=by_hand, by_hand=f"--issue {by_hand}")
    try:
        settings = load_settings()
    except LookupFailed as exc:
        raise IssueLinkRefused(f"the issue lookup failed: {exc}. {_AGAIN} once the setting is usable; {_BY_HAND}.")
    if settings is None:
        return Decision()
    found = find_issue(
        settings,
        choose_work_item(issue_task, task_id, body=read_body()),
        repo,
        hidden=(token,),
        attempts=LOOKUP_ATTEMPTS,
        pause_seconds=LOOKUP_PAUSE_SECONDS,
    )
    if found.status == STATUS_NO_WORK_ITEM:
        raise IssueLinkRefused(
            "neither a work item nor an answer by hand was given (no --issue-task, --task-id or "
            f"'Task:' line that names one). {_AGAIN} with --issue-task <id>, or with --issue "
            f"{NO_ISSUE_ANSWER} when there is no issue."
        )
    if found.status == STATUS_LOOKUP_FAILED:
        raise IssueLinkRefused(f"{found.text()} ({LOOKUP_ATTEMPTS} tries). {_AGAIN}; {_BY_HAND}.")
    if found.status != STATUS_ISSUE:
        say(found.text())
        return Decision(looked_up=True)
    return Decision(issue=found.issue, looked_up=True)


def describe_plan(issue: int, body: str, repo: RepoRef) -> str:
    """What the merge would do about *issue*, for a run that writes nothing."""
    if issue in closing_issue_numbers(body, repo):
        return Finding(STATUS_PRESENT, issue).text()
    return f"the merge would add 'Closes #{issue}' to the pull request"


def require_head(head: str, gated_head: str) -> None:
    """Raises IssueLinkHeadMoved when *head* is not the one the gates judged."""
    if head != gated_head:
        raise IssueLinkHeadMoved(
            f"the head is {head!r} and the gates judged {gated_head!r}. Nothing was merged."
        )


def ensure(
    issue: int,
    *,
    repo: RepoRef,
    gated_head: str,
    read_pr: Callable[[], "tuple[str, str]"],
    write_body: Callable[[str], None],
) -> "tuple[str, Finding]":
    """Make the pull request name *issue* and read it back. *read_pr* returns
    (body, head sha). Returns the body the pull request holds and what was done.
    Raises IssueLinkRefused, or IssueLinkHeadMoved when the head is no longer
    *gated_head*."""
    body, head = read_pr()
    require_head(head, gated_head)
    linked = add_closing_link(body, issue, repo)
    status = STATUS_PRESENT
    if linked != body:
        try:
            write_body(linked)
        except PrOpenError as exc:
            raise IssueLinkRefused(
                f"the closing link for #{issue} could not be written: {exc}. {_AGAIN}; {_BY_HAND}."
            ) from exc
        body, head = read_pr()
        status = STATUS_ADDED
    if issue not in closing_issue_numbers(body, repo):
        raise IssueLinkRefused(
            f"the closing link for #{issue} could not be written: the pull request read back "
            f"does not hold it. {_AGAIN}; {_BY_HAND}."
        )
    require_head(head, gated_head)
    return body, Finding(status, issue)
