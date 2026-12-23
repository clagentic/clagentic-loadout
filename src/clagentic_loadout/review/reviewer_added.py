"""review.reviewer_added — a finding the reviewer added, held to the diff.

`apply-drops` puts such a finding into the judged findings, offline. `post` has
the host's diff, and holds it to the rule a review run gives its engine: the line
is one the diff shows on the new side inside a hunk, added or unchanged. Its
fingerprint comes from the text of that line, as for a finding of the run, so
later rounds, rulings and clearance treat the two alike.

The diff is read by the two readers a review already uses
(review.changed_lines, review.chunking); there is no parser of its own here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from clagentic_loadout.review.changed_lines import added_lines
from clagentic_loadout.review.chunking import Chunk
from clagentic_loadout.review.finding_identity import KEY_FINGERPRINT, compute_fingerprint


def pin_to_diff(findings: Sequence[dict[str, Any]], diff_text: str) -> list[str]:
    """Give each of *findings* the fingerprint of its line in *diff_text*, in
    place, and return ``file:line`` and why for each one the diff does not show.
    A blank line gives no fingerprint. Raises DiffUnreadableError when the text
    cannot be read, so nothing is said about any line."""
    listed = added_lines(diff_text)
    whole = Chunk(index=1, text=diff_text, files=(), lines=0)
    unshown: list[str] = []
    for finding in findings:
        file_name, line = finding["file"], finding["line"]
        if file_name not in listed:
            unshown.append(f"{file_name}:{line} (the diff does not list the file)")
            continue
        text = whole.new_side_line_text(file_name, line)
        if text is None:
            unshown.append(f"{file_name}:{line} (the line is outside every hunk of the file)")
            continue
        fingerprint = compute_fingerprint(file_name, finding["rule_id"], text)
        if fingerprint is not None:
            finding[KEY_FINGERPRINT] = fingerprint
    return unshown


__all__ = ["pin_to_diff"]
