"""merge.fence_syntax — the one predicate for fence-shaped caller text.

A tool-constructed verdict comment must never carry fence syntax it did not emit
itself: caller data that could open or close a fenced block could smuggle a second
verdict block into the body. Every field the body builder and the findings-state
validator accept goes through `find_fence_syntax`, so there is exactly one
definition of "fence-shaped".

What counts as fence syntax:

  - a run of three or more backticks ANYWHERE in the value. The verdict reader's
    own fence pattern is not anchored to a line start, so a backtick run in the
    middle of a line can still open a block it recognises.
  - a run of three or more tildes at the START of a line (after optional
    indentation), the only position where a tilde run is a fence.

What does NOT count: the plain word `review-result`, or any other text that is not
fence syntax. A repository path such as `schemas/review-result.schema.json` is
ordinary data and must be postable.
"""

from __future__ import annotations

import re

_BACKTICK_RUN = re.compile(r"`{3,}")
# A line starts at the text start or after \n or \r: CommonMark ends a line on a
# bare \r too, which re.MULTILINE's ^ does not see.
_LINE_START = r"(?:\A|(?<=[\r\n]))"
_TILDE_FENCE_LINE = re.compile(_LINE_START + r"[ \t]*~{3,}")


def find_fence_syntax(value: str) -> str | None:
    """Return the offending fence-syntax fragment in *value*, or None if clean."""
    match = _BACKTICK_RUN.search(value)
    if match:
        return match.group(0)
    match = _TILDE_FENCE_LINE.search(value)
    if match:
        return match.group(0).strip()
    return None


_BACKTICK_RUN_SUB = re.compile(r"`{3,}")
_TILDE_FENCE_SUB = re.compile(_LINE_START + r"([ \t]*)(~{3,})")


def neutralize_fence_syntax(value: str) -> str:
    """*value* with every fence-syntax run made inert, for prose the tool writes.

    A backslash goes before each backtick of a run of three or more, and before
    the first tilde of a line-start tilde run. Markdown renders the escaped
    characters literally, and `find_fence_syntax` finds nothing in the result.
    Single and double backticks and mid-line tildes are untouched.
    """
    value = _BACKTICK_RUN_SUB.sub(lambda m: "\\`" * len(m.group(0)), value)
    return _TILDE_FENCE_SUB.sub(lambda m: f"{m.group(1)}\\{m.group(2)}", value)


def escape_json_fence_chars(serialized: str) -> str:
    """The JSON text *serialized* with every backtick and tilde written as a
    unicode escape. Neither character is ever JSON syntax outside a string, so
    the result parses to the same value with any JSON parser while the raw text
    can carry no fence run, whatever a string value holds."""
    return serialized.replace("`", "\\u0060").replace("~", "\\u007e")


__all__ = ["escape_json_fence_chars", "find_fence_syntax", "neutralize_fence_syntax"]
