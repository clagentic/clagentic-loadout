"""spec.model — the standard spec: its shape, its canonical form and its hash.

A spec is a JSON document the published contract ``schemas/spec.schema.json``
describes. It exists in two forms:

  draft   what `spec new` writes and an author edits: every field of the sealed
          form except ``head_sha`` and ``sealed_at``. A draft is an ordinary
          file; nothing about it is protected.
  sealed  the draft plus the commit it was sealed at and the time. Its
          serialization is canonical (keys sorted, no insignificant whitespace,
          ASCII), and its name is the sha256 of exactly those bytes, so the name
          proves the content: a reader that recomputes the hash and finds a
          different one knows the file is not what was sealed.

The role is an opaque key. This module records the string and checks its shape;
it knows no role, and no section depends on which role authored the spec.

Sections with no source in play are present and empty in a new draft, each
carrying a ``source`` of null and a note saying so. The sections the repo profile
can fill (class rules, the declared test commands) are filled by `apply_brief`,
the profile completeness items by `apply_completeness`, the group rules by
`apply_group_rules`, and the consumers, when the consumer map is available and
the paths or elements under change are named, by `apply_consumers`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clagentic_loadout.envelope import validate_against_schema

SCHEMA_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "spec.schema.json"

#: The same grammar every other role key in this package is held to.
ROLE_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")
HASH_RE = re.compile(r"\A[0-9a-f]{64}\Z")

SOURCE_PROFILE = "profile"
NO_DECLARED_TESTS_NOTE = "the repo profile declares no test commands"
NO_SOURCE_NOTE = "no source yet"

#: Fields only a seal sets. A draft that already has one is a sealed spec being
#: sealed again in place, which is refused.
SEAL_KEYS = ("head_sha", "sealed_at")


class SpecFormatError(ValueError):
    """A spec, or a value meant for one, does not satisfy the published schema;
    the message names the field and what it held."""


class AlreadySealedError(SpecFormatError):
    """The document given to be sealed is already a sealed spec."""


@dataclass(frozen=True)
class SealedSpec:
    """A sealed spec: the document, its canonical bytes, and their hash."""

    doc: dict[str, Any]
    data: bytes
    spec_hash: str


def canonical_bytes(doc: dict[str, Any]) -> bytes:
    """The canonical serialization of *doc*: the bytes that are hashed, stored
    and copied into a pull request body."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_spec_hash(value: object) -> bool:
    return isinstance(value, str) and HASH_RE.match(value) is not None


def _empty_section(items_key: str = "items") -> dict[str, Any]:
    return {"source": None, "note": NO_SOURCE_NOTE, items_key: []}


def new_draft(role: str) -> dict[str, Any]:
    """An empty draft for *role*. Raises SpecFormatError when *role* is not a
    well-formed role key."""
    if not isinstance(role, str) or ROLE_RE.match(role) is None:
        raise SpecFormatError(
            f"role {role!r} is not a role key (letters, digits, '-' and '_', at most 64 "
            "characters, starting with a letter or digit)"
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "role": role,
        "supersedes": None,
        "goal": "",
        "scope": {"in": [], "out": []},
        "acceptance_criteria": [],
        "class_rules": {"source": None, "note": None, "class": None, "rules": {}, "paths": []},
        "group_rules": _empty_section(),
        "consumers": _empty_section(),
        "test_plan": {"source": None, "note": None, "declared": None, "plan": []},
        "verification_evidence_owed": [],
        "rulings_already_made": [],
        "profile_completeness": _empty_section(),
        "docs_only_justification": None,
        "remedy": _empty_section(),
        "guidance": {"source": None, "note": NO_SOURCE_NOTE, "tests": "", "classes": ""},
    }


def remedy_entry(
    *,
    finding_id: str,
    rule: str,
    file: str,
    line: int,
    fingerprint: str | None,
    comment_id: str,
    defect_class: str | None,
    class_fix: str | None,
) -> dict[str, Any]:
    """One remedy entry: the finding as a review record holds it, the reviewer's
    class statements kept apart as reviewer text, and no decision and no sites."""
    return {
        "id": finding_id,
        "rule": rule,
        "file": file,
        "line": line,
        "fingerprint": fingerprint,
        "comment_id": comment_id,
        "reviewer_text": {"defect_class": defect_class, "class_fix": class_fix},
        "decision": None,
        "sites": [],
    }


