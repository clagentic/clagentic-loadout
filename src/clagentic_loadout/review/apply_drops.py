"""review.apply_drops — the `apply-drops` subcommand of `loadout-review`.

A reviewer's judgement of its candidates is a records file or inline --record
arguments (review.drop_records):
which findings and scanner hits it drops and why, which findings it adds, and in a spec review the tag of
each kept finding, the coverage of each criterion and, optionally, a rejection of
the docs-only justification. `apply-drops` turns it into the files `post` reads:
the judged findings, the dropped entries, the coverage and the rejection reason.
A withheld candidate leaves the judged findings like a dropped one but never
enters the dropped entries: it is written in full to an output of its own, and the
judged findings document states the digest of that file, so a withhold record needs
a findings document and not a bare array. A document that states one takes no
further record. The withheld file, and a records file that holds a withhold
record, are readable by their owner only.

An added finding follows the kept ones in the judged findings, with its facts and
the mark `reviewer_added` and with no severity or fingerprint; `post` checks its
line against the diff, which this offline verb does not have. One that a later
step would remove or replace without a word is refused here.

Nothing the reviewer wrote is passed to a shell, eval or template; reasons and
texts are stored as strings. Offline: no host read, no caller. Every input is
checked before any output is written, so a refusal (exit 64) leaves every output
path as it was.

Exit codes: 0 written; 1 usage (--records with --record, or a spec-mode flag without
its pair); 64 an input is unusable (the message names the path, the line of the
records file or the --record argument number).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.merge.fence_state import KEY_REVIEWER_ADDED
from clagentic_loadout.review import atomic_io, stage_manifest
from clagentic_loadout.review.drop_records import (
    Records,
    RecordsError,
    Withhold,
    facts_form,
    parse_arguments,
    parse_records,
)
from clagentic_loadout.review.dropped_overlap import candidate_id, is_listed, messages_by_id
from clagentic_loadout.review.scanner_findings import finding_rule_id
from clagentic_loadout.review.scanner_input import (
    ScannerHit,
    ScannerInput,
    ScannerInputError,
    parse_scanner_input,
)
from clagentic_loadout.review.withheld import KEY_WITHHELD_DIGEST, counts_of, digest_of
from clagentic_loadout.sha import FULL_SHA_RE

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_REFUSED = 64


class ApplyError(Exception):
    """An input cannot be used; the message names the path or the records line."""


def add_apply_drops_parser(subparsers: Any) -> None:
    apply = subparsers.add_parser(
        "apply-drops",
        help="Turn a reviewer's drop records into the files `post` reads.",
        description="Reads the findings document of `run`, records (a records file with one "
        "record per line, or one --record argument each: 'drop <id> <reason>', 'tag <n> <tag>', "
        "'cover <criterion> <met|unmet>', 'reject <text>', 'withhold <id> <dropped|open> "
        "<reason>', 'add <file>:<line> <rule_id> <facts> <message>'; <id> is a finding's "
        "zero-based position, sN, a scanner hit's number, or, for tag and withhold open, aN, "
        "the Nth add record) and optionally the scanner input and a stage "
        "manifest. Writes the judged "
        "findings (the document without the dropped findings), the dropped entries `post "
        "--dropped` takes (with read_at, the manifest's head, when --manifest is given) and, "
        "in spec mode, the coverage and the rejection reason. A withheld candidate is left out "
        "of the findings and the dropped entries and written to --withheld-out, and the judged "
        "findings state the digest of that file (a bare findings array cannot, and is refused "
        "with a withhold record; a document that states one takes no further pass). An add "
        "record puts a finding the run did not raise into the judged findings, marked "
        "reviewer_added; `post` checks that the diff shows its line. <facts> is name=value "
        "pairs joined by commas, category required and every fact left out scored as the "
        f"worst case: {facts_form()}. Prints "
        "one "
        "JSON object with the paths, the drop counts, the withheld counts and entries, and "
        "every added finding with its aN id and every scanner hit with its sN id; no records "
        "lists the hits. Nothing is written when any input is unusable (exit 64). "
        "Offline: no host read, no caller.",
    )
    apply.add_argument("--findings", required=True, help="The findings document `run` wrote.")
    apply.add_argument("--records", default=None, help="The records file (UTF-8 text). Not with --record.")
    apply.add_argument(
        "--record",
        action="append",
        default=None,
        help="One record, in the records-file grammar, as one argument; repeat it for more "
        "records. Read as data, never by a shell, and it needs no file. A value holding a "
        "newline or carriage return is refused. Not with --records. With neither, there are no "
        "records.",
    )
    apply.add_argument(
        "--records-out",
        default=None,
        help="Where to write the records used: the records file's text as read, or the inline "
        "records one per line. Written only when every input is usable.",
    )
    apply.add_argument("--judged-out", required=True, help="Where to write the judged findings.")
    apply.add_argument("--dropped-out", required=True, help="Where to write the dropped entries.")
    apply.add_argument(
        "--withheld-out",
        default=None,
        help="Where to write the withheld candidates, each in full with its state and reason "
        "(an empty array when there are none). Required with a withhold record.",
    )
    apply.add_argument(
        "--scanner-input",
        default=None,
        help="The scanner input of the review: its hits are numbered s1, s2, ... in file order "
        "and may be dropped by that id.",
    )
    apply.add_argument(
        "--manifest",
        default=None,
        help="The stage manifest of the review: every dropped entry then carries read_at, "
        "the manifest's head.",
    )
    apply.add_argument(
        "--coverage-out",
        default=None,
        help="Spec mode: where to write the coverage (needs --reject-reason-out). Turns on "
        "tag, cover and reject records: every kept finding then needs one tag and at least "
        "one cover record is required.",
    )
    apply.add_argument(
        "--reject-reason-out",
        default=None,
        help="Spec mode: where to write the reject text for `post --reject-justification-file`. "
        "A file left here by an earlier run is removed when there is no reject record.",
    )
    apply.add_argument(
        "--version",
        action="version",
        version=f"loadout-review {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )


def _refuse(message: str) -> int:
    print(f"loadout-review: {message}", file=sys.stderr)
    return EXIT_REFUSED


def _load_findings(path: str) -> tuple[Any, list[Any]]:
    """The findings document as read and the findings array inside it."""
    resolved = str(Path(path).expanduser().resolve())
    try:
        document = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ApplyError(f"cannot read the findings file {resolved!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ApplyError(f"the findings file {resolved!r} is not valid JSON: {exc}") from exc
    findings = document.get("findings") if isinstance(document, dict) else document
    if not isinstance(findings, list) or not all(isinstance(item, dict) for item in findings):
        raise ApplyError(
            f"the findings file {resolved!r} must be a JSON array of objects (or an object "
            "with a 'findings' array of objects)"
        )
    return document, findings


def _load_scanner_input(path: str, head: str | None) -> ScannerInput:
    resolved = str(Path(path).expanduser().resolve())
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApplyError(f"cannot read the scanner input {resolved!r}: {exc}") from exc
    # Without a head to hold it to, the file's own stamp is the head it is read at.
    stamped = data.get("head_sha") if isinstance(data, dict) else None
    reviewed = head or (stamped if isinstance(stamped, str) else "")
    try:
        return parse_scanner_input(data, reviewed_head=reviewed, source=f"scanner input {resolved!r}")
    except ScannerInputError as exc:
        raise ApplyError(str(exc)) from exc


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _entry(source: dict[str, Any], reason: str, where: str) -> dict[str, Any]:
    file_name, line = source.get("file"), source.get("line")
    rule_id, message = source.get("rule_id"), source.get("message")
    if not isinstance(file_name, str) or not file_name:
        raise ApplyError(f"{where}: the candidate has no string 'file'")
    if isinstance(line, bool) or not isinstance(line, int):
        raise ApplyError(f"{where}: the candidate has no integer 'line'")
    if not isinstance(rule_id, str) or not rule_id:
        raise ApplyError(f"{where}: the candidate has no string 'rule_id'")
    if not isinstance(message, str):
        raise ApplyError(f"{where}: the candidate has no string 'message'")
    return {
        "file": file_name,
        "line": line,
        "rule_id": rule_id,
        "message": _one_line(message),
        "reason": reason,
    }


def _hit_source(hit: ScannerHit) -> dict[str, Any]:
    # `post` matches a dropped scanner finding by the id form the finding carries.
    return {
        "file": hit.file,
        "line": hit.line,
        "rule_id": finding_rule_id(hit),
        "message": hit.message,
    }


def _added_findings(records: Records) -> list[dict[str, Any]]:
    return [
        {
            "file": add.file,
            "line": add.file_line,
            "rule_id": add.rule_id,
            "message": add.message,
            "facts": add.facts,
            KEY_REVIEWER_ADDED: True,
        }
        for add in records.adds
    ]


def _collapsed_listing(entries: Any) -> dict[str, set[str] | None]:
    return messages_by_id(entries, form=_one_line)


def _check_added(
    records: Records,
    added: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    hits: tuple[ScannerHit, ...],
) -> None:
    """Refuse an added finding a later step would remove or replace: `post` takes
    out every finding equal to a dropped or withheld candidate, and lets a scanner
    hit stand for its place. Two equal adds are merged into one."""
    scanner_places = {candidate_id(_hit_source(hit)) for hit in hits}
    listed = _collapsed_listing(removed)
    seen: dict[str, set[str]] = {}
    for add, finding in zip(records.adds, added):
        where = records.at(add.line)
        place = candidate_id(finding)
        if place in scanner_places:
            raise ApplyError(
                f"{where}: a scanner hit is already at {place}, and its finding would stand "
                "for this one; judge the hit itself"
            )
        if is_listed(finding, listed, form=_one_line):
            raise ApplyError(
                f"{where}: {place} with this message is dropped or withheld by this call, "
                "which would remove the added finding"
            )
        message = _one_line(finding["message"])
        if message in seen.setdefault(place, set()):
            raise ApplyError(f"{where}: {place} with this message is already added")
        seen[place].add(message)


def _check_removals(
    records: Records,
    findings: list[Any],
    hits: tuple[ScannerHit, ...],
    added: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The dropped entries and the withheld entries, each in record order. Raises
    ApplyError for an id that names nothing, or is dropped or withheld twice."""
    seen: dict[tuple[str, int], tuple[int, str]] = {}
    dropped: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    for record in sorted((*records.drops, *records.withholds), key=lambda item: item.line):
        where = records.at(record.line)
        kind, number = record.target
        label = _label(record.target)
        if kind == "added" and number > len(added):
            raise ApplyError(
                f"{where}: {label} names no added finding (the records add {len(added)})"
            )
        if kind == "finding" and number >= len(findings):
            raise ApplyError(
                f"{where}: {label} names no finding (the findings file holds {len(findings)})"
            )
        if kind == "hit" and number > len(hits):
            raise ApplyError(
                f"{where}: {label} names no scanner hit (the scanner input holds {len(hits)})"
            )
        if record.target in seen:
            line, done = seen[record.target]
            raise ApplyError(f"{where}: {label} is already {done} on {records.ref(line)}")
        hidden = isinstance(record, Withhold)
        seen[record.target] = (record.line, "withheld" if hidden else "dropped")
        if kind == "finding":
            source = findings[number]
        elif kind == "hit":
            source = _hit_source(hits[number - 1])
        else:
            source = added[number - 1]
        entry = _entry(source, record.reason, where)
        if not hidden:
            dropped.append(entry)
            continue
        # The whole candidate, message as it was: the caller's only full copy.
        full = {**source, "state": record.state, "reason": record.reason}
        if kind == "hit":
            full["scanner"] = hits[number - 1].scanner
        withheld.append(full)
    return dropped, withheld


