"""merge.scanner_supply — a required scanner's result taken from another verdict
of the same reviewer at the same head.

A role's verdict at a head is every fence it posted there, and each must pass
(merge.fence_union). A fence whose required scanner failed or was not recorded
cannot pass, although nothing was found: evidence is missing. When ONE other
fence of the same role has that evidence, the gate judges the first fence with
it.

The supplying fence is one of the fences that must still pass, is evaluated, and
is complete by itself: every required scanner in it is satisfied
(merge.scanner_coverage.classify_scanner). For a scanner it supplies only the
status ``ran`` counts: ``not_applicable`` is a statement of the reviewer and
``not_invoked`` is no result. Results are never put together from several
fences.

Both fences state a range of basis base..head with the same base and the merge
head. That range is the one of the review, as its findings file stated it; it is
not measured, and what a scan itself left out stays unproven, as with a single
complete verdict. The supplying scan's reason text is passed on for that reason.

The fence that lacks the result is answered only when it is evaluated, lists no
open finding, withholds no candidate, records CLEAN (with status clean) or
DEGRADED for those scanners alone, and the gate's own computation of it with the
supplied entries is CLEAN. It answers the missing result and nothing else: the
caller runs the rest of the chain on it. Anything doubtful leaves it in force.
A DEGRADED verdict is always posted as blocking, so it does not show a block its
poster asked for without stating a finding: such a verdict can be answered. A
block has to be stated as a finding to stand.
Nothing is written into a fence or a store.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from clagentic_loadout.merge.errors import VerdictNotEvaluatedError
from clagentic_loadout.merge.fence_state import (
    RANGE_BASIS_BASE_HEAD,
    SCANNER_RAN,
    index_scanners,
)
from clagentic_loadout.merge.gate_evaluation import GateEvaluation
from clagentic_loadout.merge.scanner_coverage import (
    NOT_RUN_FAILING,
    SATISFIED,
    STATUS_MISSING,
    classify_scanner,
    scanner_problems,
)
from clagentic_loadout.merge.verdict import ReviewerVerdict
from clagentic_loadout.review.evaluate import OUTCOME_CLEAN, OUTCOME_DEGRADED, Verdict
from clagentic_loadout.review.evaluation import one_line_reason
from clagentic_loadout.sha import FULL_SHA_RE


@dataclass(frozen=True)
class AnsweredFence:
    """A fence judged with scanner results another fence of the role supplied."""

    #: The fence as posted.
    verdict: ReviewerVerdict
    #: The same fence with the supplied entries, for the rest of the chain.
    judged: ReviewerVerdict
    #: The gate's computation of *judged*; it names what was supplied.
    evaluation: GateEvaluation


def _index(fence: ReviewerVerdict) -> Mapping[str, Mapping[str, Any]] | None:
    """The fence's scanner entries by name, or None when it lists a name twice
    (the fence's own checks refuse it as malformed)."""
    try:
        return index_scanners(fence.state.scanners_run)
    except ValueError:
        return None


def _range_base(fence: ReviewerVerdict, head_sha: str) -> str | None:
    """The base of the fence's full range ending at *head_sha*, or None."""
    stated = fence.state.commit_range or {}
    base = stated.get("base")
    if stated.get("basis") != RANGE_BASIS_BASE_HEAD or stated.get("head") != head_sha:
        return None
    return base if isinstance(base, str) and FULL_SHA_RE.match(base) else None


def _why_not_answerable(
    fence: ReviewerVerdict, lacking: Sequence[str], head_sha: str
) -> str | None:
    """What the fence itself holds against being answered, or None."""
    state = fence.state
    if not state.evaluated or state.evaluated_findings is None:
        return "it carries no computed verdict with its findings"
    if state.findings_open:
        return "it lists open finding(s)"
    if state.withheld_open:
        return "it withholds candidate(s) as open"
    if state.verdict_outcome == OUTCOME_CLEAN:
        if fence.review_status != "clean":
            return "it records CLEAN and its poster asked for blocking"
    elif state.verdict_outcome == OUTCOME_DEGRADED:
        expected = {one_line_reason(p) for p in scanner_problems(state.scanners_run, lacking)}
        other = [reason for reason in state.verdict_reasons if reason not in expected]
        if other:
            return f"it records DEGRADED for another reason: {'; '.join(other)}"
        if not state.verdict_reasons:
            return "it records DEGRADED and no reason"
    else:
        return f"its recorded outcome is {state.verdict_outcome}"
    if _range_base(fence, head_sha) is None:
        return "it states no base..head range ending at the merge head"
    return None


def _why_not_a_supplier(
    other: ReviewerVerdict,
    lacking: Sequence[str],
    required: Sequence[str],
    base: str,
    head_sha: str,
) -> str | None:
    """Why *other* cannot supply every *lacking* scanner, or None."""
    entries = _index(other)
    if entries is None or not other.state.evaluated:
        return "carries no computed verdict"
    if any(classify_scanner(entries.get(name)) != SATISFIED for name in required):
        return "is not complete by itself"
    if any(entries[name]["status"] != SCANNER_RAN for name in lacking):
        return f"did not run every one of {', '.join(lacking)}"
    if _range_base(other, head_sha) != base:
        return "states no base..head range with the same base and the merge head"
    return None


def _answer(
    fence: ReviewerVerdict,
    supplier: ReviewerVerdict,
    lacking: Sequence[str],
) -> tuple[ReviewerVerdict, tuple[str, ...]]:
    """*fence* with the *lacking* entries of *supplier*, as a CLEAN verdict for
    the gate to compute again, and one line for each supplied scanner."""
    supplied = _index(supplier) or {}
    held = _index(fence) or {}
    lines = []
    for name in lacking:
        status = held[name]["status"] if name in held else STATUS_MISSING
        reason = " ".join(str(supplied[name].get("reason") or "").split())
        said = f"reason given: {reason}" if reason else "no reason given"
        lines.append(
            f"comment #{fence.comment_id}: scanner {name!r} ({status}) supplied by comment "
            f"#{supplier.comment_id}, {said}"
        )
    entries = {**held, **{name: supplied[name] for name in lacking}}
    state = dataclasses.replace(
        fence.state,
        scanners_run=tuple(dict(entry) for entry in entries.values()),
        verdict_outcome=OUTCOME_CLEAN,
        verdict_reasons=(),
    )
    return dataclasses.replace(fence, state=state, review_status="clean"), tuple(lines)


def supply_at_gate(
    head_fences: Sequence[ReviewerVerdict],
    *,
    required: Sequence[str],
    current_head_sha: str,
    recompute: Callable[[ReviewerVerdict], Verdict],
    evaluate: Callable[[ReviewerVerdict], GateEvaluation],
) -> tuple[tuple[ReviewerVerdict, ...], tuple[AnsweredFence, ...], tuple[str, ...]]:
    """Split a role's fences at the head (newest first) into the ones that must
    still pass and the ones judged with a supplied scanner result.

    *required* is the role's required scanner set. *recompute* and *evaluate*
    are the gate's own computation and decision for one fence at the live base
    (merge.gate_evaluation). The third element holds one line for each fence
    some other fence ran a lacking scanner for, but which stays in force, and
    why."""
    answered: list[AnsweredFence] = []
    declined: list[str] = []
    for fence in head_fences:
        entries = _index(fence)
        if entries is None:
            continue
        lacking = [n for n in required if classify_scanner(entries.get(n)) == NOT_RUN_FAILING]
        candidates = [
            other
            for other in head_fences
            if other is not fence
            and any((_index(other) or {}).get(n, {}).get("status") == SCANNER_RAN for n in lacking)
        ]
        if not candidates:
            continue
        stays = (
            f"comment #{fence.comment_id}: the result of required scanner(s) {', '.join(lacking)} "
            "is not taken from another verdict: "
        )
        why = _why_not_answerable(fence, lacking, current_head_sha)
        if why is not None:
            declined.append(stays + why)
            continue
        base = _range_base(fence, current_head_sha)
        assert base is not None
        refused = {
            other.comment_id: _why_not_a_supplier(other, lacking, required, base, current_head_sha)
            for other in candidates
        }
        supplier = next((o for o in candidates if refused[o.comment_id] is None), None)
        if supplier is None:
            declined.append(
                stays + "; ".join(f"comment #{number} {why}" for number, why in refused.items())
            )
            continue
        judged, lines = _answer(fence, supplier, lacking)
        try:
            computed = recompute(judged)
            if computed.outcome != OUTCOME_CLEAN:
                detail = "; ".join(computed.degraded) or "see the refusal"
                declined.append(
                    f"{stays}the gate's own computation at the live base is "
                    f"{computed.outcome}: {detail}"
                )
                continue
            evaluation = evaluate(judged)
        except VerdictNotEvaluatedError:
            declined.append(f"{stays}the gate could not compute it again: see the refusal")
            continue
        evaluation = dataclasses.replace(
            evaluation, fence_outcome=fence.state.verdict_outcome, supplied_scanners=lines
        )
        answered.append(AnsweredFence(fence, judged, evaluation))
    gone = {item.verdict.comment_id for item in answered}
    kept = tuple(fence for fence in head_fences if fence.comment_id not in gone)
    return kept, tuple(answered), tuple(declined)


__all__ = ["AnsweredFence", "supply_at_gate"]
