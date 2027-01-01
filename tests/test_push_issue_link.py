"""test_push_issue_link.py — tests for clagentic_loadout.push.issue_link
(lr-09ca, Wave B slice 3).
"""

from __future__ import annotations

import time

import pytest

from clagentic_loadout.push.errors import MissingIssueLinkError
from clagentic_loadout.push.issue_link import (
    RepoRef,
    add_closing_link,
    closing_issue_numbers,
    enforce_issue_link,
    normalize_closes_trailer,
    normalize_task_trailer,
    parse_closes_issue_number,
    parse_task_trailer,
)


class TestNormalizeClosesTrailer:
    def test_appends_trailer_when_absent(self):
        result = normalize_closes_trailer("some body text", 42)
        assert "Closes #42" in result

    def test_no_change_when_trailer_already_present(self):
        body = "some body text\n\nCloses #42\n"
        assert normalize_closes_trailer(body, 42) == body

    def test_case_insensitive_keyword_recognized(self):
        body = "fixes the bug\n\ncloses #42\n"
        assert normalize_closes_trailer(body, 42) == body

    def test_does_not_overwrite_trailer_for_different_issue(self):
        body = "some body\n\nCloses #99\n"
        result = normalize_closes_trailer(body, 42)
        # Existing trailer for a different issue is left untouched -- the
        # mismatch is caught by enforce_issue_link, not silently rewritten.
        assert "Closes #99" in result
        assert "Closes #42" not in result

    def test_separator_when_body_does_not_end_in_newline(self):
        result = normalize_closes_trailer("no trailing newline", 7)
        assert result == "no trailing newline\n\nCloses #7\n"

    def test_separator_when_body_ends_in_newline(self):
        result = normalize_closes_trailer("has trailing newline\n", 7)
        assert result == "has trailing newline\n\nCloses #7\n"


class TestParseClosesIssueNumber:
    """lr-eb22f3: the read-back side merge.attestation relies on -- parsing
    the issue number out of a PR body's own trailer, never from a lore
    field."""

    def test_returns_number_when_trailer_present(self):
        assert parse_closes_issue_number("body\n\nCloses #42\n") == 42

    def test_returns_none_when_absent(self):
        assert parse_closes_issue_number("body with no trailer") is None

    def test_case_insensitive_keyword(self):
        assert parse_closes_issue_number("body\n\ncloses #7\n") == 7

    def test_empty_body_returns_none(self):
        assert parse_closes_issue_number("") is None


class TestNormalizeTaskTrailer:
    """lr-eb22f3: the write-side 'Task: <id>' trailer -- kept grammar-
    identical to release.dispatch._TASK_TRAILER_RE so the two sides agree."""

    def test_appends_trailer_when_absent(self):
        result = normalize_task_trailer("some body text", "lr-eb22f3")
        assert "Task: lr-eb22f3" in result

    def test_no_change_when_trailer_already_present(self):
        body = "some body text\n\nTask: lr-eb22f3\n"
        assert normalize_task_trailer(body, "lr-eb22f3") == body

    def test_does_not_overwrite_trailer_for_different_task_id(self):
        body = "some body\n\nTask: lr-other\n"
        result = normalize_task_trailer(body, "lr-eb22f3")
        assert "Task: lr-other" in result
        assert "Task: lr-eb22f3" not in result

    def test_separator_when_body_does_not_end_in_newline(self):
        result = normalize_task_trailer("no trailing newline", "lr-1")
        assert result == "no trailing newline\n\nTask: lr-1\n"

    def test_separator_when_body_ends_in_newline(self):
        result = normalize_task_trailer("has trailing newline\n", "lr-1")
        assert result == "has trailing newline\n\nTask: lr-1\n"

    def test_coexists_with_closes_trailer(self):
        body = normalize_closes_trailer("some body", 42)
        body = normalize_task_trailer(body, "lr-eb22f3")
        assert "Closes #42" in body
        assert "Task: lr-eb22f3" in body


class TestEnforceIssueLink:
    def test_none_issue_number_always_allowed(self):
        enforce_issue_link("no trailer at all", None)  # no raise

    def test_matching_trailer_passes(self):
        enforce_issue_link("body\n\nCloses #42\n", 42)  # no raise

    def test_missing_trailer_raises(self):
        with pytest.raises(MissingIssueLinkError):
            enforce_issue_link("body with no trailer", 42)

    def test_mismatched_trailer_raises(self):
        with pytest.raises(MissingIssueLinkError):
            enforce_issue_link("body\n\nCloses #99\n", 42)

    def test_error_message_names_the_expected_issue_number(self):
        with pytest.raises(MissingIssueLinkError) as exc_info:
            enforce_issue_link("body", 42)
        assert "42" in str(exc_info.value)


_REPO = RepoRef("github", "some-owner", "some-repo", "https://github.com")

