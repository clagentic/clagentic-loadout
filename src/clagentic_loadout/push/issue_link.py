"""push.issue_link — 'Closes #NN' + 'Task: <id>' trailer normalization and
enforcement.

Wave B slice 3 (lr-09ca, tome #688). normalize_closes_trailer/
enforce_issue_link ported unchanged from the reference push transport
(lr-b493). Load-bearing behavior the task requires preserved: when a caller
asserts a PR closes a specific issue number, the body must carry a matching
GitHub/Forgejo keyword-linking trailer, or the push fails closed before any
push/PR-open call.

SCOPE BOUNDARY (unchanged from the source module): this does not resolve an
opaque task ID to an issue number — the caller supplies the resolved issue
number explicitly. That resolution mechanism lives outside this package.

ONE READER: closing_issue_numbers is the only place that decides whether a
body already names an issue with a closing word. The push, the merge, the
merge-completion comment and the release dispatch all ask it.

TASK-ID TRAILER (lr-eb22f3): normalize_task_trailer grows the SAME PR body
with a `Task: <id>` footer line whenever the caller's dispatch envelope
carried an opaque task_id -- the write-side counterpart to
parse_task_trailer, the one reader of that line, which
release.dispatch.parse_trailers uses on a merged PR body. Kept in THIS module (not a new one) because both
trailers are the same "PR body footer trailer" concern and normalize
together at the same push.verb call site. task_id stays a fully opaque
string here -- no shape validation, no lore coupling, no tracker assumption.

A body may be written by an outsider, so no pattern here lets a blank run over
a line end: that makes a scan of many empty lines quadratic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from clagentic_loadout.platform_detect import DEFAULT_GITHUB_HOSTNAME, PLATFORM_GITHUB
from clagentic_loadout.push.errors import MissingIssueLinkError

#: Digits of the longest issue number; a longer one is no issue, so that every
#: number that is written is read back.
_MAX_ISSUE_DIGITS = 12

#: A `Closes #<int>` trailer on its own line, the form this package writes.
_CLOSES_TRAILER_RE = re.compile(r"(?im)^[ \t]*closes[ \t]+#([0-9]{1,12})(?!\w)")

_KEYWORD = r"(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)"
_SLUG = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
#: The address of an issue; one that goes on after the number is another page.
_ADDRESS = r"https?://[^\s()<>\[\]]+?/issues/[0-9]{1,12}(?!/[^\s.,;:!?)\]>'\"])"
#: A closing word followed by the issue it names. The blank after the word (or
#: its colon) is required.
_CLOSING_REFERENCE_RE = re.compile(
    rf"(?<![\w-]){_KEYWORD}(?:[ \t]*:)?[ \t]+"
    rf"(?P<ref>{_ADDRESS}|(?:{_SLUG})?#[0-9]{{1,12}})(?!\w)",
    re.IGNORECASE,
)

_ISSUE_VALUE_RE = re.compile(
    rf"(?:(?P<host>github|forgejo):)?(?:(?P<slug>{_SLUG})?#)?(?P<number>[0-9]{{1,12}})"
)
_ISSUE_ADDRESS_RE = re.compile(r"(?P<before>.*)/issues/(?P<number>[0-9]{1,12})/?")

_FENCE_OPEN_RE = re.compile(
    r"(?P<quotes>(?:[ \t]*>)*)(?P<indent>[ \t]*)(?P<marker>(?:[-*+]|[0-9]+[.)])[ \t]+)?"
    r"(?P<fence>`{3,}|~{3,})(?P<info>.*)"
)
_QUOTE_RE = re.compile(r"[ \t]*>")
_INDENTED_RE = re.compile(r"(?: {4}|[ ]{0,3}\t)")
#: An HTML comment or an inline code span, whichever starts first; a span does
#: not cross a blank line.
_COMMENT_OR_SPAN_RE = re.compile(
    r"<!--.*?(?:-->|\Z)|(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\1(?!`)", re.DOTALL
)

#: The `Task: <id>` trailer, searched only in the text of a body.
_TASK_TRAILER_RE = re.compile(r"(?im)^[ \t]*task:[ \t]*([^\s\x00]+)[ \t]*$")


@dataclass(frozen=True)
class RepoRef:
    """The repository a pull request lives in: what an issue reference that
    names a repository is compared with. *web_base* is the address its pages
    are under, without the owner and repository."""

    platform: str
    owner: str
    repo: str
    web_base: str = ""

    @classmethod
    def for_platform(cls, platform: str, owner: str, repo: str, api_base: str) -> "RepoRef":
        web_base = f"https://{DEFAULT_GITHUB_HOSTNAME}" if platform == PLATFORM_GITHUB else api_base
        return cls(platform, owner, repo, web_base)


@dataclass(frozen=True)
class IssueRef:
    """One written reference to an issue. The empty fields were not written."""

    number: int
    platform: str = ""
    slug: str = ""
    address: str = ""


def _address_key(netloc: str, path: str) -> str:
    return f"{netloc}{path.rstrip('/')}".lower()


def parse_issue_value(value: object) -> IssueRef | None:
    """*value* as an issue: a positive number, `#n`, `owner/repo#n`, any of
    those after `github:` or `forgejo:`, or the address of an issue. None for
    anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    if isinstance(value, int):
        return IssueRef(value) if 0 < value < 10**_MAX_ISSUE_DIGITS else None
    text = value.strip()
    if text.lower().startswith(("http://", "https://")):
        try:
            parts = urlsplit(text)
        except ValueError:
            return None
        found = _ISSUE_ADDRESS_RE.fullmatch(parts.path)
        if not parts.netloc or found is None or int(found["number"]) < 1:
            return None
        return IssueRef(int(found["number"]), address=_address_key(parts.netloc, found["before"]))
    found = _ISSUE_VALUE_RE.fullmatch(text)
    if found is None or int(found["number"]) < 1:
        return None
    return IssueRef(int(found["number"]), platform=found["host"] or "", slug=found["slug"] or "")


