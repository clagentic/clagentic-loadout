"""push.issue_link_step -- the push's part of the issue lookup: put the closing
link into a body that is about to be written, or into the pull request that is
open already. Nothing here refuses a push: every failure ends in a Finding the
verb reports."""

from __future__ import annotations

import sys
from collections.abc import Callable

from clagentic_loadout.issue_lookup import (
    STATUS_ADDED,
    STATUS_ISSUE,
    STATUS_LOOKUP_FAILED,
    STATUS_NOT_WRITTEN,
    STATUS_PRESENT,
    Finding,
    LookupFailed,
    Settings,
    choose_work_item,
    find_issue,
    load_settings,
)
from clagentic_loadout.push.errors import PrOpenError
from clagentic_loadout.push.issue_link import RepoRef, add_closing_link


class IssueLinkStep:
    """One push's issue link. Off (every method does nothing) unless the user
    config turns the lookup on. *issue_number* is the caller's own answer,
    which replaces the lookup."""

    def __init__(
        self, *, issue_number: int | None, issue_task: str | None, task_id: str | None,
        repo: RepoRef, token: str,
    ) -> None:
        self._issue_number = issue_number
        self._sources = (issue_task, task_id)
        self._repo = repo
        self._token = token
        self._settings: Settings | None = None
        self._unusable: Finding | None = None
        self.finding: Finding | None = None
        try:
            self._settings = load_settings()
        except LookupFailed as exc:
            self._unusable = Finding(STATUS_LOOKUP_FAILED, reason=str(exc))

    @property
    def enabled(self) -> bool:
        return self._settings is not None or self._unusable is not None

    def linked(self, body: str) -> str:
        """*body* as it is to be written: with the link when an issue is known."""
        if not self.enabled:
            return body
        found = self._find(body)
        if found.status != STATUS_ISSUE:
            self.finding = found
            return body
        linked = add_closing_link(body, found.issue, self._repo)
        self.finding = Finding(STATUS_ADDED if linked != body else STATUS_PRESENT, found.issue)
        return linked

    def _find(self, body: str) -> Finding:
        if self._issue_number is not None:
            return Finding(STATUS_ISSUE, self._issue_number)
        if self._unusable:
            return self._unusable
        return find_issue(
            self._settings, choose_work_item(*self._sources, body=body), self._repo, hidden=(self._token,)
        )

    def link_open_pr(self, read_body: Callable[[], str], write_body: Callable[[str], None]) -> None:
        """Add the link to the open pull request, leaving the rest of its body."""
        if not self.enabled:
            return
        current = self.read(read_body)
        if current is None:
            return
        linked = self.linked(current)
        if linked == current:
            return
        try:
            write_body(linked)
        except PrOpenError as exc:
            self.finding = Finding(STATUS_NOT_WRITTEN, self.finding.issue, str(exc))

    def read(self, read_body: Callable[[], str]) -> str | None:
        """The open pull request's body, or None with the failure as the finding."""
        try:
            return read_body()
        except PrOpenError as exc:
            self.finding = Finding(
                STATUS_NOT_WRITTEN, reason=f"the pull request body could not be read: {exc}"
            )
            return None

    def report(self, result: dict) -> None:
        """Say what happened, on stderr and in the JSON *result*."""
        if self.finding is None:
            return
        print(f"push: {self.finding.text()}", file=sys.stderr)
        result["issue_link"] = self.finding.as_dict()