def _label(target: tuple[str, int]) -> str:
    kind, number = target
    return f"{dict(finding='', hit='s', added='a')[kind]}{number}"


def _spec_outputs(
    records: Records, findings: list[Any], dropped_positions: set[int],
    withheld_positions: set[int], withheld_added: set[int],
) -> tuple[dict[tuple[str, int], str], list[dict[str, str]], str | None]:
    """The tag of each kept finding, the coverage in record order and the reject
    text. Raises ApplyError when a kept finding lacks its tag or is tagged twice,
    a tag names a dropped or missing finding, no cover record is given, or a
    criterion or the rejection is given twice."""
    tags: dict[tuple[str, int], str] = {}
    tag_lines: dict[tuple[str, int], int] = {}
    for item in records.tags:
        where = records.at(item.line)
        kind, number = item.target
        name = f"{kind if kind == 'added' else 'finding'} {_label(item.target)}"
        if kind == "added":
            if number > len(records.adds):
                raise ApplyError(f"{where}: tag {_label(item.target)} names no added finding")
            if number in withheld_added:
                raise ApplyError(f"{where}: {name} is withheld and cannot be tagged")
        else:
            if number >= len(findings):
                raise ApplyError(f"{where}: tag {number} names no finding")
            if number in dropped_positions:
                raise ApplyError(f"{where}: {name} is dropped and cannot be tagged")
            if number in withheld_positions:
                raise ApplyError(f"{where}: {name} is withheld and cannot be tagged")
        if item.target in tags:
            raise ApplyError(
                f"{where}: {name} is already tagged on {records.ref(tag_lines[item.target])}"
            )
        tags[item.target] = item.tag
        tag_lines[item.target] = item.line
    removed = dropped_positions | withheld_positions
    missing = [
        n for n in range(len(findings)) if n not in removed and ("finding", n) not in tags
    ]
    missing_added = [
        f"a{n}" for n in range(1, len(records.adds) + 1)
        if n not in withheld_added and ("added", n) not in tags
    ]
    if missing or missing_added:
        named = [f"kept finding(s) {missing}"] if missing else []
        if missing_added:
            named.append(f"added finding(s) {', '.join(missing_added)}")
        raise ApplyError(f"{records.label}: no tag record for {' and '.join(named)}")
    if not records.covers:
        raise ApplyError(f"{records.label}: spec mode needs at least one cover record")
    coverage: list[dict[str, str]] = []
    cover_lines: dict[str, int] = {}
    for cover in records.covers:
        if cover.criterion in cover_lines:
            raise ApplyError(
                f"{records.at(cover.line)}: criterion "
                f"{cover.criterion!r} is already covered on {records.ref(cover_lines[cover.criterion])}"
            )
        cover_lines[cover.criterion] = cover.line
        coverage.append({"criterion": cover.criterion, "status": cover.status})
    if len(records.rejects) > 1:
        raise ApplyError(
            f"{records.at(records.rejects[1].line)}: a second reject "
            f"record (the first is on {records.ref(records.rejects[0].line)})"
        )
    reject = records.rejects[0].text if records.rejects else None
    return tags, coverage, reject