def parse_issue_number(text: str) -> int | None:
    """*text* as a bare issue number, or None."""
    text = text.strip()
    if not (text.isascii() and text.isdigit() and len(text) <= _MAX_ISSUE_DIGITS):
        return None
    return int(text) or None


def in_repository(issue: IssueRef, repo: RepoRef | None) -> bool:
    """True when *issue* is one of *repo*'s. A reference that names no
    repository is; one that names a repository cannot be shown to be when
    *repo* is unknown."""
    if not (issue.platform or issue.slug or issue.address):
        return True
    if repo is None:
        return False
    if issue.platform and issue.platform != repo.platform:
        return False
    slug = f"{repo.owner}/{repo.repo}"
    if issue.slug and issue.slug.lower() != slug.lower():
        return False
    if issue.address:
        base = urlsplit(repo.web_base)
        return issue.address == _address_key(base.netloc, f"{base.path.rstrip('/')}/{slug}")
    return True


@dataclass(frozen=True)
class _Fence:
    """An open code fence: its marks, how many block quotes hold it, and the
    column its container starts at (0 at the top level)."""

    marks: str
    quotes: int
    base: int


def _opened_fence(line: str) -> _Fence | None:
    found = _FENCE_OPEN_RE.match(line)
    if not found or (found["fence"][0] == "`" and "`" in found["info"]):
        return None
    quotes = found["quotes"].count(">")
    indent = found["indent"] + (found["marker"] or "")
    if quotes and indent.startswith(" "):
        indent = indent[1:]
    column = len(indent.expandtabs(4))
    return _Fence(found["fence"], quotes, column if found["marker"] or column > 3 else 0)


def _in_fence(line: str, fence: _Fence) -> str:
    """What *line* is to the open *fence*: its 'content', the line that 'closes'
    it, or the first line after its container 'ended' it. Only a line of the same
    level, indented at most three past it, closes a fence."""
    position = 0
    for _ in range(fence.quotes):
        quote = _QUOTE_RE.match(line, position)
        if quote is None:
            return "ended"
        position = quote.end()
    rest = line[position:]
    if fence.quotes and rest.startswith(" "):
        rest = rest[1:]
    rest = rest.expandtabs(4)
    text = rest.lstrip(" ")
    indent = len(rest) - len(text)
    if text and indent < fence.base:
        return "ended"
    only_marks = text.startswith(fence.marks) and not text.rstrip().strip(fence.marks[0])
    return "closes" if only_marks and indent <= fence.base + 3 else "content"


def _without_code_and_comments(body: str) -> str:
    """*body* with what a host does not read as text blanked: fenced and
    indented code, inline code spans and HTML comments. An indented line after a
    blank one counts as code even inside a list: the error that is left costs a
    second link, never a missing one."""
    kept: list[str] = []
    fence: _Fence | None = None
    indented = False
    blank = True
    for line in body.replace("\r\n", "\n").split("\n"):
        if fence:
            state = _in_fence(line, fence)
            if state != "ended":
                if state == "closes":
                    fence = None
                kept.append("")
                continue
        fence = _opened_fence(line)
        if fence:
            kept.append("")
            continue
        if line.strip():
            indented = bool(_INDENTED_RE.match(line)) and (indented or blank)
        blank = not line.strip()
        kept.append("" if indented else line)
    # A character that is neither blank nor a word, so the words around what is
    # removed do not join into a reference.
    return _COMMENT_OR_SPAN_RE.sub("\x00", "\n".join(kept))