def apply_remedy(
    draft: dict[str, Any],
    entries: Sequence[dict[str, Any]],
    *,
    source: str | None,
    note: str,
) -> dict[str, Any]:
    """*draft* with its remedy section set to *entries* (see remedy_entry), from
    *source*. Whatever the draft held is replaced: each round's entries come from
    that round's reviews. With no entries *note* says why the section is empty."""
    out = copy.deepcopy(draft)
    out["remedy"] = {
        "source": source,
        "note": None if entries else note,
        "items": [copy.deepcopy(entry) for entry in entries],
    }
    return out


def apply_guidance(draft: dict[str, Any], guidance: dict[str, str], *, source: str) -> dict[str, Any]:
    """*draft* with its guidance section set to *guidance* (``tests`` and
    ``classes`` text), from *source*."""
    out = copy.deepcopy(draft)
    out["guidance"] = {
        "source": source,
        "note": None,
        "tests": guidance["tests"],
        "classes": guidance["classes"],
    }
    return out


def undecided_remedy(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The remedy entries of *doc* that carry no decision. A spec with no remedy
    section (sealed before it existed) has none."""
    remedy = doc.get("remedy") or {}
    return [entry for entry in remedy.get("items", []) if entry.get("decision") is None]


def apply_brief(
    draft: dict[str, Any], brief: dict[str, Any] | None, *, absent_note: str
) -> dict[str, Any]:
    """*draft* with its verb-sourced sections (class rules, declared test
    commands) set from *brief*, the repo profile's brief (see
    review.profile_brief). With no brief (the repository has no profile) both are
    left empty and say why with *absent_note*. Authored content, including the
    author's test plan, is kept."""
    out = copy.deepcopy(draft)
    plan = out["test_plan"]["plan"]
    if brief is None:
        out["class_rules"] = {
            "source": None, "note": absent_note, "class": None, "rules": {}, "paths": [],
        }
        out["test_plan"] = {
            "source": None, "note": absent_note, "declared": None, "plan": plan,
        }
        return out
    out["class_rules"] = {
        "source": SOURCE_PROFILE,
        "note": None,
        "class": brief["class"],
        "rules": brief["class_rules"],
        "paths": brief["paths"],
    }
    declared = brief["tests"]
    out["test_plan"] = {
        "source": SOURCE_PROFILE if declared else None,
        "note": None if declared else NO_DECLARED_TESTS_NOTE,
        "declared": declared,
        "plan": plan,
    }
    return out


def apply_completeness(draft: dict[str, Any], items: Sequence[str]) -> dict[str, Any]:
    """*draft* with its profile completeness section set to *items* (one line
    per thing the repo profile is missing, from review.profile_posture), read
    for reporting only. An empty list says the profile is complete."""
    out = copy.deepcopy(draft)
    out["profile_completeness"] = {
        "source": SOURCE_PROFILE,
        "note": None if items else "the repo profile is complete",
        "items": list(items),
    }
    return out


def apply_group_rules(
    draft: dict[str, Any], items: Sequence[str], *, source: str | None, note: str | None
) -> dict[str, Any]:
    """*draft* with its group rules section set to *items* (one string per
    applying rule, see rules.applying.format_rule_item) from *source*. With no
    items the section is empty and *note* says why."""
    out = copy.deepcopy(draft)
    out["group_rules"] = {
        "source": source,
        "note": None if items else (note or NO_SOURCE_NOTE),
        "items": list(items),
    }
    return out


def apply_consumers(
    draft: dict[str, Any],
    items: Sequence[dict[str, str]],
    *,
    source: str | None,
    note: str | None,
) -> dict[str, Any]:
    """*draft* with *items* (consumer and disposition pairs, see
    interface.notice.draft_items) added to its consumers section, from *source*.
    Items the draft already holds are kept as authored, and an item for a
    consumer the draft already lists is not added again. With nothing in the
    section afterwards, *note* says why. With no *source* (the map was
    unavailable) the section is left as it is: held items keep their source and
    *note* is kept to say why nothing was filled."""
    out = copy.deepcopy(draft)
    held = list(out["consumers"].get("items") or [])
    listed = {item["consumer"] for item in held}
    merged = held + [dict(item) for item in items if item["consumer"] not in listed]
    unavailable = source is None
    out["consumers"] = {
        "source": out["consumers"].get("source") if unavailable else source,
        "note": (note or NO_SOURCE_NOTE) if unavailable or not merged else None,
        "items": merged,
    }
    return out