def _write(path: str, write) -> None:
    target = Path(path).expanduser()
    try:
        write(target)
    except OSError as exc:
        raise ApplyError(f"cannot write {str(target.resolve())!r}: {exc}") from exc


def run_apply_drops(args: argparse.Namespace) -> int:
    spec_mode = args.coverage_out is not None
    if spec_mode != (args.reject_reason_out is not None):
        print(
            "loadout-review: --coverage-out and --reject-reason-out must be given together",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.records is not None and args.record:
        print("loadout-review: --records and --record cannot be given together", file=sys.stderr)
        return EXIT_USAGE
    try:
        document, findings = _load_findings(args.findings)
        records = parse_records(args.records) if args.records is not None else parse_arguments(args.record or [])
        head: str | None = None
        if args.manifest is not None:
            try:
                head = stage_manifest.read_manifest(args.manifest, require_own_directory=False).head_sha
            except stage_manifest.ManifestError as exc:
                raise ApplyError(str(exc)) from exc
        elif isinstance(document, dict) and isinstance(document.get("head_sha"), str):
            head = document["head_sha"] if FULL_SHA_RE.match(document["head_sha"]) else None
        scanner = _load_scanner_input(args.scanner_input, head) if args.scanner_input else None
        hits = scanner.hits if scanner is not None else ()
        if records.spec_records and not spec_mode:
            first = min(records.spec_records, key=lambda item: item.line)
            raise ApplyError(
                f"{records.at(first.line)}: a tag, cover or reject "
                "record needs --coverage-out and --reject-reason-out"
            )
        if records.withholds and args.withheld_out is None:
            raise ApplyError(
                f"{records.at(records.withholds[0].line)}: a withhold record needs "
                "--withheld-out, or the candidate would be lost"
            )
        if records.withholds and not isinstance(document, dict):
            raise ApplyError(
                f"{records.at(records.withholds[0].line)}: a withhold record needs a findings "
                "document (an object with a 'findings' array): a bare array cannot state how "
                "many candidates were withheld"
            )
        # A pass with no record is refused too: it would empty the withheld file.
        if isinstance(document, dict) and KEY_WITHHELD_DIGEST in document:
            given = (*records.drops, *records.withholds, *records.adds, *records.spec_records)
            at = f"{records.at(min(item.line for item in given))}: " if given else ""
            raise ApplyError(
                f"{at}the findings document already states withheld candidates; give every "
                "record at once, on the findings document `run` wrote"
            )
        added = _added_findings(records)
        dropped, withheld = _check_removals(records, findings, hits, added)
        dropped_positions = {n for kind, n in (d.target for d in records.drops) if kind == "finding"}
        withheld_positions = {
            n for kind, n in (w.target for w in records.withholds) if kind == "finding"
        }
        withheld_added = {n for kind, n in (w.target for w in records.withholds) if kind == "added"}
        # What this call takes out of the run's findings and hits; the withheld
        # entries are in the order of their records.
        removed = [*dropped, *(
            entry
            for entry, record in zip(withheld, sorted(records.withholds, key=lambda w: w.line))
            if record.target[0] != "added"
        )]
        _check_added(records, added, removed, hits)
        tags: dict[tuple[str, int], str] = {}
        coverage: list[dict[str, str]] = []
        reject: str | None = None
        if spec_mode:
            tags, coverage, reject = _spec_outputs(
                records, findings, dropped_positions, withheld_positions, withheld_added
            )
        read_at = head if args.manifest is not None else None
        if read_at is not None:
            dropped = [{**entry, "read_at": read_at} for entry in dropped]
            withheld = [{**entry, "read_at": read_at} for entry in withheld]
        kept = [
            {**item, "spec_tag": tags[("finding", n)]} if spec_mode else item
            for n, item in enumerate(findings)
            if n not in dropped_positions and n not in withheld_positions
        ]
        kept += [
            {**item, "spec_tag": tags[("added", n)]} if spec_mode else item
            for n, item in enumerate(added, start=1)
            if n not in withheld_added
        ]
        judged: Any = {**document, "findings": kept} if isinstance(document, dict) else kept
        # The bytes as written, which is what the judged findings state the digest of.
        withheld_raw = json.dumps(withheld, indent=2, sort_keys=True).encode("utf-8")
        if withheld:
            judged[KEY_WITHHELD_DIGEST] = digest_of(withheld_raw)
        if args.records_out is not None:
            private = {"mode": atomic_io.PRIVATE_FILE_MODE} if records.withholds else {}
            _write(
                args.records_out,
                lambda p: atomic_io.write_bytes_atomic(p, records.text.encode("utf-8"), **private),
            )
        # Before the judged findings, which no longer hold them.
        if args.withheld_out is not None:
            _write(
                args.withheld_out,
                lambda p: atomic_io.write_bytes_atomic(
                    p, withheld_raw, mode=atomic_io.PRIVATE_FILE_MODE
                ),
            )
        _write(args.judged_out, lambda p: atomic_io.write_json_atomic(p, judged))
        _write(args.dropped_out, lambda p: atomic_io.write_json_atomic(p, dropped))
        if spec_mode:
            _write(args.coverage_out, lambda p: atomic_io.write_json_atomic(p, coverage))
            if reject is not None:
                _write(
                    args.reject_reason_out,
                    lambda p: atomic_io.write_bytes_atomic(p, reject.encode("utf-8")),
                )
            else:
                _write(args.reject_reason_out, lambda p: p.unlink(missing_ok=True))
    except (ApplyError, RecordsError) as exc:
        return _refuse(str(exc))
    print(
        json.dumps(
            {
                "result": "written",
                "judged": str(Path(args.judged_out).expanduser().resolve()),
                "dropped": str(Path(args.dropped_out).expanduser().resolve()),
                "coverage": str(Path(args.coverage_out).expanduser().resolve()) if spec_mode else None,
                "reject_reason": str(Path(args.reject_reason_out).expanduser().resolve())
                if reject is not None
                else None,
                "drops": {
                    "findings": len(dropped_positions),
                    "hits": len(records.drops) - len(dropped_positions),
                },
                "withheld_counts": counts_of(withheld),
                "withheld": withheld,
                "added": [
                    {"id": f"a{n}", **item, **({"withheld": True} if n in withheld_added else {})}
                    for n, item in enumerate(added, start=1)
                ],
                "read_at": read_at,
                "hits": [
                    {
                        "id": f"s{number}",
                        "scanner": hit.scanner,
                        "file": hit.file,
                        "line": hit.line,
                        "rule_id": hit.rule_id,
                    }
                    for number, hit in enumerate(hits, start=1)
                ],
            }
        )
    )
    return EXIT_OK


__all__ = ["EXIT_OK", "EXIT_REFUSED", "EXIT_USAGE", "add_apply_drops_parser", "run_apply_drops"]