def closing_issue_numbers(body: str, repo: RepoRef | None = None) -> list[int]:
    """The issues of *repo* that *body* names with a closing word, in order of
    appearance."""
    numbers = []
    for found in _CLOSING_REFERENCE_RE.finditer(_without_code_and_comments(body)):
        issue = parse_issue_value(found["ref"])
        if issue is not None and in_repository(issue, repo):
            numbers.append(issue.number)
    return numbers


def add_closing_link(body: str, issue_number: int, repo: RepoRef | None = None) -> str:
    """*body* naming *issue_number* with a closing word: unchanged when it does
    already, else with `Closes #n` on a line of its own, at the end, or at the
    start when the end of the body is not read as text."""
    if issue_number in closing_issue_numbers(body, repo):
        return body
    separator = "" if not body else "\n" if body.endswith("\n") else "\n\n"
    appended = f"{body}{separator}Closes #{issue_number}\n"
    if issue_number in closing_issue_numbers(appended, repo):
        return appended
    return f"Closes #{issue_number}\n\n{body}"


def _trailer_numbers(body: str) -> list[int]:
    """The issues the `Closes #n` trailers of *body* name; #0 is none."""
    found = _CLOSES_TRAILER_RE.findall(_without_code_and_comments(body))
    return [int(number) for number in found if int(number)]


def normalize_closes_trailer(body: str, issue_number: int, repo: RepoRef | None = None) -> str:
    """add_closing_link for a number the caller asserts: a body that already
    has a `Closes #<other>` trailer is left as it is, so enforce_issue_link
    fails the push on the mismatch and caller intent is never overwritten."""
    if issue_number not in closing_issue_numbers(body, repo) and _trailer_numbers(body):
        return body
    return add_closing_link(body, issue_number, repo)


def normalize_task_trailer(body: str, task_id: str) -> str:
    """Ensure *body* carries a `Task: <task_id>` trailer, appending one if
    absent. *task_id* is an opaque work-item ref -- no shape validation, no
    lore coupling (CLAUDE.md rule 6a). Does not rewrite an existing trailer
    for a DIFFERENT task_id -- mirrors normalize_closes_trailer's own
    never-silently-overwrite discipline; a caller who wants a different
    value edits the body itself before calling this."""
    if parse_task_trailer(body) is not None:
        return body
    separator = "\n" if body.endswith("\n") else "\n\n"
    trailer = f"Task: {task_id}\n"
    appended = f"{body}{separator}{trailer}"
    if parse_task_trailer(appended) is None and parse_task_trailer(trailer) is not None:
        return f"{trailer}\n{body}"
    return appended


def parse_task_trailer(body: str) -> str | None:
    """The work item the `Task: <id>` line of *body* names, in any case of
    letters; None without one. A line in code or an HTML comment is not one."""
    found = _TASK_TRAILER_RE.search(_without_code_and_comments(body))
    return found.group(1) if found else None


def parse_closes_issue_number(body: str, repo: RepoRef | None = None) -> int | None:
    """The issue a PR body closes: the first `Closes #NN` trailer on its own
    line, else the first closing reference anywhere in its text; None without
    one. Read out of the body rather than tracked as separate state, so what is
    reported can never drift from what the body says."""
    numbers = _trailer_numbers(body) or closing_issue_numbers(body, repo)
    return numbers[0] if numbers else None


def enforce_issue_link(body: str, issue_number: int | None, repo: RepoRef | None = None) -> None:
    """Fail-closed check: when *issue_number* is supplied, *body* (after
    normalize_closes_trailer has run) MUST name it with a closing word.

    *issue_number* is None in the genuine no-linked-issue case — always
    allowed, no trailer required.

    Raises MissingIssueLinkError on mismatch/absence.
    """
    if issue_number is None:
        return
    if issue_number not in closing_issue_numbers(body, repo):
        raise MissingIssueLinkError(
            f"issue link {issue_number} was supplied but the PR body does "
            f"not carry a matching 'Closes #{issue_number}' trailer. This "
            f"push resolves to a known issue; the link is required. If the "
            f"body already contains a conflicting 'Closes #NN' trailer for "
            f"a different issue number, fix it to reference "
            f"#{issue_number}, or omit the issue link if there is "
            f"genuinely no linked issue."
        )


__all__ = [
    "IssueRef",
    "RepoRef",
    "add_closing_link",
    "closing_issue_numbers",
    "enforce_issue_link",
    "in_repository",
    "normalize_closes_trailer",
    "normalize_task_trailer",
    "parse_closes_issue_number",
    "parse_issue_number",
    "parse_issue_value",
    "parse_task_trailer",
]