def apply_impact(draft: dict[str, Any], impact: dict[str, Any]) -> dict[str, Any]:
    """*draft* with its impact section set to *impact* (see spec.impact), placed
    right after the consumers section. Whatever the draft held is replaced: the
    section describes the head it was computed at."""
    out: dict[str, Any] = {}
    for key, value in draft.items():
        if key == "impact":
            continue
        out[key] = copy.deepcopy(value)
        if key == "consumers":
            out["impact"] = copy.deepcopy(impact)
    out.setdefault("impact", copy.deepcopy(impact))
    return out


def apply_call_sites(draft: dict[str, Any], call_sites: dict[str, Any]) -> dict[str, Any]:
    """*draft* with its call-sites section set to *call_sites* (see
    spec.call_sites), placed right after the impact section, or after the
    consumers section when there is none. Whatever the draft held is replaced: the
    section describes the head it was computed at."""
    out: dict[str, Any] = {}
    anchor = "impact" if "impact" in draft else "consumers"
    for key, value in draft.items():
        if key == "call_sites":
            continue
        out[key] = copy.deepcopy(value)
        if key == anchor:
            out["call_sites"] = copy.deepcopy(call_sites)
    out.setdefault("call_sites", copy.deepcopy(call_sites))
    return out


def apply_removal_ledger(
    draft: dict[str, Any], report: dict[str, Any], *, source: str | None
) -> dict[str, Any]:
    """*draft* with its removal ledger section set from *report* (see
    spec.removals), placed after the call-sites section, or after the impact or
    consumers section, whichever exists last. Each removed item is a line with a
    null disposition, unless the draft already holds a line for the same item and
    kind, which keeps its disposition. A held line the report no longer computes is
    kept as authored, after the computed ones."""
    out: dict[str, Any] = {}
    held = list((draft.get("removal_ledger") or {}).get("items") or [])
    held_by_key = {(line["item"], line["kind"]): line for line in held}
    computed = {(entry["item"], entry["kind"]) for entry in report["items"]}
    lines: list[dict[str, Any]] = []
    for key in dict.fromkeys((entry["item"], entry["kind"]) for entry in report["items"]):
        prior = held_by_key.get(key)
        lines.append(
            {"item": key[0], "kind": key[1], "disposition": copy.deepcopy(prior["disposition"]) if prior else None}
        )
    lines.extend(copy.deepcopy(line) for line in held if (line["item"], line["kind"]) not in computed)
    computed_ok = report["status"] == "computed"
    skipped = report.get("not_computed") or []
    if not computed_ok:
        note: str | None = report["note"]
    elif skipped:
        shown = "; ".join(f"{entry['path']}: {entry['reason']}" for entry in skipped[:5])
        more = f" (and {len(skipped) - 5} more)" if len(skipped) > 5 else ""
        note = f"{len(skipped)} path(s) not computed: {shown}{more}"
    else:
        note = None if lines else "nothing removed between the two revisions"
    section = {
        "source": source if computed_ok else None,
        "note": note,
        "base_sha": report["base_sha"] or None,
        "head_sha": report["head_sha"] or None,
        "items": lines,
    }
    anchor = next((k for k in ("call_sites", "impact", "consumers") if k in draft), None)
    for key, value in draft.items():
        if key == "removal_ledger":
            continue
        out[key] = copy.deepcopy(value)
        if key == anchor:
            out["removal_ledger"] = copy.deepcopy(section)
    out.setdefault("removal_ledger", copy.deepcopy(section))
    return out


def undisposed_removals(doc: dict[str, Any]) -> list[dict[str, str]]:
    """The ledger lines of *doc* whose disposition is still null, each as its item
    and kind. A spec with no ledger (sealed before it existed) has none."""
    section = doc.get("removal_ledger") or {}
    return [
        {"item": line["item"], "kind": line["kind"]}
        for line in section.get("items", [])
        if line.get("disposition") is None
    ]


