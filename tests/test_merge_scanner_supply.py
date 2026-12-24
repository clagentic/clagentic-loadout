"""A required scanner's result taken from another verdict of the same role.

Every row runs the real merge verb on both platforms against a real git
repository whose tracked gate requires two scanners of the role, with fences
built by the product's own builder and the records store holding what the post
of each fence would have written."""

from __future__ import annotations

import json

import pytest

from clagentic_loadout.merge import verb
from clagentic_loadout.merge.fence_state import RANGE_BASIS_BASE_HEAD, RANGE_BASIS_SINCE
from clagentic_loadout.merge.verdict import build_verdict_block
from clagentic_loadout.verdict_record.record import KIND_PUSH_VERIFY, KIND_REVIEWER, gate_name
from tests._ruling_host import PLATFORMS
from tests._ruling_support import HEAD, LOGIN, NAME, open_entries
from tests._ruling_support import evaluated_finding, fence, tip
from tests._support.merge_verb import AllowingAuthorityProvider, RecordingTokenProvider, base_args
from tests.test_merge_fence_clearance import (
    _comments,
    _declare_push_verify,
    _repo,
    _reviewer_records,
    _store_post_records,
    _store_record,
)

SCANNERS = ["scan-a", "scan-b"]
BASE, OTHER_BASE = "c" * 40, "e" * 40
OLD_HEAD = "f" * 40
RANGE = {"basis": RANGE_BASIS_BASE_HEAD, "base": BASE, "head": HEAD}
SINCE = {"basis": RANGE_BASIS_SINCE, "since": BASE, "head": HEAD}
GAP = "changed files not scanned: 8"

RAN_A = {"scanner": "scan-a", "status": "ran", "reason": GAP}
RAN_B = {"scanner": "scan-b", "status": "ran"}
FAILED_A = {"scanner": "scan-a", "status": "failed", "reason": "timed out"}
FAILED_B = {"scanner": "scan-b", "status": "failed", "reason": "timed out"}
SKIPPED_A = {"scanner": "scan-a", "status": "not_invoked", "reason": "not asked"}
NA_A = {"scanner": "scan-a", "status": "not_applicable", "reason": "no code"}

WHY_A = "required scanner 'scan-a' status 'failed': timed out"
WHY_B = "required scanner 'scan-b' status 'failed': timed out"
FINDING = evaluated_finding(fingerprint=None)


def _lacking(scanners=(FAILED_A, RAN_B), reasons=(WHY_A,), outcome="DEGRADED", range_=RANGE, **more):
    """A fence that lacks a required scanner's result."""
    if range_ is not None:
        more["range"] = range_
    return fence(outcome, scanners_run=list(scanners), reasons=list(reasons), **more)


def _complete(scanners=(RAN_A, RAN_B), outcome="CLEAN", range_=RANGE, **more):
    if range_ is not None:
        more["range"] = range_
    return fence(outcome, scanners_run=list(scanners), **more)


def _unevaluated():
    state = {"scanners_run": [RAN_A, RAN_B], "range": RANGE}
    return build_verdict_block(NAME, "clean", HEAD, 1, findings_state=state)


SUPPLIED = f"scanner 'scan-a' (failed) supplied by comment #2, reason given: {GAP}"
NOT_TAKEN = "is not taken from another verdict: "


def _row(id_, bodies, code, *said, unsaid=()):
    return pytest.param(bodies, code, said, unsaid, id=id_)


OK, REFUSED = verb.EXIT_OK, verb.EXIT_GATE_RESULT_BLOCKED