#: (body, the issues of this repository it names with a closing word)
_READINGS = [
    *[(f"{word} #5", [5]) for word in (
        "close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved",
        "CLOSES", "Fixes:",
    )],
    ("This change fixes #5 and resolves #6.", [5, 6]),
    ("Closes some-owner/some-repo#5", [5]),
    ("Closes Some-Owner/Some-Repo#5", [5]),
    ("Closes https://github.com/some-owner/some-repo/issues/5", [5]),
    ("Closes other-owner/some-repo#5", []),
    ("Closes https://github.com/other-owner/some-repo/issues/5", []),
    ("Closes https://git-host.example.com/some-owner/some-repo/issues/5", []),
    ("see #5, encloses #6, auto-fix #7, closes#8", []),
    ("`Closes #5`", []),
    ("``a ` closes #5``", []),
    ("closes `x` #5", []),
    ("```\nCloses #5\n```", []),
    ("  ~~~text\nCloses #5\n  ~~~", []),
    ("```\nunclosed\nCloses #5", []),
    ("text\n\n    Closes #5", []),
    ("<!-- Closes #5 -->", []),
    ("<!--\nCloses #5", []),
    ("```\n<!--\n```\nCloses #5", [5]),
    ("a lone ` tick\n\nCloses #5 `", [5]),
    ("- item\n  Closes #5\r\n", [5]),
    ("```\n> ```\nCloses #5\n```", []),
    ("```\n    ```\nCloses #5\n```", []),
    ("```\n   ```\nCloses #5", [5]),
    ("> ```\n> Closes #5\n> ```\nCloses #6", []),
    ("> ```\n> x\n\nCloses #5", []),
    ("- ```\n  Closes #5\n  ```\nCloses #6", []),
    ("- item\n\n    ```\n    Closes #5\n    ```\n\nCloses #6", []),
    ("Text.\n\n```\nCloses #9\n```\n\nCloses #5", [5]),
    ("  ```\n  x\n  ```\nCloses #5", [5]),
    ("- a\n\n  ```\nfoo\n```\nCloses #5", []),
    ("````\n```\nCloses #5\n````\nCloses #6", [6]),
    ("```\n~~~\nCloses #5", []),
    ("```x``` first.\nCloses #5", [5]),
    ("# Title\n    Closes #5", []),
    ("```\nx\n```\n    Closes #5", []),
    ("\tCloses #5", []),
    ("> Closes #5", []),
    (">     Closes #5", []),
    ("<!--\n```\n-->\nCloses #5", []),
    ("<!-- ``` -->\nCloses #5", []),
    ("``` <!--\n```\nCloses #5", []),
    ("text\n    <!--\nCloses #5\n-->", []),
    ("<!-- a -->\nCloses #5", [5]),
    ("<pre>\nCloses #5\n</pre>", []),
    ("Closes https://github.com/some-owner/some-repo/issues/5/comments", []),
    ("Closes https://github.com/some-owner/some-repo/issues/5/.", [5]),
    ("Closes https://github.com/some-owner/some-repo/issues/5#issuecomment-1", [5]),
    ("Closes #0", []),
    ("Closes #1000000000000", []),
]


@pytest.mark.parametrize("body, numbers", _READINGS)
def test_closing_references(body, numbers):
    assert closing_issue_numbers(body, _REPO) == numbers


@pytest.mark.parametrize(
    "body", ["", "Text.", "<!-- unclosed", "Closes #9", *(body for body, _numbers in _READINGS)]
)
def test_an_added_link_is_read_as_one(body):
    linked = add_closing_link(body, 5, _REPO)
    assert 5 in closing_issue_numbers(linked, _REPO)
    assert body in linked
    assert add_closing_link(linked, 5, _REPO) == linked


@pytest.mark.parametrize("body, work_item", [
    ("Text.\r\nTASK: WI-7 \r\n", "WI-7"),
    ("```\nTask: WI-7\n```", None),
    ("<!-- \nTask: WI-7\n-->", None),
    ("    Task: WI-7", None),
    ("Task: `WI-7`", None),
    ("Task:\nWI-7", None),
    ("<!--\nTask: WI-6\n-->\nTask: WI-7", "WI-7"),
])
def test_the_task_line(body, work_item):
    assert parse_task_trailer(body) == work_item
    assert parse_task_trailer(normalize_task_trailer(body, "WI-9")) == (work_item or "WI-9")


def test_a_zero_trailer_is_no_issue():
    assert parse_closes_issue_number("Closes #0\n") is None
    assert parse_closes_issue_number(normalize_closes_trailer("Closes #0\n", 5)) == 5


def test_a_body_of_blank_lines_is_read_quickly():
    body = "\n" * 65000
    started = time.monotonic()
    parse_closes_issue_number(body)
    parse_task_trailer(body)
    normalize_closes_trailer(body, 5)
    assert time.monotonic() - started < 5
