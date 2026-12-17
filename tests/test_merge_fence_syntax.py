"""The one fence-syntax predicate, and proof that every validated caller field
goes through it. A new field that skips the predicate shows up here as a case
that is not rejected."""

from __future__ import annotations

import json

import pytest

from clagentic_loadout.merge.fence_state import normalize_findings_state
from clagentic_loadout.merge.fence_syntax import (
    escape_json_fence_chars,
    find_fence_syntax,
    neutralize_fence_syntax,
)
from clagentic_loadout.merge.verdict import (
    assert_single_own_verdict_block,
    build_findings_verdict_body,
    find_all_verdict_blocks,
)

HEAD = "b" * 40
OPENER = "```review-result"


@pytest.mark.parametrize(
    "value",
    [
        "src/clagentic_loadout/schemas/review-result.schema.json",
        "review-result",
        "a ~~~ b",
        "two `` backticks",
        "inline `code` span",
    ],
)
def test_ordinary_text_is_not_fence_syntax(value):
    assert find_fence_syntax(value) is None


@pytest.mark.parametrize(
    "value",
    ["```", OPENER, "x ```", "line\n```review-result\n", "~~~", "  ~~~review-result", "a\n~~~~"],
)
def test_fence_syntax_is_found(value):
    assert find_fence_syntax(value) is not None


def _finding(**overrides):
    return {"file": "a.py", "line": 1, "rule_id": "X", "message": "ok", **overrides}


_STATE_SITES = {
    "open.rule_id": lambda v: {"findings_open": [{"id": "F1", "rule_id": v, "head": HEAD}]},
    "cleared.evidence": lambda v: {"cleared_claims": [{"id": "F1", "head": HEAD, "evidence": v}]},
    "scanner.name": lambda v: {"scanners_run": [{"scanner": v, "status": "ran"}]},
    "scanner.reason": lambda v: {
        "scanners_run": [{"scanner": "s", "status": "failed", "reason": v}]
    },
}


@pytest.mark.parametrize("site", sorted(_STATE_SITES))
def test_every_state_text_field_rejects_a_fence_opener(site):
    with pytest.raises(ValueError, match="fence-delimiter"):
        normalize_findings_state(_STATE_SITES[site](OPENER), head_sha=HEAD, review_status="blocking")


@pytest.mark.parametrize("site", sorted(_STATE_SITES))
def test_every_state_text_field_accepts_the_plain_word(site):
    normalize_findings_state(
        _STATE_SITES[site]("review-result.schema.json"), head_sha=HEAD, review_status="blocking"
    )


@pytest.mark.parametrize("field", ["file", "rule_id"])
def test_every_structural_body_field_rejects_a_fence_opener_and_accepts_the_plain_word(field):
    with pytest.raises(ValueError, match="fence-delimiter"):
        build_findings_verdict_body("r", "blocking", HEAD, 1, [_finding(**{field: OPENER})])
    build_findings_verdict_body(
        "r", "blocking", HEAD, 1, [_finding(**{field: "review-result.schema.json"})]
    )


@pytest.mark.parametrize(
    "value",
    [
        "```", OPENER, "x ```` y", "line\n```review-result\n", "~~~", "  ~~~review-result",
        "a\n~~~~", "a ``` b ``` c", "``` ~~~", "tick ` and `` and a ~~~ mid-line",
    ],
)
def test_neutralized_text_is_never_fence_syntax_and_ordinary_text_is_untouched(value):
    out = neutralize_fence_syntax(value)

    assert find_fence_syntax(out) is None
    assert (out == value) == (find_fence_syntax(value) is None)


@pytest.mark.parametrize(
    "value",
    ["```", "a ``` b", "``` ~~~", "x\n~~~\ny"],
)
def test_the_json_escape_leaves_no_fence_run_and_parses_back_exactly(value):
    serialized = escape_json_fence_chars(json.dumps({"m": value}))

    assert "`" not in serialized and "~" not in serialized
    assert json.loads(serialized) == {"m": value}


@pytest.mark.parametrize("field", ["message", "failure_sequence"])
@pytest.mark.parametrize("text", [OPENER, "a\n~~~review-result\nb", "x ``` y"])
def test_free_text_body_fields_are_escaped_not_refused(field, text):
    body = build_findings_verdict_body("r", "blocking", HEAD, 1, [_finding(**{field: text})])

    assert len(find_all_verdict_blocks(body)) == 1
    assert_single_own_verdict_block(body, "r")
