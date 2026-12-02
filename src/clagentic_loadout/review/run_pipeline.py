"""review.run_pipeline — chunk, review each chunk, persist, merge.

Resumable by construction. Every chunk's record is persisted under a state
directory keyed on everything that shapes the chunk (its text, the carrier and
fallback argv, the rulebook), so re-running the identical command skips
finished chunks and retries only the unfinished ones. A failed chunk is
persisted, not fatal: a retriable failure (timeout, carrier exit) makes the
run return RESUME so the next invocation retries just that chunk, with its
attempt count carried forward. Only once its attempts are exhausted — or the
engine answered badly twice, or no engine exists — does the run return
BLOCKED naming the chunk. Only ok chunks are ever reused: BLOCKED discards
the failed records, so the next invocation gives every non-ok chunk a fresh
attempt budget.

All persisted writes stay inside the run directory. The only thing made
elsewhere is each chunk attempt's empty, throwaway working directory (under the
temporary directory, removed when the attempt ends).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from clagentic_loadout.acquire.contract import AcquiredPr
from clagentic_loadout.review.atomic_io import write_json_atomic as _write_json
from clagentic_loadout.review.carrier import REFUSAL_KEYS, Runner, run_in_process_group
from clagentic_loadout.review.chunk_review import (
    CARRIER_LOG_DIRNAME,
    ENGINE_FALLBACK,
    STATUS_FAILED,
    STATUS_OK,
    review_chunk,
)
from clagentic_loadout.review.chunking import Chunk, plan_chunks
from clagentic_loadout.review.delta import (
    MODE_DELTA,
    MODE_FULL,
    STATUS_DELTA,
    STATUS_FALLBACK,
    DeltaContext,
    account_for_prior,
    findings_for_chunk,
    render_delta_note,
    reviewer_resolved_positions,
)
from clagentic_loadout.merge.fence_state import (
    KEY_PASSES_TOTAL,
    KEY_STABILITY,
    KEY_STABLE,
    KEY_VERDICT_OUTCOME,
    KEY_VERDICT_REASONS,
)
from clagentic_loadout.review.docs_only_review import (
    ChangesetInput,
    render_justification_note,
    summarize_changeset,
)
from clagentic_loadout.review.engine_breaker import BREAKER_FILENAME, EngineBreaker
from clagentic_loadout.review.evaluation import (
    EvaluationContext,
    annotate_findings,
    evaluate_findings,
    read_context_policy,
    verdict_document_fields,
)
from clagentic_loadout.review.finding_identity import with_fingerprints
from clagentic_loadout.review.findings_contract import finding_key, merge_findings
from clagentic_loadout.review.class_guidance import without_class_keys
from clagentic_loadout.review.pass_union import KEY_PASS_CHUNKS, union_passes
from clagentic_loadout.review.profile_config import ReviewProfile
from clagentic_loadout.review.profile_rules import (
    chunk_class_rules,
    class_rules_evidence,
    profile_findings,
)
from clagentic_loadout.review.repo_profile import CLASSES
from clagentic_loadout.sha import FULL_SHA_RE

EXIT_COMPLETE = 0
EXIT_RESUME = 10
EXIT_BLOCKED = 20

RESULT_COMPLETE = "complete"
RESULT_RESUME = "resume"
RESULT_BLOCKED = "blocked"

FINDINGS_SCHEMA = "loadout.review-findings/1"
FINDINGS_FILENAME = "findings.json"
BINDING_FILENAME = "run-binding.json"

#: Name prefix of the per-attempt chunk working directories made under TMPDIR.
CHUNK_WORKDIR_PREFIX = "loadout-chunk-"

#: Bump when chunk planning, prompting, or merging changes: part of the
#: resume key, so a state directory built by older logic is never reused.
PIPELINE_VERSION = "8"

#: Optional key on a merged finding that re-anchors a prior one: the line the
#: prior finding had in the last reviewed head.
KEY_PRIOR_LINE = "prior_line"

#: Key, on a chunk record and in the run summary, of the class rules evidence.
KEY_CLASS_RULES = "class_rules"

#: Key, in the run summary, of the classification of the whole pull request. It
#: is not written to the findings document, which a post must not depend on.
KEY_CHANGESET = "changeset"

REASON_ACQUIRE_INVALID = "ACQUIRE_INVALID"
REASON_DIFF_EMPTY = "DIFF_EMPTY"
REASON_RUN_DIR_UNWRITABLE = "RUN_DIR_UNWRITABLE"

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]")

StageEmitter = Callable[..., None]


@dataclass
class RunOutcome:
    exit_code: int
    result: str
    payload: dict[str, Any]
    stages: list[dict[str, Any]] = field(default_factory=list)


def default_run_dir(
    run_root: Path,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    since_head: str | None = None,
) -> Path:
    """Stable run directory for (repo, pr, head_sha) under *run_root*; a delta
    review since *since_head* gets its own directory beside the full one.

    Raises ValueError for a head_sha (or since_head) that is not 40 lowercase
    hex characters: it becomes a path segment, so an unvalidated value could
    escape *run_root*."""
    for sha in (head_sha, since_head):
        if sha is not None and not FULL_SHA_RE.match(sha):
            raise ValueError(f"head sha must be 40 lowercase hex characters, got {sha!r}")
    owner_repo = _SAFE_SEGMENT_RE.sub("_", f"{owner}__{repo}")
    leaf = head_sha[:12] if since_head is None else f"{head_sha[:12]}-since-{since_head[:12]}"
    return run_root / owner_repo / f"pr-{pr_number}" / leaf


def bind_run_dir(
    run_dir: Path,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    since_head: str | None = None,
) -> None:
    """Tie *run_dir* to (repo, pr, head_sha, since_head). Chunk state is already
    keyed on the head, so an old head's chunks are never resumed; this
    additionally drops a merged findings file left by any other binding, so a
    caller cannot pick up findings for a head that has since moved, or a
    delta's findings for a full review. Raises OSError when the directory
    cannot be written."""
    binding = {
        "repo": f"{owner}/{repo}".lower(),
        "pr_number": pr_number,
        "head_sha": head_sha,
        "since_head": since_head,
    }
    path = run_dir / BINDING_FILENAME
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        recorded = None
    if recorded == binding:
        return
    (run_dir / FINDINGS_FILENAME).unlink(missing_ok=True)
    _write_json(path, binding)


def _resume_key(
    chunks: list[Chunk],
    profile: ReviewProfile,
    head_sha: str,
    delta_note: str = "",
    class_rules: str = "",
    docs_note: str = "",
    pass_index: int = 0,
    call_sites_note: str = "",
    removed_note: str = "",
) -> str:
    """The resume key of one pass. Pass 0 is keyed exactly as the single pass
    always was, so a cache built before passes existed stays valid; every later
    pass adds its index, so it samples on its own instead of replaying pass 0.
    A call-sites note and a removed-behaviour note are each bound only when there
    is one, so a run with none keeps the key it always had."""
    digest = hashlib.sha256()
    for part in (
        PIPELINE_VERSION,
        head_sha,
        delta_note,
        class_rules,
        docs_note,
        json.dumps(profile.carrier),
        json.dumps(profile.fallback),
        json.dumps([profile.carrier_model, profile.fallback_model]),
        profile.rulebook_text,
        str(profile.chunk_lines),
        str(profile.defect_class),
        *((f"pass-{pass_index}",) if pass_index else ()),
        *((call_sites_note,) if call_sites_note else ()),
        *((removed_note,) if removed_note else ()),
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    for chunk in chunks:
        digest.update(chunk.text.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def fresh_chunk_workdir(temp_parent: str | Path | None = None) -> Path:
    """A new, empty, uniquely named working directory for one chunk attempt,
    under *temp_parent* (None: the temporary directory) and outside the run
    directory.

    The run directory holds every chunk's persisted result and the merged
    findings; an engine started inside it (or in a directory beside it) can
    list a sibling chunk's findings by walking up from its cwd and be steered by
    them. This keeps that discovery from happening by accident. It is not a
    filesystem sandbox: an engine that deliberately reads an absolute path can
    still reach the run directory.

    A directory is never reused, so a failed cleanup can never surface an
    earlier attempt's artifacts. Raises OSError when it cannot be made."""
    return Path(tempfile.mkdtemp(prefix=CHUNK_WORKDIR_PREFIX, dir=temp_parent))


