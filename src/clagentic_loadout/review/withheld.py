"""review.withheld — candidates a reviewer keeps out of the posted comment.

`apply-drops` writes them, in full, to a file of their own; `post` reads that file
and takes each of them out of everything the comment is built from. The comment
and its fence carry only the two counts (merge.fence_state). One withheld as
open counts against the verdict without being shown.

A candidate is matched as review.dropped_overlap matches a dropped one, by
``file:line:rule_id`` and message, with runs of whitespace counted as one space
because a dropped entry and a scanner hit carry their message on one line.

The judged findings `apply-drops` writes state how many candidates were withheld,
so that a `post` given no withheld input, or another one, is refused instead of
posting as if nothing, or less, had been withheld.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from clagentic_loadout.merge.fence_state import (
    KEY_DROPPED,
    KEY_RESOLVED,
    KEY_SEEN_IN_SOME_PASSES,
    KEY_STABILITY,
    WITHHELD_OPEN,
    WITHHELD_STATES,
)
from clagentic_loadout.review.dropped_overlap import candidate_id, is_listed, messages_by_id
from clagentic_loadout.review.evaluate import OUTCOME_BLOCKED, OUTCOME_CLEAN, Verdict
from clagentic_loadout.review.scanner_findings import Ingestion, finding_rule_id
from clagentic_loadout.review.scanner_input import ScannerInput

#: The key of the judged findings document that states the counts. It is left out
#: when nothing is withheld, and it never reaches the comment or its fence.
KEY_WITHHELD_COUNTS = "withheld_counts"


class WithheldError(ValueError):
    """The withheld input cannot be used."""


def _collapsed(message: str) -> str:
    return " ".join(message.split())


def counts_of(entries: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """How many of *entries* are withheld in each state."""
    states = [entry["state"] for entry in entries]
    return {state: states.count(state) for state in WITHHELD_STATES}


@dataclass(frozen=True)
class Withheld:
    """The withheld candidates of one post; empty when none were staged."""

    entries: tuple[dict[str, Any], ...] = ()

    def counts(self) -> dict[str, int]:
        return counts_of(self.entries)

    @property
    def open_count(self) -> int:
        return self.counts()[WITHHELD_OPEN]

    def matches_findings(self, findings_raw: bytes) -> bool:
        """Whether these are as many candidates, in each state, as the findings
        document in *findings_raw* states were withheld. A document that states
        none, a bare array included, states zero of each."""
        document = json.loads(findings_raw.decode("utf-8"))
        stated = document.get(KEY_WITHHELD_COUNTS) if isinstance(document, dict) else None
        return (counts_of(()) if stated is None else stated) == self.counts()

    def unmatched_hits(self, scanner_input: ScannerInput | None) -> list[int]:
        """The positions (from 1) of the withheld scanner hits that *scanner_input*
        does not hold, matched as they are removed. Such a hit cannot be shown to
        be left out of what is read from that input."""
        hits = scanner_input.hits if scanner_input is not None else ()
        listed = messages_by_id(
            (
                {
                    "file": hit.file,
                    "line": hit.line,
                    "rule_id": finding_rule_id(hit),
                    "message": hit.message,
                }
                for hit in hits
            ),
            form=_collapsed,
        )
        return [
            position
            for position, entry in enumerate(self.entries, start=1)
            if "scanner" in entry and not is_listed(entry, listed, form=_collapsed)
        ]

    def still_shown(self, *lists: Iterable[Any]) -> list[tuple[int, str, int]]:
        """``(position, file, line)`` of each withheld candidate whose file and line
        an entry of *lists*, the lists the comment is built from, still shows."""
        shown = {
            (item.get("file"), item.get("line"))
            for items in lists
            for item in items
            if isinstance(item, Mapping)
        }
        return [
            (position, entry["file"], entry["line"])
            for position, entry in enumerate(self.entries, start=1)
            if (entry["file"], entry["line"]) in shown
        ]

    def without(self, items: list[Any]) -> list[Any]:
        """*items* (findings or dropped entries) without the withheld candidates."""
        if not self.entries:
            return items
        listed = messages_by_id(self.entries, form=_collapsed)
        return [
            item
            for item in items
            if not (isinstance(item, Mapping) and is_listed(item, listed, form=_collapsed))
        ]

    def without_hits(self, ingestion: Ingestion) -> Ingestion:
        """*ingestion* without the withheld scanner hits, as findings and as
        outside-range context. The ids it replaces stay replaced."""
        if not self.entries:
            return ingestion
        listed = messages_by_id(self.entries, form=_collapsed)
        outside = tuple(
            entry
            for entry in ingestion.outside_range
            # The context list names the scanner apart from the rule.
            if not is_listed(
                {**entry, "rule_id": f"{entry['scanner']}.{entry['rule_id']}"},
                listed,
                form=_collapsed,
            )
        )
        return dataclasses.replace(
            ingestion,
            findings=tuple(self.without(list(ingestion.findings))),
            outside_range=outside,
        )

    def redact(self, evidence: dict[str, Any]) -> dict[str, Any]:
        """The run's and the caller's evidence without the withheld candidates.
        A list left empty is removed, as if it had never been stated."""
        if not self.entries:
            return evidence
        redacted = dict(evidence)
        for key in (KEY_DROPPED, KEY_RESOLVED):
            if not isinstance(redacted.get(key), list):
                continue
            kept = self.without(redacted[key])
            if kept:
                redacted[key] = kept
            else:
                del redacted[key]
        stability = redacted.get(KEY_STABILITY)
        if isinstance(stability, Mapping) and isinstance(stability.get(KEY_SEEN_IN_SOME_PASSES), list):
            # Matched by location alone: a pass may have worded it differently,
            # and these rows are a report that no verdict reads.
            places = {candidate_id(entry) for entry in self.entries}
            redacted[KEY_STABILITY] = {
                **stability,
                KEY_SEEN_IN_SOME_PASSES: [
                    row
                    for row in stability[KEY_SEEN_IN_SOME_PASSES]
                    if not (isinstance(row, Mapping) and candidate_id(row) in places)
                ],
            }
        return redacted

    def judge(self, verdict: Verdict) -> Verdict:
        """*verdict* with one withheld as open counted: never CLEAN. DEGRADED and
        STALE already are not, and keep their outcome."""
        if self.open_count and verdict.outcome == OUTCOME_CLEAN:
            return dataclasses.replace(verdict, outcome=OUTCOME_BLOCKED)
        return verdict

    def reasons(self, reasons: Sequence[str]) -> list[str]:
        """The verdict reasons with the open count first. The number only."""
        if not self.open_count:
            return list(reasons)
        return [f"{self.open_count} candidate(s) withheld as open", *reasons]


def parse_withheld(raw: bytes | None, *, label: str) -> Withheld:
    """The withheld input in *raw*, or none when it was not staged. Raises
    WithheldError naming *label* and the entry's position, never its content."""
    if raw is None:
        return Withheld()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WithheldError(f"cannot read {label}: {exc}") from exc
    if not isinstance(data, list):
        raise WithheldError(f"{label} must be a JSON array of withheld candidates")
    for position, entry in enumerate(data, start=1):
        if not (
            isinstance(entry, dict)
            and all(
                isinstance(entry.get(key), str) and entry[key]
                for key in ("file", "rule_id", "message", "reason")
            )
            and type(entry.get("line")) is int
            and entry.get("state") in WITHHELD_STATES
        ):
            raise WithheldError(
                f"{label}: entry {position} needs a string file, rule_id, message and reason, "
                f"an integer line and a state from {list(WITHHELD_STATES)}"
            )
    return Withheld(tuple(data))


__all__ = ["KEY_WITHHELD_COUNTS", "Withheld", "WithheldError", "counts_of", "parse_withheld"]
