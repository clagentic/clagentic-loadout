"""`loadout-session layer`: the loadout state roots each role's layer grants, through
the verb's real entry point with a synthetic user-level config. Synthetic names
only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.merge import detached_pre_check, tool_merge_tree
from clagentic_loadout.repo_checks import store as check_store
from clagentic_loadout.repo_test import store as test_store
from clagentic_loadout.review import cli as review_cli
from clagentic_loadout.review import review_queue
from clagentic_loadout.review.policy_source import PROFILE_PATH
from clagentic_loadout.session.verb import main as session_main
from clagentic_loadout.spec import store as spec_store
from clagentic_loadout.spec import verb as spec_verb
from clagentic_loadout.verdict_record import review_evidence, review_record
from clagentic_loadout.verdict_record import store as record_store
from tests._review_evaluate_support import commit_files, make_repo

SCRATCH = "/srv/scratch/{role}"
STATE_ENV_VARS = (
    spec_store.SPECS_DIR_ENV_VAR,
    test_store.REPORTS_DIR_ENV_VAR,
    "CLAGENTIC_LOADOUT_CHECK_REPORTS_DIR",
    review_cli.RUN_ROOT_ENV_VAR,
    review_record.REVIEW_RECORDS_DIR_ENV_VAR,
    review_evidence.REVIEW_EVIDENCE_DIR_ENV_VAR,
    record_store.RECORDS_DIR_ENV_VAR,
    tool_merge_tree.TREES_DIR_ENV_VAR,
    detached_pre_check.ROOT_ENV_VAR,
    review_queue.QUEUE_DIR_ENV_VAR,
)

SPECS, TESTS, CHECKS = "specs", "test-reports", "check-reports"
RUNS, RECORDS, EVIDENCE = "review-runs", "review-records", "review-evidence"
VERDICTS, TREES, PRE_CHECKS = "verdict-records", "merge-trees", "detached-pre-checks"
QUEUE = "review-queue"
REVIEW = [RUNS, RECORDS, EVIDENCE, VERDICTS, QUEUE]
NONE: list[str] = []

ROLE_ROWS = [
    ("project-orchestrator", [SPECS]),
    ("lead", [SPECS]),
    ("planner", [SPECS]),
    ("planning_reader", [SPECS]),
    ("builder", NONE),
    ("reviewer", REVIEW),
    ("security-reviewer", REVIEW),
    ("security", REVIEW),
    ("release-manager", [VERDICTS, TREES, PRE_CHECKS, TESTS, CHECKS]),
    ("merger", [VERDICTS, TREES, PRE_CHECKS, TESTS, CHECKS]),
    ("coordinator", NONE),
    ("troubleshooter", NONE),
    ("analysis", NONE),
    ("observer", NONE),
    ("researcher", NONE),
    ("research", NONE),
    ("sysadmin", NONE),
    ("infra", NONE),
    ("unknown-role", NONE),
]


@pytest.fixture
def cfg(tmp_path, monkeypatch) -> Path:
    for name in STATE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "cfg"
    root.mkdir()
    (root / "config.yaml").write_text(
        yaml.safe_dump({"session_profile": {"scratch_root": SCRATCH}}), encoding="utf-8"
    )
    return root


def _directories(cfg: Path, capsys, role: str) -> list[str]:
    assert session_main(["layer", "--role", role], config_root=cfg) == 0
    return json.loads(capsys.readouterr().out)["permissions"]["additionalDirectories"]


OVERRIDE_ROWS = [
    ("project-orchestrator", [SPECS], {SPECS: ("env", spec_store.SPECS_DIR_ENV_VAR)}),
    (
        "release-manager",
        [VERDICTS, TREES, PRE_CHECKS, TESTS, CHECKS],
        {TESTS: ("config", ("test", test_store.CONFIG_KEY_REPORTS_DIR))},
    ),
    ("reviewer", REVIEW, {QUEUE: ("env", review_queue.QUEUE_DIR_ENV_VAR)}),
]


def _override(cfg: Path, monkeypatch, tmp_path: Path, kind: str, how: tuple) -> str:
    elsewhere = str(tmp_path / f"elsewhere-{kind}")
    mechanism, key = how
    if mechanism == "env":
        monkeypatch.setenv(key, elsewhere)
    else:
        section, name = key
        doc = yaml.safe_load((cfg / "config.yaml").read_text(encoding="utf-8"))
        doc[section] = {name: elsewhere}
        (cfg / "config.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return elsewhere


@pytest.mark.parametrize(
    "role,kinds,overrides",
    [(role, kinds, {}) for role, kinds in ROLE_ROWS] + OVERRIDE_ROWS,
)
def test_each_role_is_granted_exactly_the_roots_its_verbs_write(
    cfg, capsys, tmp_path, monkeypatch, role, kinds, overrides
):
    moved = {
        kind: _override(cfg, monkeypatch, tmp_path, kind, how) for kind, how in overrides.items()
    }
    expected = [SCRATCH.replace("{role}", role)] + [
        moved.get(kind, str(cfg / "state" / kind)) for kind in kinds
    ]
    assert _directories(cfg, capsys, role) == expected


def test_seal_writes_under_the_roots_the_project_orchestrator_layer_grants(
    cfg, capsys, tmp_path
):
    granted = _directories(cfg, capsys, "project-orchestrator")
    repo = make_repo(tmp_path)
    profile = {"class": "released-tool", "test": {"full": ["python3", "-m", "pytest", "--junitxml={junit}"]}}
    commit_files(repo, {PROFILE_PATH: yaml.safe_dump(profile), "README.md": "x\n"})

    code = spec_verb.main(
        ["new", "--role", "project-orchestrator", "--repo-path", str(repo)], config_root=cfg
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    draft = json.loads(captured.out)
    draft["goal"] = "Add a thing."
    draft["acceptance_criteria"] = [{"id": "ac-1", "given": "g", "when": "w", "then": "t"}]
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(draft), encoding="utf-8")

    code = spec_verb.main(
        ["seal", "--file", str(draft_path), "--repo-path", str(repo)], config_root=cfg
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    sealed = Path(json.loads(captured.out)["artifact"])
    assert any(root in map(str, sealed.parents) for root in granted)
