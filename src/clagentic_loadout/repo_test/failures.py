"""repo_test.failures — the bounded, redacted failure records ``test report
--failures`` prints.

One record per failed case, in report order. Each text value is redacted WHOLE
with the push-diagnostics redaction (URL userinfo, ``Authorization`` values,
bearer/token literals, terminal escapes and control characters), and only the
redacted output is cut to size, so a secret straddling a cap cannot leave a
recognisable prefix behind. An over-cap value keeps its start and its end, with
the truncation marker in the middle: the end is where a traceback names its
exception, and it is at least half the cap. A value whose raw length is over the redaction
ceiling is not read at all: it is replaced by a marker that counts its
characters. The caps count characters of message and excerpt text, before JSON
escaping, and exclude the truncation markers; the total also counts each
record's id.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from clagentic_loadout.push.push_redaction import redact_push_secrets
from clagentic_loadout.repo_test.junit import FailedCase

MESSAGE_CAP_CHARS = 1_000
EXCERPT_CAP_CHARS = 4_000
TOTAL_CAP_CHARS = 40_000

# A value longer than this many characters is never redacted or emitted.
REDACTION_CEILING_CHARS = 8 * 1024 * 1024


def _bounded(text: str, cap: int) -> tuple[str, str, int]:
    """*text* redacted whole and then cut to at most *cap* characters: the
    ``(head, tail, dropped)`` parts, where *dropped* counts the characters cut
    from the middle (counted after redaction). The tail is the larger half, since
    Python prints the exception last. Over the ceiling, the marker alone and no
    text, cut to *cap* like any other value so the total cap holds."""
    cap = max(0, cap)
    if len(text) > REDACTION_CEILING_CHARS:
        marker = f"[omitted: value of {len(text)} characters exceeds the 8 MiB redaction ceiling]"
        return marker[:cap], "", 0
    redacted = redact_push_secrets(text)
    if len(redacted) <= cap:
        return redacted, "", 0
    tail_len = (cap + 1) // 2
    return redacted[: cap - tail_len], redacted[len(redacted) - tail_len :], len(redacted) - cap


def _with_marker(head: str, tail: str, dropped: int) -> str:
    return f"{head}...[truncated: {dropped} characters dropped]...{tail}" if dropped else head


def bound_failures(cases: Sequence[FailedCase]) -> list[dict[str, Any]]:
    """Records ``{id, kind, message, excerpt}`` for *cases*. When the total cap is
    reached, the remaining cases are replaced by one last record with only
    ``omitted_cases`` and ``note`` (it has no ``id``)."""
    records: list[dict[str, Any]] = []
    remaining = TOTAL_CAP_CHARS
    for index, case in enumerate(cases):
        if remaining <= 0:
            omitted = len(cases) - index
            records.append(
                {
                    "omitted_cases": omitted,
                    "note": f"output cap of {TOTAL_CAP_CHARS} characters reached; {omitted} failed case(s) not shown",
                }
            )
            break
        test_id = _bounded(case.test_id, min(MESSAGE_CAP_CHARS, remaining))
        remaining -= len(test_id[0]) + len(test_id[1])
        message = _bounded(case.message, min(MESSAGE_CAP_CHARS, remaining))
        remaining -= len(message[0]) + len(message[1])
        excerpt = _bounded(case.text, min(EXCERPT_CAP_CHARS, remaining))
        remaining -= len(excerpt[0]) + len(excerpt[1])
        records.append(
            {
                "id": _with_marker(*test_id),
                "kind": case.kind,
                "message": _with_marker(*message),
                "excerpt": _with_marker(*excerpt),
            }
        )
    return records


__all__ = [
    "EXCERPT_CAP_CHARS",
    "MESSAGE_CAP_CHARS",
    "REDACTION_CEILING_CHARS",
    "TOTAL_CAP_CHARS",
    "bound_failures",
]