def discard_chunk_workdir(path: Path) -> None:
    """Remove a chunk attempt's working directory. A removal that fails is
    reported on stderr and never blocks the run: the next attempt gets a
    different directory, so nothing left here can reach it."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        print(
            f"loadout-review: could not remove chunk working directory {str(path)!r}: {exc}",
            file=sys.stderr,
        )


def _result_path(state_dir: Path, index: int) -> Path:
    return state_dir / f"result-{index:04d}.json"


def _load_record(state_dir: Path, index: int) -> dict[str, Any] | None:
    try:
        record = json.loads(_result_path(state_dir, index).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _attempts(record: dict[str, Any]) -> int:
    """Attempt count of a persisted record; a corrupt value counts as zero
    (the chunk is simply retried) rather than crashing the run."""
    value = record.get("attempts", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _is_exhausted(record: dict[str, Any], max_attempts: int) -> bool:
    return (
        record.get("status") == STATUS_FAILED
        and record.get("retriable", False)
        and _attempts(record) >= max_attempts
    )


def _is_terminal(record: dict[str, Any], max_attempts: int) -> bool:
    """A failure that a re-run must not silently repeat: a non-retriable
    failure (engine answered badly twice, no engine) or exhausted retries."""
    return record.get("status") == STATUS_FAILED and (
        not record.get("retriable", False) or _is_exhausted(record, max_attempts)
    )


def _discard_unfinished(state_dir: Path, records: dict[int, dict[str, Any]]) -> None:
    """Drop every non-ok chunk record when a run reports blocked, so failure
    state never outlives the invocation that reported it. A reviewer role
    cannot delete state itself; re-invoking is its deliberate retry. A record
    that cannot be removed is still ignored on load (see fresh_budget)."""
    for index, record in records.items():
        if record.get("status") != STATUS_OK:
            try:
                _result_path(state_dir, index).unlink(missing_ok=True)
            except OSError:
                continue


def _stage_status(record: dict[str, Any]) -> str:
    if record.get("status") == STATUS_FAILED:
        return "failed"
    return "fallback" if record.get("engine") == ENGINE_FALLBACK else "ok"


def _stage_note(record: dict[str, Any]) -> str | None:
    """Why this chunk was answered by, or failed on, the engine it names: the
    last stderr line is where an engine says what went wrong."""
    unavailable = record.get("carrier_unavailable_reason")
    failure = record.get("carrier_failure")
    if unavailable and record.get("engine") == ENGINE_FALLBACK:
        context = f"carrier unavailable: {unavailable}"
    elif failure:
        context = f"carrier failed: {failure.get('stderr_last_line') or failure.get('detail')}"
    else:
        context = None
    if record.get("status") == STATUS_FAILED:
        # The engine that failed last is the one whose error matters: a
        # fallback's own failure leads, with what made it the engine of record
        # kept as context rather than standing in for it.
        own = record.get("stderr_last_line") or record.get("detail") or None
        if own and context:
            return f"{own} ({context})"
        return own or context
    return context


def _refusal_of(record: dict[str, Any]) -> dict[str, str]:
    """The refused_path / refused_host a chunk's engine reported, from the record
    itself or, when a fallback answered, from the carrier's failure. Empty when
    no engine reported a sandbox refusal."""
    for source in (record, record.get("carrier_failure") or {}):
        found = {key: source[key] for key in REFUSAL_KEYS if source.get(key)}
        if found:
            return found
    return {}


def _engine_summary(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Which engine answered how many chunks (of every pass), and why the
    carrier did not."""
    summary: dict[str, Any] = {"engines": {}}
    for record in records:
        engine = record.get("engine")
        summary["engines"][engine] = summary["engines"].get(engine, 0) + 1
        reason = record.get("carrier_unavailable_reason")
        if reason:
            summary["carrier_unavailable_reason"] = reason
        if record.get("carrier_failure"):
            summary["carrier_failed_chunks"] = summary.get("carrier_failed_chunks", 0) + 1
    return summary


