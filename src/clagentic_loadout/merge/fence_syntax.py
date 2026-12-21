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
  - a run of three or more tildes ANYWHERE in the value. A tilde fence opens at a
    line start, but a container prefix ("- ", "> ", "1. ") moves it off the first
    column and line-end rules differ between renderers (a bare CR ends a line in
    CommonMark), so no line-start condition is a safe one. No structural value
    needs three tildes in a row.

What does NOT count: the plain word `review-result`, or any other text that is not
fence syntax. A repository path such as `schemas/review-result.schema.json` is
ordinary data and must be postable. One or two backticks or tildes are ordinary.
"""

from __future__ import annotations

import re

_FENCE_RUN = re.compile(r"`{3,}|~{3,}")


def find_fence_syntax(value: str) -> str | None:
    """Return the offending fence-syntax fragment in *value*, or None if clean."""
    match = _FENCE_RUN.search(value)
    return match.group(0) if match else None


def neutralize_fence_syntax(value: str) -> str:
    """*value* with every fence-syntax run made inert, for prose the tool writes.

    A backslash goes before each character of a run of three or more backticks or
    tildes. Markdown renders the escaped characters literally, and
    `find_fence_syntax` finds nothing in the result. Single and double backticks
    and tildes are untouched.
    """
    return _FENCE_RUN.sub(lambda m: "".join(f"\\{char}" for char in m.group(0)), value)


def escape_json_fence_chars(serialized: str) -> str:
    """The JSON text *serialized* with every backtick and tilde written as a
    unicode escape. Neither character is ever JSON syntax outside a string, so
    the result parses to the same value with any JSON parser while the raw text
    can carry no fence run, whatever a string value holds."""
    return serialized.replace("`", "\\u0060").replace("~", "\\u007e")


__all__ = ["escape_json_fence_chars", "find_fence_syntax", "neutralize_fence_syntax"]