ROWS = [
    _row("lacking-then-complete", [_lacking(), _complete()], OK, f"comment #1: {SUPPLIED}"),
    _row(
        "complete-then-lacking", [_complete(), _lacking()], OK,
        "comment #2: scanner 'scan-a' (failed) supplied by comment #1",
    ),
    _row(
        "no-scanner-record", [_lacking((), ("required scanner 'scan-a' did not report a result",
                                            "required scanner 'scan-b' did not report a result")),
                              _complete()], OK,
        "scanner 'scan-a' (missing) supplied by comment #2",
        "scanner 'scan-b' (missing) supplied by comment #2, no reason given",
    ),
    _row("recorded-clean", [_lacking(reasons=(), outcome="CLEAN"), _complete()], OK, SUPPLIED),
    _row("one-complete", [_complete()], OK, unsaid=("supplied", NOT_TAKEN)),
    _row("two-complete", [_complete(), _complete()], OK, unsaid=("supplied", NOT_TAKEN)),
    _row("failed-again", [_lacking(), _lacking()], REFUSED, unsaid=("supplied",)),
    _row("supplier-not-invoked", [_lacking(), _complete((SKIPPED_A, RAN_B))], REFUSED,
         unsaid=("supplied",)),
    _row("supplier-not-applicable", [_lacking(), _complete((NA_A, RAN_B))], REFUSED,
         unsaid=("supplied",)),
    _row("supplier-failed-another", [_lacking(), _complete((RAN_A, FAILED_B), outcome="DEGRADED",
                                                           reasons=[WHY_B])], REFUSED,
         "comment #2 is not complete by itself"),
    _row(
        "each-lacks-another",
        [_lacking(), _lacking((RAN_A, FAILED_B), (WHY_B,))], REFUSED,
        "comment #1 is not complete by itself", "comment #2 is not complete by itself",
    ),
    _row(
        "kept-a-finding",
        [_lacking(findings=[FINDING], opened=open_entries([FINDING])), _complete()], REFUSED,
        NOT_TAKEN + "it lists open finding(s)",
    ),
    _row("was-blocked", [_lacking(outcome="BLOCKED", findings=[FINDING]), _complete()], REFUSED,
         NOT_TAKEN + "it lists open finding(s)"),
    _row(
        "degraded-for-more", [_lacking(reasons=(WHY_A, "the policy was not read")), _complete()],
        REFUSED, NOT_TAKEN + "it records DEGRADED for another reason: the policy was not read",
    ),
    _row("degraded-without-a-reason", [_lacking(reasons=()), _complete()], REFUSED,
         NOT_TAKEN + "it records DEGRADED and no reason"),
    _row(
        "blocks-at-the-live-base",
        [_lacking(reasons=(), outcome="CLEAN", findings=[FINDING]), _complete()], REFUSED,
        NOT_TAKEN + "the gate's own computation at the live base is BLOCKED",
    ),
    _row(
        "clean-with-a-poster-block",
        [_lacking(reasons=(), outcome="CLEAN", status="blocking"), _complete()], REFUSED,
        NOT_TAKEN + "it records CLEAN and its poster asked for blocking",
    ),
    _row(
        "supplier-reports-a-finding",
        [_lacking(), _complete(outcome="BLOCKED", findings=[FINDING])], REFUSED,
        "BLOCKED merge", "comment #2", unsaid=("supplied by",),
    ),
    _row(
        "supplier-does-not-pass", [_lacking(), _complete(status="blocking")], REFUSED,
        "review_status is 'blocking' in verdict comment #2", unsaid=("supplied by",),
    ),
    _row("supplier-another-role",
         [_lacking(), _complete().replace(f'"reviewer": "{NAME}"', '"reviewer": "other-role"')],
         REFUSED, unsaid=("supplied",)),
    _row("supplier-another-head", [_complete(head=OLD_HEAD), _lacking()], REFUSED,
         unsaid=("supplied",)),
    _row("supplier-not-evaluated", [_lacking(), _unevaluated()], REFUSED,
         "comment #2 carries no computed verdict"),
    _row("supplier-since-a-head", [_lacking(), _complete(range_=SINCE)], REFUSED,
         "comment #2 states no base..head range with the same base and the merge head"),
    _row("lacking-states-no-range", [_lacking(range_=None), _complete()], REFUSED,
         NOT_TAKEN + "it states no base..head range ending at the merge head"),
    _row("supplier-another-base",
         [_lacking(), _complete(range_={**RANGE, "base": OTHER_BASE})], REFUSED,
         "comment #2 states no base..head range with the same base and the merge head"),
]


def _merge(platform, comments, repo, capsys, *extra):
    _store_post_records(comments)
    info = {
        "head": {"sha": HEAD}, "title": "feat: x",
        "base": {"ref": "main", "sha": tip(repo), "repo": {"private": True, "visibility": "private"}},
    }
    inner = PLATFORMS[platform](pr_info=info, comments=comments)
    posted: list[str] = []

    def opener(req, timeout=15):
        if req.get_method() == "POST" and req.data:
            posted.append(req.data.decode("utf-8"))
        return inner(req, timeout)

    argv = base_args(
        **{"--platform": platform, "--required-reviewer": f"{NAME}:{LOGIN}", "--repo-path": str(repo)}
    )
    capsys.readouterr()
    code = verb.main(
        [*argv, *extra],
        token_provider=RecordingTokenProvider(),
        authority_provider=AllowingAuthorityProvider(),
        opener=opener,
    )
    captured = capsys.readouterr()
    return code, captured.err, captured.out, posted


@pytest.fixture
def repo(tmp_path):
    return _repo(tmp_path, required_scanners={NAME: SCANNERS})


@pytest.mark.parametrize("platform", sorted(PLATFORMS))
@pytest.mark.parametrize("bodies,expected,said,unsaid", ROWS)
def test_a_supplied_scanner_result(platform, bodies, expected, said, unsaid, repo, capsys):
    code, err, _, _ = _merge(platform, _comments(*bodies), repo, capsys)

    assert code == expected, err
    for text in said:
        assert text in err
    for text in unsaid:
        assert text not in err


@pytest.mark.parametrize("platform", sorted(PLATFORMS))
@pytest.mark.parametrize("extra", [(), ("--report-only",)], ids=["merge", "report-only"])
def test_the_result_the_attestation_and_the_record_name_what_was_supplied(
    platform, extra, repo, capsys
):
    code, err, out, posted = _merge(
        platform, _comments(_lacking(), _complete()), repo, capsys, *extra
    )

    assert code == OK, err
    line = f"comment #1: {SUPPLIED}"
    if extra:
        assert f"scanner result supplied: {line}" in out
        return
    evaluations = json.loads(out.strip().splitlines()[-1])["verdict_evaluations"]
    assert [e.get("supplied_scanners") for e in evaluations] == [None, [line]]
    assert any(line.split(", reason")[0] in body for body in posted)
    # The passing record for the answered comment serves this check only.
    assert sorted(exit for _, exit in _reviewer_records()) == [0, 1]


@pytest.mark.parametrize("platform", sorted(PLATFORMS))
@pytest.mark.parametrize(
    "kind,comment_id",
    [(KIND_REVIEWER, 99), (KIND_PUSH_VERIFY, 1)],
    ids=["another-comment", "another-gate"],
)
def test_any_other_failing_record_still_refuses(platform, kind, comment_id, repo, capsys):
    gate = gate_name(kind, NAME if kind == KIND_REVIEWER else "unit")
    if kind == KIND_PUSH_VERIFY:
        _declare_push_verify(repo, "unit")
    _store_record(gate, comment_id, exit=1)

    code, err, _, _ = _merge(platform, _comments(_lacking(), _complete()), repo, capsys)

    assert code == REFUSED
    assert f"gate {gate!r} measured head {HEAD} and did not pass" in err