def _class_rules_of(record: dict[str, Any]) -> list[str]:
    """The class names a persisted chunk record says its prompt stated; a
    record without the field, or with a malformed one, stated none."""
    value = record.get(KEY_CLASS_RULES)
    classes = value.get("classes") if isinstance(value, dict) else None
    if isinstance(classes, list) and all(isinstance(item, str) for item in classes):
        return classes
    return []


def _class_rules_summary(records: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """How many chunk prompts carried the class rules section, and the union of
    the classes they stated in CLASSES order. Zero and empty when none did."""
    stated = [_class_rules_of(record) for record in records.values()]
    union = {name for classes in stated for name in classes}
    return {
        "chunks_with_section": sum(1 for classes in stated if classes),
        "classes": [name for name in CLASSES if name in union],
    }


def _mark_prior_locations(
    findings: list[dict[str, Any]], kept: list[tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    """Record on each merged finding that re-anchors a prior one the line the
    prior finding had, as `prior_line`. Every copy of the finding is marked:
    copies that state different facts are all kept until the evaluator decides
    which one stands."""
    for prior, reported in kept:
        key = finding_key(reported)
        for finding in findings:
            if finding_key(finding) == key:
                finding[KEY_PRIOR_LINE] = prior["line"]


def _pass_prefix(pass_index: int) -> str:
    """The name prefix of a pass's stages and notices; none for the first pass,
    so a single-pass run names everything as it always did."""
    return "" if pass_index == 0 else f"pass-{pass_index}-"


def _notice_ignored_severity(records: dict[int, dict[str, Any]], prefix: str = "") -> None:
    """Say on stderr, once per chunk, that a reply carried a severity that was
    discarded. An older rulebook still asks for one; the run is not affected."""
    for index, record in sorted(records.items()):
        ignored = record.get("ignored_severity")
        if isinstance(ignored, int) and not isinstance(ignored, bool) and ignored > 0:
            print(
                f"loadout-review: notice: {prefix}chunk {index}: {ignored} finding(s) carried a "
                "severity that is ignored; severity is computed from the stated facts",
                file=sys.stderr,
            )


def _notice_reply_problems(records: dict[int, dict[str, Any]], prefix: str = "") -> None:
    """Say on stderr which reply slips were repaired in place, per chunk."""
    for index, record in sorted(records.items()):
        problems = record.get("reply_problems")
        if not isinstance(problems, list):
            continue
        for problem in problems:
            if isinstance(problem, str):
                print(f"loadout-review: notice: {prefix}chunk {index}: {problem}", file=sys.stderr)


def _pass_chunk_entries(pass_records: list[dict[int, dict[str, Any]]]) -> list[dict[str, Any]]:
    """The findings document's record of every chunk of every pass after the
    first: which pass, and which engine answered (what engines_of reads)."""
    return [
        {"pass": pass_index}
        | {
            key: record.get(key)
            for key in (
                "index", "engine", "engine_label", "nonce", "attempts", "exit_code",
                "carrier_unavailable_reason", "carrier_failure",
            )
        }
        for pass_index, pass_chunks in enumerate(pass_records)
        if pass_index > 0
        for record in (pass_chunks[index] for index in sorted(pass_chunks))
    ]


def _resolved_ids_of(record: dict[str, Any]) -> list[str]:
    """The ids a persisted chunk record says its reply resolved; a record
    whose value is not a list of strings resolves nothing."""
    value = record.get("resolved_ids")
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return []


def _accounting_fields(
    prior_open: int,
    kept_count: int,
    resolved: list[dict[str, Any]],
) -> dict[str, Any]:
    """How the prior open findings were accounted for: prior_open_count equals
    carried_count + kept_count + resolved_count (carried_count is reported
    beside these)."""
    return {
        "prior_open_count": prior_open,
        "kept_count": kept_count,
        "resolved_count": len(resolved),
        "resolved": resolved,
    }


def _blocked(stage: str, reason: str, detail: str, stages: list[dict[str, Any]], **extra: Any) -> RunOutcome:
    payload = {"result": RESULT_BLOCKED, "stage": stage, "reason": reason, "detail": detail}
    payload.update({k: v for k, v in extra.items() if v not in (None, "")})
    return RunOutcome(EXIT_BLOCKED, RESULT_BLOCKED, payload, stages)


def unusable_acquire_outcome(acquired: AcquiredPr, *, emit: StageEmitter) -> RunOutcome | None:
    """A blocked outcome when the host returned a base/head SHA that is not 40
    lowercase hex characters, else None. The head becomes a path segment, so
    callers check this before touching any run directory."""
    if FULL_SHA_RE.match(acquired.head_sha) and FULL_SHA_RE.match(acquired.base_sha):
        return None
    emit("acquired", "failed", reason=REASON_ACQUIRE_INVALID)
    return _blocked(
        "acquired",
        REASON_ACQUIRE_INVALID,
        f"the host API returned a base/head SHA that is not 40 lowercase hex "
        f"characters (base={acquired.base_sha!r}, head={acquired.head_sha!r})",
        [{"stage": "acquired", "status": "failed", "reason": REASON_ACQUIRE_INVALID}],
    )


@dataclass(frozen=True)
class _PassPlan:
    """What every pass of one review shares: the chunks, the profile and the
    prompt inputs the resume key binds."""

    chunks: list[Chunk]
    profile: ReviewProfile
    run_dir: Path
    head_sha: str
    runner: Runner
    delta_notes: dict[int, str]
    class_rules: dict[int, str]
    class_rules_sent: dict[int, Any]
    docs_note: str
    resume_note: str
    resume_rules: str
    call_sites_note: str = ""
    removed_note: str = ""
    temp_parent: str | Path | None = None


def _run_pass(
    plan: _PassPlan, pass_index: int, stage: StageEmitter, stages: list[dict[str, Any]]
) -> dict[int, dict[str, Any]] | RunOutcome:
    """Review every chunk once, as pass *pass_index*, resuming what an earlier
    invocation finished. Returns the pass's chunk records when every chunk is ok;
    otherwise the outcome that ends the run (blocked, or resume). Each pass keeps
    its own state directory under the run directory, keyed by _resume_key, so a
    later pass samples on its own and never reads an earlier pass's answers."""
    chunks, profile, run_dir = plan.chunks, plan.profile, plan.run_dir
    prefix = _pass_prefix(pass_index)
    key = _resume_key(
        chunks, profile, plan.head_sha, plan.resume_note, plan.resume_rules, plan.docs_note,
        pass_index=pass_index, call_sites_note=plan.call_sites_note,
        removed_note=plan.removed_note,
    )
    state_dir = run_dir / f"state-{key}"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Reported once, as the stage's only status: "chunked" is not
        # announced ok until its state directory exists.
        stage(f"{prefix}chunked", "failed", reason=REASON_RUN_DIR_UNWRITABLE)
        return _blocked(
            f"{prefix}chunked",
            REASON_RUN_DIR_UNWRITABLE,
            f"cannot create {str(state_dir)!r}: {exc}",
            stages,
        )
    stage(f"{prefix}chunked", "ok", chunk_count=len(chunks))

    records: dict[int, dict[str, Any]] = {}
    pending: list[Chunk] = []
    # Chunks whose persisted failure is terminal or exhausted start over with
    # a fresh attempt budget: only an exit-10 sequence carries counts forward.
    fresh_budget: set[int] = set()
    for chunk in chunks:
        existing = _load_record(state_dir, chunk.index)
        if existing is not None and existing.get("status") == STATUS_OK:
            # The resume key binds the exact section text, so a reused record was
            # produced under the section computed now. A record written before
            # the evidence field existed carries none; it takes the current value
            # rather than reporting that no section was sent.
            if KEY_CLASS_RULES not in existing and plan.class_rules_sent[chunk.index] is not None:
                existing[KEY_CLASS_RULES] = plan.class_rules_sent[chunk.index]
                try:
                    _write_json(_result_path(state_dir, chunk.index), existing)
                except OSError as exc:
                    # The in-memory value still serves this run's outputs.
                    print(
                        f"loadout-review: notice: {prefix}chunk {chunk.index}: cannot persist the "
                        f"class rules evidence: {exc}",
                        file=sys.stderr,
                    )
            records[chunk.index] = existing
            stage(
                f"{prefix}chunk-{chunk.index}",
                _stage_status(existing),
                resumed="yes",
                nonce=existing.get("nonce"),
            )
        else:
            if existing is not None and _is_terminal(existing, profile.max_attempts):
                fresh_budget.add(chunk.index)
            pending.append(chunk)

    # Kept beside the chunk results so a resume of this exact run reuses it;
    # every terminal outcome below clears it so a fresh run starts clean.
    breaker = EngineBreaker(state_dir / BREAKER_FILENAME)

    def work(chunk: Chunk) -> dict[str, Any]:
        previous = _load_record(state_dir, chunk.index) or {}
        try:
            chunk_cwd = (
                fresh_chunk_workdir()
                if plan.temp_parent is None
                else fresh_chunk_workdir(plan.temp_parent)
            )
        except OSError as exc:
            # Persisted through the same write below as any other attempt
            # outcome, so the attempt count and retriable=false survive a resume.
            record = {
                "index": chunk.index,
                "files": list(chunk.files),
                "attempts": _attempts(previous) + 1,
                "status": STATUS_FAILED,
                "retriable": False,
                "reason": REASON_RUN_DIR_UNWRITABLE,
                "detail": f"cannot create the chunk working directory: {exc}",
            }
        else:
            try:
                record = review_chunk(
                    chunk,
                    len(chunks),
                    profile,
                    attempts_before=0 if chunk.index in fresh_budget else _attempts(previous),
                    cwd=chunk_cwd,
                    log_dir=run_dir / CARRIER_LOG_DIRNAME,
                    runner=plan.runner,
                    delta_note=plan.delta_notes.get(chunk.index, ""),
                    breaker=breaker,
                    class_rules=plan.class_rules[chunk.index],
                    docs_note=plan.docs_note,
                    call_sites_note=plan.call_sites_note,
                    removed_note=plan.removed_note,
                )
            finally:
                discard_chunk_workdir(chunk_cwd)
            # Both engines are handed the one prompt, so this holds whichever
            # answered. Stamped here, where the policy is in hand.
            if plan.class_rules_sent[chunk.index] is not None:
                record[KEY_CLASS_RULES] = plan.class_rules_sent[chunk.index]
        try:
            _write_json(_result_path(state_dir, chunk.index), record)
        except OSError as exc:
            return {
                **record,
                "status": STATUS_FAILED,
                "retriable": False,
                "reason": REASON_RUN_DIR_UNWRITABLE,
                "detail": f"cannot persist the chunk result: {exc}",
            }
        return record

    if pending:
        workers = max(1, min(profile.parallel, len(pending)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for chunk, record in zip(pending, pool.map(work, pending)):
                records[chunk.index] = record
                stage(
                    f"{prefix}chunk-{chunk.index}",
                    _stage_status(record),
                    nonce=record.get("nonce"),
                    attempts=record.get("attempts"),
                    reason=record.get("reason"),
                    engine=record.get("engine"),
                    note=_stage_note(record),
                    **_refusal_of(record),
                )

    blocking = [
        (index, r) for index, r in sorted(records.items())
        if _is_terminal(r, profile.max_attempts)
    ]
    unfinished = sorted(
        index for index in (c.index for c in chunks)
        if records.get(index, {}).get("status") != STATUS_OK
    )
    if blocking or not unfinished:
        breaker.clear()
    if blocking:
        first_index, first = blocking[0]
        exhausted = _is_exhausted(first, profile.max_attempts)
        detail = first.get("detail", "")
        if exhausted:
            detail = f"retries exhausted after {first.get('attempts')} attempts: {detail}"
        _discard_unfinished(state_dir, records)
        return _blocked(
            f"{prefix}chunk-{first_index}",
            first.get("reason", "CHUNK_FAILED"),
            detail,
            stages,
            engine=first.get("engine"),
            reply_excerpt=first.get("reply_excerpt"),
            stderr_excerpt=first.get("stderr_excerpt"),
            stderr_last_line=first.get("stderr_last_line"),
            stderr_file=first.get("stderr_file"),
            **_refusal_of(first),
            carrier_stderr_file=first.get("carrier_stderr_file"),
            fallback_stderr_file=first.get("fallback_stderr_file"),
            carrier_failure=first.get("carrier_failure"),
            carrier_unavailable_reason=first.get("carrier_unavailable_reason"),
            run_dir=str(run_dir),
        )

    if unfinished:
        return RunOutcome(
            EXIT_RESUME,
            RESULT_RESUME,
            {
                "result": RESULT_RESUME,
                "pending_chunks": unfinished,
                "action": "run the identical command again; finished chunks are cached",
                "run_dir": str(run_dir),
            },
            stages,
        )
    return records


def run_review(
    acquired: AcquiredPr,
    profile: ReviewProfile,
    run_dir: Path,
    *,
    emit: StageEmitter,
    runner: Runner = run_in_process_group,
    delta: DeltaContext | None = None,
    delta_stage: dict[str, str] | None = None,
    unknown_resolutions: Sequence[str] | None = None,
    evaluation: EvaluationContext | None = None,
    changeset: ChangesetInput | None = None,
    call_sites_note: str = "",
    removed_note: str = "",
    removed_behaviour: dict[str, Any] | None = None,
    temp_parent: str | Path | None = None,
) -> RunOutcome:
    """Drive one invocation of the review pipeline for *acquired*. Chunk working
    directories are created under *temp_parent* (None: the temporary directory). With
    *delta*, *acquired* already holds the delta diff and each chunk is framed
    by review.delta; *delta_stage* is the decision between delta and full,
    reported once right after "acquired". *unknown_resolutions*, given only
    when the caller supplied rulings, lists those that matched no prior
    finding; it is reported in the result. *evaluation* carries what the
    verdict depends on besides the findings (see review.evaluation); without
    it the verdict is computed with no policy base, which is DEGRADED.
    *changeset* describes the whole pull request, which a delta *acquired*
    does not; it is classified by the base profile's docs allowlist and the
    classification is recorded in the result. *call_sites_note* is the note
    quoting the spec's undisposed call sites (review.spec_review); it is put in
    every chunk prompt and bound into the resume key, and "" changes neither.
    *removed_note* is the section listing the behaviour the change removes
    (review.spec_review.render_removed_note), treated the same way;
    *removed_behaviour*, when given, is carried in the result as ``removed_behaviour``."""
    stages: list[dict[str, Any]] = []

    def stage(name: str, status: str, **fields: Any) -> None:
        stages.append({"stage": name, "status": status, **fields})
        emit(name, status, **fields)

    refused = unusable_acquire_outcome(acquired, emit=emit)
    if refused is not None:
        return refused
    stage("acquired", "ok", head_sha=acquired.head_sha, base_sha=acquired.base_sha)
    if delta_stage is not None:
        stage("delta", STATUS_DELTA if delta is not None else STATUS_FALLBACK, **delta_stage)

    chunks = plan_chunks(acquired.diff_text, profile.chunk_lines)
    if not chunks:
        stage("chunked", "failed", reason=REASON_DIFF_EMPTY)
        return _blocked(
            "chunked",
            REASON_DIFF_EMPTY,
            "the acquired diff has no reviewable content; refusing to report a "
            "clean review for a diff that was never read",
            stages,
        )

    # Each chunk is told only about the open findings it can actually judge
    # (see review.delta.findings_for_chunk), so the notes differ per chunk and
    # all of them are part of the resume key.
    delta_notes: dict[int, str] = {}
    if delta is not None:
        delta_notes = {
            chunk.index: render_delta_note(delta, findings_for_chunk(delta, chunk, chunks), chunks)
            for chunk in chunks
        }
    # Policy is read once, here: the repo profile it holds gives each chunk's
    # prompt the stated class rules for its files, states findings about the
    # diff below, and the evaluator judges all findings under the same read.
    context = evaluation if evaluation is not None else EvaluationContext()
    policy = read_context_policy(context)
    changeset_block = (
        summarize_changeset(changeset, policy, context.policy_base_sha)
        if changeset is not None
        else None
    )
    # The justification is quoted into every chunk prompt of a run the lighter path
    # is open to, so the resume key binds it.
    docs_note = (
        render_justification_note(changeset_block, changeset.justification)
        if changeset is not None and changeset_block is not None
        else ""
    )
    class_rules = {chunk.index: chunk_class_rules(policy, chunk) for chunk in chunks}
    class_rules_sent = {
        chunk.index: class_rules_evidence(policy, chunk, class_rules[chunk.index])
        for chunk in chunks
    }
    plan = _PassPlan(
        chunks=chunks,
        profile=profile,
        run_dir=run_dir,
        head_sha=acquired.head_sha,
        runner=runner,
        delta_notes=delta_notes,
        class_rules=class_rules,
        class_rules_sent=class_rules_sent,
        docs_note=docs_note,
        resume_note="\0".join(delta_notes[chunk.index] for chunk in chunks) if delta_notes else "",
        resume_rules="\0".join(class_rules[chunk.index] for chunk in chunks),
        call_sites_note=call_sites_note,
        removed_note=removed_note,
        temp_parent=temp_parent,
    )
    # A delta review accounts for the findings a prior review left open, which is
    # one judgment of one pass; the passes are for a full review.
    passes = profile.passes if delta is None else 1
    pass_records: list[dict[int, dict[str, Any]]] = []
    for pass_index in range(passes):
        ran = _run_pass(plan, pass_index, stage, stages)
        if isinstance(ran, RunOutcome):
            return ran
        pass_records.append(ran)
    records = pass_records[0]

    for pass_index, pass_chunks in enumerate(pass_records):
        _notice_ignored_severity(pass_chunks, _pass_prefix(pass_index))
        _notice_reply_problems(pass_chunks, _pass_prefix(pass_index))
    by_index = {chunk.index: chunk for chunk in chunks}
    per_pass = [
        [
            (index, with_fingerprints(record.get("findings", []), by_index[index]))
            for index, record in sorted(pass_chunks.items())
        ]
        for pass_chunks in pass_records
    ]
    per_chunk = per_pass[0]
    carried: list[dict[str, Any]] = []
    kept: list[tuple[dict[str, Any], dict[str, Any]]] = []
    resolved: list[dict[str, Any]] = []
    left_open: list[dict[str, Any]] = []
    prior_open = 0
    if delta is not None:
        touched = {name for chunk in chunks for name in chunk.files}
        # Accounting runs only here, after every chunk is ok, so a failed or
        # exhausted chunk can never have resolved anything.
        explicit = reviewer_resolved_positions(
            delta,
            chunks,
            {index: _resolved_ids_of(record) for index, record in records.items()},
        )
        accounting = account_for_prior(
            delta, touched, merge_findings(per_chunk), chunks, explicit
        )
        carried, kept, resolved = accounting.carried, accounting.kept, accounting.resolved
        left_open = accounting.left_open
        prior_open = delta.prior_open_count
        per_chunk.append((0, carried + left_open))
    rule_findings = profile_findings(policy, chunks, context.profile_settings)
    if rule_findings:
        # Rule findings are read from the diff, not sampled, so every pass has them.
        for pairs in per_pass:
            pairs.append((0, rule_findings))

    def blocking_ids(pass_findings: list[dict[str, Any]]) -> frozenset[str]:
        judged = evaluate_findings(pass_findings, acquired.head_sha, context, policy=policy)
        return frozenset(item.id for item in judged.blocking)

    union = union_passes(per_pass, blocking_ids)
    merged_findings = union.findings
    if not profile.defect_class:
        # A prior finding carried forward may state a class from an earlier
        # review; a deployment that states none keeps none.
        merged_findings = without_class_keys(merged_findings)
    _mark_prior_locations(merged_findings, kept)
    # Severity and blocking are computed here, after the merge and the accounting
    # of prior findings, so a kept prior finding is judged again under the policy
    # of this run's base revision rather than carried with its old standing.
    verdict = evaluate_findings(merged_findings, acquired.head_sha, context, policy=policy)
    findings = annotate_findings(merged_findings, verdict)
    findings_path = run_dir / FINDINGS_FILENAME
    document = {
        "schema": FINDINGS_SCHEMA,
        "owner": acquired.owner,
        "repo": acquired.repo,
        "pr_number": acquired.pr_number,
        "head_sha": acquired.head_sha,
        "base_sha": acquired.base_sha,
        "mode": MODE_DELTA if delta is not None else MODE_FULL,
        "since_head": delta.since_head if delta is not None else None,
        "carried_count": len(carried),
        **(
            _accounting_fields(prior_open, len(kept) + len(left_open), resolved)
            if delta is not None
            else {}
        ),
        "chunk_count": len(chunks),
        "chunks": [
            {
                key: records[chunk.index].get(key)
                for key in (
                    "index", "engine", "engine_label", "nonce", "attempts", "exit_code", "files",
                    "carrier_unavailable_reason", "carrier_failure",
                )
            }
            # Taken from the plan, not the persisted record, so a chunk cached by
            # an earlier release carries its spans too. They are what lets a
            # later reader see where this review's chunks were cut.
            | {"hunks": [asdict(span) for span in chunk.hunks]}
            | (
                {KEY_CLASS_RULES: records[chunk.index][KEY_CLASS_RULES]}
                if KEY_CLASS_RULES in records[chunk.index]
                else {}
            )
            for chunk in chunks
        ],
        **(
            {
                KEY_PASSES_TOTAL: passes,
                KEY_STABILITY: union.stability,
                KEY_PASS_CHUNKS: _pass_chunk_entries(pass_records),
            }
            if union.stability is not None
            else {}
        ),
        **verdict_document_fields(verdict, context),
        "findings": findings,
    }
    try:
        _write_json(findings_path, document)
    except OSError as exc:
        stage("merged", "failed", reason=REASON_RUN_DIR_UNWRITABLE)
        return _blocked("merged", REASON_RUN_DIR_UNWRITABLE, f"cannot write {str(findings_path)!r}: {exc}", stages)
    stage("merged", "ok", findings=len(findings))
    return RunOutcome(
        EXIT_COMPLETE,
        RESULT_COMPLETE,
        {
            "result": RESULT_COMPLETE,
            "findings_file": str(findings_path),
            "run_dir": str(run_dir),
            "head_sha": acquired.head_sha,
            "base_sha": acquired.base_sha,
            "mode": MODE_DELTA if delta is not None else MODE_FULL,
            "chunk_count": len(chunks),
            "finding_count": len(findings),
            "blocking_count": len(verdict.blocking),
            KEY_VERDICT_OUTCOME: verdict.outcome,
            KEY_VERDICT_REASONS: document[KEY_VERDICT_REASONS],
            "carried_count": len(carried),
            KEY_CLASS_RULES: _class_rules_summary(records),
            **({KEY_CHANGESET: changeset_block} if changeset_block is not None else {}),
            **({"removed_behaviour": removed_behaviour} if removed_behaviour is not None else {}),
            **(
                _accounting_fields(prior_open, len(kept) + len(left_open), resolved)
                if delta is not None
                else {}
            ),
            **(
                {"unknown_resolved_findings": list(unknown_resolutions)}
                if unknown_resolutions is not None
                else {}
            ),
            **_engine_summary(
                pass_chunks[i] for pass_chunks in pass_records for i in (c.index for c in chunks)
            ),
            **(
                {KEY_PASSES_TOTAL: passes, KEY_STABLE: union.stability[KEY_STABLE]}
                if union.stability is not None
                else {}
            ),
        },
        stages,
    )
