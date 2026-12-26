"""session.state_roots -- the loadout state roots a role's own verbs write.

A role's settings layer grants write access to exactly these roots, beside its
scratch root, so the role's verbs can leave their records from inside the
sandbox. Which store kinds a role writes is data (``ROLE_STORE_KINDS``); where a
kind lives is whatever that store's own root function says (environment
variable, then user config, then ``<user config root>/state/<subdir>``). No
order is repeated here: each kind maps to a call of the store's existing
resolver, evaluated when the layer is built.

A role word is resolved to its final role through the legacy alias table of
``role_vocabulary``; a word loadout does not know, and a role whose verbs write
no loadout state, gets no root. A deployment-configured file such as the
rulings registry is not loadout state and is never granted here.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from clagentic_loadout.role_vocabulary import LEGACY_ALIASES

KIND_SPECS = "specs"
KIND_TEST_REPORTS = "test-reports"
KIND_CHECK_REPORTS = "check-reports"
KIND_REVIEW_RUNS = "review-runs"
KIND_REVIEW_RECORDS = "review-records"
KIND_REVIEW_EVIDENCE = "review-evidence"
KIND_VERDICT_RECORDS = "verdict-records"
KIND_MERGE_TREES = "merge-trees"
KIND_DETACHED_PRE_CHECKS = "detached-pre-checks"
KIND_REVIEW_QUEUE = "review-queue"

_REVIEW_KINDS = (
    KIND_REVIEW_RUNS,
    KIND_REVIEW_RECORDS,
    KIND_REVIEW_EVIDENCE,
    KIND_VERDICT_RECORDS,
    KIND_REVIEW_QUEUE,
)

#: Final role -> the store kinds its verbs write. A role absent here writes no
#: loadout state.
ROLE_STORE_KINDS: dict[str, tuple[str, ...]] = {
    "project-orchestrator": (KIND_SPECS,),
    "planner": (KIND_SPECS,),
    # A builder is granted no state root: test-reports, check-reports and
    # verdict-records are stores a gate reads, and the sandbox is the only bound
    # on a builder session's shell.
    "builder": (),
    "reviewer": _REVIEW_KINDS,
    "security-reviewer": _REVIEW_KINDS,
    "release-manager": (
        KIND_VERDICT_RECORDS,
        KIND_MERGE_TREES,
        KIND_DETACHED_PRE_CHECKS,
        KIND_TEST_REPORTS,
        KIND_CHECK_REPORTS,
    ),
}


def _specs(config_root: str | Path | None) -> Path:
    from clagentic_loadout.spec.store import specs_root

    return specs_root(config_root=config_root)


def _test_reports(config_root: str | Path | None) -> Path:
    from clagentic_loadout.repo_test.store import reports_root

    return reports_root(config_root=config_root)


def _check_reports(config_root: str | Path | None) -> Path:
    from clagentic_loadout.repo_checks.store import reports_root

    return reports_root(config_root=config_root)


def _review_runs(config_root: str | Path | None) -> Path:
    from clagentic_loadout.review.cli import resolve_run_root

    return resolve_run_root(None, config_root)


def _review_records(config_root: str | Path | None) -> Path:
    from clagentic_loadout.verdict_record.review_record import review_records_root

    return review_records_root(config_root=config_root)


def _review_evidence(config_root: str | Path | None) -> Path:
    from clagentic_loadout.verdict_record.review_evidence import review_evidence_root

    return review_evidence_root(config_root=config_root)


def _verdict_records(config_root: str | Path | None) -> Path:
    from clagentic_loadout.verdict_record.store import records_root

    return records_root(config_root=config_root)


def _merge_trees(config_root: str | Path | None) -> Path:
    from clagentic_loadout.merge.tool_merge_tree import trees_root

    return trees_root(config_root=config_root)


def _detached_pre_checks(config_root: str | Path | None) -> Path:
    from clagentic_loadout.merge.detached_pre_check import records_root

    return records_root(config_root=config_root)


def _review_queue(config_root: str | Path | None) -> Path:
    from clagentic_loadout.review.review_queue import queue_directory

    return queue_directory(config_root=config_root)


_RESOLVERS: dict[str, Callable[[str | Path | None], Path]] = {
    KIND_SPECS: _specs,
    KIND_TEST_REPORTS: _test_reports,
    KIND_CHECK_REPORTS: _check_reports,
    KIND_REVIEW_RUNS: _review_runs,
    KIND_REVIEW_RECORDS: _review_records,
    KIND_REVIEW_EVIDENCE: _review_evidence,
    KIND_VERDICT_RECORDS: _verdict_records,
    KIND_MERGE_TREES: _merge_trees,
    KIND_DETACHED_PRE_CHECKS: _detached_pre_checks,
    KIND_REVIEW_QUEUE: _review_queue,
}


def store_kinds_for(role: str) -> tuple[str, ...]:
    """The store kinds *role* (a final role or a legacy word) writes."""
    return ROLE_STORE_KINDS.get(LEGACY_ALIASES.get(role, role), ())


def state_roots_for(role: str, *, config_root: str | Path | None = None) -> list[str]:
    """The resolved state roots *role* writes, as absolute-path strings in table
    order with duplicates dropped."""
    roots: list[str] = []
    for kind in store_kinds_for(role):
        root = str(_RESOLVERS[kind](config_root))
        if root not in roots:
            roots.append(root)
    return roots


__all__ = ["ROLE_STORE_KINDS", "state_roots_for", "store_kinds_for"]