def undisposed_call_sites(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The call sites of *doc* whose disposition is still null, each as its
    symbol, file and line. A spec with no call-sites section (sealed before it
    existed) has none."""
    section = doc.get("call_sites") or {}
    return [
        {"symbol": item["symbol"], "file": site["file"], "line": site["line"]}
        for item in section.get("items", [])
        for site in item.get("sites", [])
        if site.get("disposition") is None
    ]


def draft_from_sealed(sealed: dict[str, Any], sealed_hash: str) -> dict[str, Any]:
    """A draft that starts from the sealed spec *sealed* (whose hash is
    *sealed_hash*) and names it in ``supersedes``. The only way to change a
    sealed spec is to edit a draft made this way and seal it."""
    draft = {k: copy.deepcopy(v) for k, v in sealed.items() if k not in SEAL_KEYS}
    draft["supersedes"] = sealed_hash
    return draft


def validate_sealed_doc(doc: object) -> dict[str, Any]:
    """*doc* if it satisfies the published schema and its acceptance criterion
    ids are unique. Raises SpecFormatError naming each problem."""
    if not isinstance(doc, dict):
        raise SpecFormatError(f"a spec must be a JSON object, got {type(doc).__name__}")
    errors = validate_against_schema(doc, SCHEMA_PATH)
    if errors:
        raise SpecFormatError("; ".join(errors))
    seen: set[str] = set()
    for criterion in doc["acceptance_criteria"]:
        if criterion["id"] in seen:
            raise SpecFormatError(
                f"acceptance_criteria: id {criterion['id']!r} is used more than once"
            )
        seen.add(criterion["id"])
    return doc


def seal(draft: object, *, head_sha: str, sealed_at: str) -> SealedSpec:
    """Seal *draft* at *head_sha* and *sealed_at*. Raises AlreadySealedError when
    *draft* already carries a seal, and SpecFormatError when the result does not
    satisfy the schema (an empty goal, no acceptance criterion, a malformed
    field)."""
    if not isinstance(draft, dict):
        raise SpecFormatError(f"a spec must be a JSON object, got {type(draft).__name__}")
    already = [key for key in SEAL_KEYS if key in draft]
    if already:
        raise AlreadySealedError(
            f"the document already carries {already}: it is a sealed spec, and a sealed spec is "
            "never sealed again in place. Make a draft that supersedes it with "
            "`spec new --supersedes <hash>`, edit the draft, and seal that"
        )
    doc = validate_sealed_doc({**draft, "head_sha": head_sha, "sealed_at": sealed_at})
    data = canonical_bytes(doc)
    return SealedSpec(doc=doc, data=data, spec_hash=hash_bytes(data))


def parse_sealed(data: bytes, expected_hash: str) -> dict[str, Any]:
    """The sealed spec *data* holds, given that its name says it hashes to
    *expected_hash*. Raises SpecFormatError when the bytes do not hash to that
    name, are not a valid spec, or are not in canonical form."""
    actual = hash_bytes(data)
    if actual != expected_hash:
        raise SpecFormatError(
            f"the content hashes to {actual}, not to the name {expected_hash} it is stored under"
        )
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SpecFormatError(f"the content is not JSON: {exc}") from exc
    validate_sealed_doc(doc)
    if canonical_bytes(doc) != data:
        raise SpecFormatError("the content is not in canonical form")
    return doc


__all__ = [
    "HASH_RE",
    "NO_SOURCE_NOTE",
    "ROLE_RE",
    "SCHEMA_PATH",
    "SCHEMA_VERSION",
    "SEAL_KEYS",
    "SOURCE_PROFILE",
    "AlreadySealedError",
    "SealedSpec",
    "SpecFormatError",
    "apply_brief",
    "apply_call_sites",
    "apply_completeness",
    "apply_consumers",
    "apply_group_rules",
    "apply_guidance",
    "apply_impact",
    "apply_remedy",
    "apply_removal_ledger",
    "canonical_bytes",
    "draft_from_sealed",
    "hash_bytes",
    "is_spec_hash",
    "new_draft",
    "parse_sealed",
    "remedy_entry",
    "seal",
    "undecided_remedy",
    "undisposed_call_sites",
    "undisposed_removals",
    "validate_sealed_doc",
]
