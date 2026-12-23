"""review.procedure -- the `procedure` subcommand of `loadout-review`.

For a reviewer role, a pull request and an optional sealed spec, `procedure` pins the
head and stages its files (the same host read and staging `stage` performs), creates a
work directory and prints the finished command lines the reviewer runs, in order, to
review, judge its drops, check them, stage its files for the post to keep, stage the inputs
the post reads (``stage-inputs``; the post takes no file path), and post. It prints; it never
runs a line and it adds no refusal of its own beyond an unusable input.

Every printed line is one physical line that runs as written: a flag name is a literal
taken from the verb that owns it, every value is shell-quoted, and no line holds a
placeholder, a heredoc or a shell variable. The reviewer's judgement reaches the lines
only through ``--record`` arguments appended to the apply line (see review.apply_drops
and ``records_input``); the apply line writes the records it used to the records file.

Layout under ``--out DIR``: ``DIR/head`` is the stage directory, ``DIR/work`` is the
caller's (the run directory, the records file, and every output the lines write).
"""

from __future__ import annotations

import argparse
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.platform_detect import PLATFORM_FORGEJO
from clagentic_loadout.review.atomic_io import create_private_dir
from clagentic_loadout.review.drop_records import facts_form
from clagentic_loadout.review.profile_spec_section import show_line
from clagentic_loadout.review.stage_manifest import MANIFEST_NAME

STAGE_DIR_NAME = "head"
WORK_DIR_NAME = "work"
RUN_DIR_NAME = "run"
FINDINGS_NAME = "findings.json"
RECORDS_NAME = "records.txt"
JUDGED_NAME = "judged.json"
DROPPED_NAME = "dropped.json"
WITHHELD_NAME = "withheld.json"
COVERAGE_NAME = "coverage.json"
REJECT_REASON_NAME = "reject-reason.txt"
RECORD_FLAG = "--record"
HITS_JUDGED_NAME = "hits-judged.json"
HITS_DROPPED_NAME = "hits-dropped.json"

STEP_CRITERIA = "criteria"
STEP_RUN = "run"
STEP_HITS = "hits"
STEP_APPLY = "apply"
STEP_CHECK = "check"
STEP_STAGE_INPUTS = "stage_inputs"
STEP_STAGE_INPUTS_REJECT = "stage_inputs_reject"
STEP_POST_CLEAN = "post_clean"
STEP_POST_BLOCKING = "post_blocking"
STEP_POST_CLEAN_REJECT = "post_clean_reject"
STEP_POST_BLOCKING_REJECT = "post_blocking_reject"
STEP_STAGE_EVIDENCE = "stage_evidence"
STEP_TEARDOWN = "teardown"


class ProcedureInputError(Exception):
    """An input cannot be printed into a command line; nothing was staged."""


def add_procedure_parser(
    subparsers: Any, add_common: Callable[[argparse.ArgumentParser], None]
) -> None:
    procedure = subparsers.add_parser(
        "procedure",
        help="Pin a pull request's head, stage it and print the review steps as command lines.",
        description="Reads the pull request through the host API as `stage` does (--caller "
        "binds that read), writes the head copies and their manifest under OUT/head, creates "
        "OUT/work, and prints one JSON object: the pinned head, the "
        "manifest, the files the steps read and write, records_input (the step that takes "
        "records and how a record is added to its line) and an ordered list of {step, line}. "
        "Each line runs as written: no placeholder, heredoc or shell variable, every value "
        "shell-quoted. With --spec-hash the lines also read the spec's criteria, carry the "
        "coverage and add the two reject variants of the post. Nothing is run and no rule is "
        "applied; the only refusals are of an unusable input.",
    )
    add_common(procedure)
    procedure.add_argument(
        "--role",
        required=True,
        help="The reviewer role, printed into the lines (--caller on run, post and "
        "stage-evidence). It is an opaque word; no behaviour depends on it.",
    )
    procedure.add_argument(
        "--out",
        required=True,
        help="A new directory, or an existing empty one (else exit 64, nothing written). The "
        "stage goes in OUT/head and the reviewer's work files in OUT/work.",
    )
    procedure.add_argument(
        "--spec-hash",
        default=None,
        help="The sealed spec the review is against (its sha256, as printed by `loadout-spec "
        "seal`). It must be in the specs store.",
    )
    procedure.add_argument(
        "--scanner-input",
        default=None,
        help="The path where the role's scanner input will be written. It is not read now: it "
        "is carried by the apply and post lines and kept with the review's files, and a step "
        "is added that lists its numbered hits.",
    )
    procedure.add_argument(
        "--version",
        action="version",
        version=f"loadout-review {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )


@dataclass(frozen=True)
class ProcedureInputs:
    """What the lines are built from. Paths are absolute and resolved."""

    role: str
    repo: str
    pr: int
    platform: str
    head_sha: str
    stage_dir: Path
    work_dir: Path
    spec_hash: str | None = None
    scanner_input: str | None = None
    git_host_base_url: str | None = None


def kept_file_names(spec_hash: str | None) -> tuple[str, ...]:
    """The file names `stage-evidence` is given, which must differ from one another
    and from the scanner input's own name."""
    names = [FINDINGS_NAME, JUDGED_NAME, DROPPED_NAME, WITHHELD_NAME, RECORDS_NAME]
    if spec_hash is not None:
        names.append(COVERAGE_NAME)
    return tuple(names)


def check_printable(values: dict[str, str]) -> None:
    """Refuse a value that cannot sit inside one physical command line."""
    for label, value in values.items():
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ProcedureInputError(
                f"{label} holds a control character or a newline, which cannot be printed "
                f"into a single command line: {value!r}"
            )


def check_not_option(values: dict[str, str]) -> None:
    """Refuse a value printed as a flag's argument that starts with '-': the verb's
    parser would read it as an option, and the line would fail as written."""
    for label, value in values.items():
        if value.startswith("-"):
            raise ProcedureInputError(
                f"{label} {value!r} starts with '-', so the printed line would read it as an "
                "option; give a value that does not start with '-'"
            )


def check_scanner_input(
    scanner_input: str | None, spec_hash: str | None, out: Path
) -> None:
    """The scanner input is kept beside the review's own files, by file name, and
    must not be a path the procedure generates or prints (it would be overwritten
    by, or read as, one of them)."""
    if scanner_input is None:
        return
    name = Path(scanner_input).name
    if name in kept_file_names(spec_hash):
        raise ProcedureInputError(
            f"--scanner-input {scanner_input!r} has the file name {name!r}, which is also a "
            "file the review keeps; give the scanner input another file name"
        )
    resolved = Path(scanner_input).expanduser().resolve()
    generated = work_files(
        ProcedureInputs(
            role="", repo="", pr=0, platform="", head_sha="",
            stage_dir=out / STAGE_DIR_NAME, work_dir=out / WORK_DIR_NAME,
            spec_hash=spec_hash, scanner_input=scanner_input,
        )
    )
    for label, path in generated.items():
        if label != "scanner_input" and path is not None and Path(path).resolve() == resolved:
            raise ProcedureInputError(
                f"--scanner-input {scanner_input!r} resolves to {str(resolved)!r}, which is the "
                f"procedure's own {label} path; give the scanner input another path"
            )


def command_line(*parts: str) -> str:
    """The parts as one shell-quoted physical line."""
    return " ".join(shlex.quote(part) for part in parts)


def work_files(inputs: ProcedureInputs) -> dict[str, str | None]:
    work = inputs.work_dir
    spec = inputs.spec_hash is not None
    scanner = inputs.scanner_input is not None
    return {
        "manifest": str(inputs.stage_dir / MANIFEST_NAME),
        "stage_dir": str(inputs.stage_dir),
        "work_dir": str(work),
        "run_dir": str(work / RUN_DIR_NAME),
        "findings": str(work / RUN_DIR_NAME / FINDINGS_NAME),
        "records": str(work / RECORDS_NAME),
        "judged": str(work / JUDGED_NAME),
        "dropped": str(work / DROPPED_NAME),
        "withheld": str(work / WITHHELD_NAME),
        "coverage": str(work / COVERAGE_NAME) if spec else None,
        "reject_reason": str(work / REJECT_REASON_NAME) if spec else None,
        "scanner_input": inputs.scanner_input,
        "hits_judged": str(work / HITS_JUDGED_NAME) if scanner else None,
        "hits_dropped": str(work / HITS_DROPPED_NAME) if scanner else None,
    }


def _host_flags(inputs: ProcedureInputs) -> list[str]:
    flags = ["--repo", inputs.repo, "--pr", str(inputs.pr), "--platform", inputs.platform]
    if inputs.platform == PLATFORM_FORGEJO and inputs.git_host_base_url is not None:
        flags += ["--git-host-base-url", inputs.git_host_base_url]
    return flags


def build_lines(inputs: ProcedureInputs) -> list[dict[str, str]]:
    """The ordered ``{step, line}`` list for *inputs*."""
    files = work_files(inputs)
    spec, scanner = inputs.spec_hash, inputs.scanner_input
    steps: list[dict[str, str]] = []

    def add(step: str, *parts: str) -> None:
        steps.append({"step": step, "line": command_line(*parts)})

    if spec is not None:
        steps.append(
            {"step": STEP_CRITERIA, "line": show_line(spec, "acceptance_criteria")}
        )
    run = ["loadout-review", "run", "--caller", inputs.role, *_host_flags(inputs)]
    run += ["--out", files["run_dir"]]
    if spec is not None:
        run += ["--spec-hash", spec]
    add(STEP_RUN, *run)
    if scanner is not None:
        add(
            STEP_HITS, "loadout-review", "apply-drops",
            "--findings", files["findings"],
            "--judged-out", files["hits_judged"], "--dropped-out", files["hits_dropped"],
            "--scanner-input", scanner,
        )
    apply = [
        "loadout-review", "apply-drops",
        "--findings", files["findings"], "--records-out", files["records"],
        "--judged-out", files["judged"], "--dropped-out", files["dropped"],
        "--withheld-out", files["withheld"], "--manifest", files["manifest"],
    ]
    if scanner is not None:
        apply += ["--scanner-input", scanner]
    if spec is not None:
        apply += ["--coverage-out", files["coverage"], "--reject-reason-out", files["reject_reason"]]
    add(STEP_APPLY, *apply)
    add(
        STEP_CHECK, "loadout-review", "check-drops",
        "--manifest", files["manifest"], "--dropped", files["dropped"],
        "--findings", files["judged"],
    )

    def stage_inputs(*extra: str) -> list[str]:
        # The post reads its input files only from the set this step stages for the
        # caller, repository and pull request; the post lines below carry no file path.
        parts = [
            "loadout-review", "stage-inputs", "--caller", inputs.role,
            "--repo", inputs.repo, "--pr", str(inputs.pr),
            "--findings", files["judged"], "--dropped", files["dropped"],
            "--withheld", files["withheld"],
        ]
        if scanner is not None:
            parts += ["--scanner-input", scanner]
        if spec is not None:
            parts += ["--spec-coverage", files["coverage"]]
        return [*parts, *extra]

    def post(status: str) -> list[str]:
        parts = [
            "loadout-review", "post", "--caller", inputs.role, *_host_flags(inputs),
            "--status", status,
        ]
        if spec is not None:
            parts += ["--spec-hash", spec]
        return parts

    # Staged before the post, which keeps the staged set under the comment it verifies:
    # no step writes the evidence store from inside the reviewer's sandbox.
    stage = [
        "loadout-review", "stage-evidence", "--caller", inputs.role, "--repo", inputs.repo,
        "--pr", str(inputs.pr), "--head-sha", inputs.head_sha,
    ]
    kept = [
        files["findings"], files["judged"], files["dropped"], files["withheld"], files["records"],
    ]
    if spec is not None:
        kept.append(files["coverage"])
    if scanner is not None:
        kept.append(scanner)
    for path in kept:
        stage += ["--file", path]
    add(STEP_STAGE_EVIDENCE, *stage)
    add(STEP_STAGE_INPUTS, *stage_inputs())
    add(STEP_POST_CLEAN, *post("clean"))
    add(STEP_POST_BLOCKING, *post("blocking"))
    if spec is not None:
        # The reject reason is one more staged input, so the reject variants stage the
        # whole set again with it before their post.
        add(
            STEP_STAGE_INPUTS_REJECT,
            *stage_inputs("--reject-justification-file", files["reject_reason"]),
        )
        add(STEP_POST_CLEAN_REJECT, *post("clean"))
        add(STEP_POST_BLOCKING_REJECT, *post("blocking"))
    add(STEP_TEARDOWN, "loadout-review", "teardown", "--manifest", files["manifest"])
    return steps


#: A complete record that adds a finding, printed as an example.
ADD_EXAMPLE = (
    "add src/orders.py:12 RULE-1 category=correctness,reachable=yes,"
    "attacker_precondition=none,confidentiality=none,integrity=partial,availability=none,"
    "durability=durable the total is lost when the call is retried"
)


def records_input() -> dict[str, str]:
    """Which printed step takes the reviewer's records and how one is added to it."""
    return {
        "step": STEP_APPLY,
        "flag": RECORD_FLAG,
        "rule": (
            f"append one shell-quoted {RECORD_FLAG} argument per record to the {STEP_APPLY} "
            f"line; with no records the line runs as printed. The {STEP_APPLY} step writes "
            "the records it used to the records file. A candidate whose text must not be "
            "posted takes 'withhold <id> <dropped|open> <reason>' instead of drop: the "
            "comment states only how many are withheld, and an open one blocks. A later post "
            "at the same head settles an open one with --settle-withheld <id> <reason>: never "
            "on a reviewer's own judgement, only after the caller's ruling, and the reason "
            "names where that ruling is recorded. A reason in a --record or --settle-withheld "
            "argument can be read by other local users and kept in a shell history, so write "
            "no text of the candidate there. A defect the run did not raise is added with "
            "'add <file>:<line> <rule_id> <facts> <message>', on a line the diff shows, for "
            f"example '{ADD_EXAMPLE}'; <facts> is name=value pairs joined by commas, category "
            f"required and each fact left out counting as the worst case ({facts_form()}). A "
            "private one is added and withheld in one call, 'withhold a1 open <reason>' (a1 is "
            "the first add record), and its text goes in by a records file given with "
            "--records instead of --record."
        ),
    }


def create_work_area(inputs: ProcedureInputs) -> None:
    """Create the work directory. No records file is created: `apply-drops` writes
    records.txt itself (--records-out), and the hits step runs with no records.
    A directory made here is owner only: the files written in it hold what the
    engine and the reviewer said."""
    create_private_dir(inputs.work_dir)


__all__ = [
    "RECORD_FLAG",
    "records_input",
    "RECORDS_NAME",
    "STAGE_DIR_NAME",
    "WORK_DIR_NAME",
    "ProcedureInputError",
    "ProcedureInputs",
    "add_procedure_parser",
    "build_lines",
    "command_line",
    "check_printable",
    "check_not_option",
    "check_scanner_input",
    "create_work_area",
    "kept_file_names",
    "work_files",
]
