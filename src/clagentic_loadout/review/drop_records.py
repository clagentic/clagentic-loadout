"""review.drop_records — the records `apply-drops` reads, from a file or inline.

A UTF-8 text file, one record per line, blank lines ignored; the inline form is one
record per ``--record`` argument, parsed by the same code::

    drop <id> <reason>
    withhold <id> <dropped|open> <reason>
    tag <n> <in-spec|out-of-spec|fix-caused>
    cover <criterion-id> <met|unmet>
    reject <text>
    add <file>:<line> <rule_id> <facts> <message>

Only the fixed leading fields are split off; everything after them is kept as a
string, byte for byte, and never reaches a shell, eval or template. ``id`` is a
finding's zero-based position in the findings array, or ``sN``, the 1-based number
of a scanner hit; `withhold` takes the same ids as `drop`.

`add` states a finding the run did not raise. Its place is split at the last
colon, so a path may hold one; a path that holds whitespace cannot be named.
``<facts>`` is one word without whitespace, ``name=value`` pairs joined by commas,
with the names and values of review.facts and an optional ``cwe``. The added
findings are ``a1``, ``a2``, ... in record order; `tag` and `withhold ... open`
take those ids.

This module parses and checks the shape of each record; whether an id names
something is the caller's check, against the findings, the hits and the added
records.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from clagentic_loadout.merge.fence_state import (
    COVERAGE_STATUSES,
    SPEC_TAGS,
    WITHHELD_DROPPED,
    WITHHELD_STATES,
)
from clagentic_loadout.review.docs_only_review import DocsOnlyError, check_reason
from clagentic_loadout.review.facts import CWE_PATTERN, IMPACT_DIMENSIONS, STATED_FACTS

_RECORD_RE = re.compile(r"\A(\S+)(?:[ \t]+(.*))?\Z")
_FINDING_ID_RE = re.compile(r"\A[0-9]{1,9}\Z")
_HIT_ID_RE = re.compile(r"\As([1-9][0-9]{0,8})\Z")
_ADDED_ID_RE = re.compile(r"\Aa([1-9][0-9]{0,8})\Z")
_LINE_RE = re.compile(r"\A[0-9]{1,9}\Z")
_KEYWORDS = ("drop", "tag", "cover", "reject", "withhold", "add")
_CWE_KEY = "cwe"
#: A finding's category has no `unknown` value, so it is always stated.
_REQUIRED_FACT = "category"
_NOT_STATED = "unknown"


class RecordsError(ValueError):
    """The records file cannot be used; the message names the path and line."""


@dataclass(frozen=True)
class Drop:
    line: int
    #: ``("finding", position)`` or ``("hit", number)``.
    target: tuple[str, int]
    reason: str


@dataclass(frozen=True)
class Withhold:
    line: int
    target: tuple[str, int]
    #: One of merge.fence_state.WITHHELD_STATES.
    state: str
    reason: str


@dataclass(frozen=True)
class Tag:
    line: int
    #: ``("finding", position)`` or ``("added", number)``.
    target: tuple[str, int]
    tag: str


@dataclass(frozen=True)
class Add:
    line: int
    file: str
    file_line: int
    rule_id: str
    #: In the shape a finding carries them; what was not stated is ``unknown``.
    facts: dict[str, Any]
    message: str


@dataclass(frozen=True)
class Cover:
    line: int
    criterion: str
    status: str


@dataclass(frozen=True)
class Reject:
    line: int
    text: str


@dataclass(frozen=True)
class Records:
    path: str
    drops: tuple[Drop, ...]
    tags: tuple[Tag, ...]
    covers: tuple[Cover, ...]
    rejects: tuple[Reject, ...]
    #: What the records were read from, for a message about all of them.
    label: str = ""
    #: ``line`` for the file form, ``argument`` for the inline form.
    unit: str = "line"
    #: The records as text: the file's own text, or the inline records one per line.
    text: str = ""
    withholds: tuple[Withhold, ...] = ()
    #: In record order: the first is ``a1``.
    adds: tuple[Add, ...] = ()

    def ref(self, number: int) -> str:
        """Record *number* as a short reference inside a longer message."""
        return f"{self.unit} {number}"

    def at(self, number: int) -> str:
        """Where record *number* came from, for a message."""
        if self.unit == "argument":
            return f"--record argument {number}"
        return f"{self.label}, line {number}"

    @property
    def spec_records(self) -> tuple[Tag | Cover | Reject, ...]:
        return (*self.tags, *self.covers, *self.rejects)


def _target(token: str, where: str) -> tuple[str, int]:
    if _FINDING_ID_RE.match(token):
        return ("finding", int(token))
    hit = _HIT_ID_RE.match(token)
    if hit:
        return ("hit", int(hit.group(1)))
    added = _ADDED_ID_RE.match(token)
    if added:
        return ("added", int(added.group(1)))
    raise RecordsError(
        f"{where}: {token!r} is not a finding position (0, 1, ...), a scanner hit number "
        "(s1, s2, ...) or an added finding (a1, a2, ...)"
    )


def facts_form() -> str:
    """The names and values ``<facts>`` takes, for help and refusal texts."""
    stated = "; ".join(f"{name}={'|'.join(values)}" for name, values in STATED_FACTS.items())
    return f"{stated}; {_CWE_KEY}=CWE-<number> (optional)"


def _facts(token: str, where: str) -> dict[str, Any]:
    stated: dict[str, str] = {}
    for pair in token.split(","):
        key, separator, value = pair.partition("=")
        allowed = STATED_FACTS.get(key)
        if not separator or (allowed is None and key != _CWE_KEY):
            names = [*STATED_FACTS, _CWE_KEY]
            raise RecordsError(
                f"{where}: add has no fact {pair!r}; a fact is name=value with a name from {names}"
            )
        if key in stated:
            raise RecordsError(f"{where}: add states the fact {key!r} twice")
        if allowed is not None and value not in allowed:
            raise RecordsError(f"{where}: {key} must be one of {list(allowed)}, got {value!r}")
        if key == _CWE_KEY and not re.match(CWE_PATTERN, value):
            raise RecordsError(f"{where}: {_CWE_KEY} must look like CWE-79, got {value!r}")
        stated[key] = value
    if _REQUIRED_FACT not in stated:
        raise RecordsError(
            f"{where}: add needs {_REQUIRED_FACT}, one of {list(STATED_FACTS[_REQUIRED_FACT])}"
        )
    # What is left out is stated as unknown, which is scored as the worst case. An
    # absent fact would make the verdict DEGRADED instead.
    complete = {name: stated.get(name, _NOT_STATED) for name in STATED_FACTS}
    impact = {dimension: complete.pop(dimension) for dimension in IMPACT_DIMENSIONS}
    extra = {_CWE_KEY: stated[_CWE_KEY]} if _CWE_KEY in stated else {}
    return {**complete, "impact": impact, **extra}


def _add(rest: str, number: int, where: str) -> Add:
    fields: list[str] = []
    remaining = rest
    for _ in range(3):
        match = _RECORD_RE.match(remaining)
        fields.append(match.group(1) if match else "")
        remaining = (match.group(2) or "") if match else ""
    place, rule_id, facts = fields
    file_name, _, at_line = place.rpartition(":")
    if not file_name or not _LINE_RE.match(at_line) or int(at_line) < 1:
        raise RecordsError(
            f"{where}: add needs <file>:<line> with a line of 1 or more, got {place!r}"
        )
    if not rule_id or not facts or not remaining.strip():
        raise RecordsError(
            f"{where}: add is `add <file>:<line> <rule_id> <facts> <message>`, and a rule id, "
            "facts and a message that is not blank follow the place"
        )
    return Add(number, file_name, int(at_line), rule_id, _facts(facts, where), remaining)


def parse_records(path: str) -> Records:
    """Read and parse the records file at *path*. Raises RecordsError naming the
    resolved path, and the line number for a bad record."""
    resolved = str(Path(path).expanduser().resolve())
    try:
        raw_bytes = Path(path).expanduser().read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordsError(f"cannot read the records file {resolved!r}: {exc}") from exc
    # Text mode read translated every line ending to a newline; keep that for the
    # parse, and keep the file's own text for --records-out.
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return _parse(
        list(enumerate(lines, start=1)),
        path=resolved,
        label=f"records file {resolved!r}",
        unit="line",
        text=text,
    )


def parse_arguments(values: list[str]) -> Records:
    """Parse inline records, one per ``--record`` argument, with the file form's
    grammar. Raises RecordsError naming the argument number for a bad record or a
    value that holds a newline or a carriage return."""
    for number, value in enumerate(values, start=1):
        if "\n" in value or "\r" in value:
            raise RecordsError(
                f"--record argument {number} holds a newline or carriage return; "
                "a record is one line, so give each record as its own --record"
            )
    records = _parse(
        list(enumerate(values, start=1)),
        path="",
        label="the --record arguments",
        unit="argument",
        text="",
    )
    kept = [value for value in values if value.strip()]
    text = "".join(f"{value}\n" for value in kept)
    return replace(records, text=text)


def _parse(
    items: list[tuple[int, str]], *, path: str, label: str, unit: str, text: str
) -> Records:
    drops: list[Drop] = []
    tags: list[Tag] = []
    covers: list[Cover] = []
    rejects: list[Reject] = []
    withholds: list[Withhold] = []
    adds: list[Add] = []
    for number, raw in items:
        line = raw[:-1] if raw.endswith("\r") else raw
        if not line.strip():
            continue
        where = f"records file {path!r}, line {number}" if unit == "line" else f"--record argument {number}"
        match = _RECORD_RE.match(line)
        keyword = match.group(1) if match else line.split(None, 1)[0]
        if match is None or keyword not in _KEYWORDS:
            raise RecordsError(f"{where}: unknown record {keyword!r}; expected one of {list(_KEYWORDS)}")
        rest = match.group(2) or ""
        if keyword == "reject":
            if not rest.strip():
                raise RecordsError(f"{where}: reject needs a text")
            try:
                check_reason(rest)
            except DocsOnlyError as exc:
                raise RecordsError(f"{where}: {exc}") from exc
            rejects.append(Reject(number, rest))
            continue
        if keyword == "add":
            adds.append(_add(rest, number, where))
            continue
        fields = _RECORD_RE.match(rest)
        if fields is None:
            raise RecordsError(f"{where}: {keyword} needs an id and a value")
        first, value = fields.group(1), fields.group(2) or ""
        if keyword == "drop":
            if not value.strip():
                raise RecordsError(f"{where}: drop {first} needs a reason")
            target = _target(first, where)
            if target[0] == "added":
                raise RecordsError(
                    f"{where}: drop {first} means leaving the finding out; remove its add record"
                )
            drops.append(Drop(number, target, value))
        elif keyword == "withhold":
            parts = _RECORD_RE.match(value)
            state = parts.group(1) if parts else ""
            reason = (parts.group(2) or "") if parts else ""
            if state not in WITHHELD_STATES:
                raise RecordsError(
                    f"{where}: withhold {first} needs one of {list(WITHHELD_STATES)} before "
                    f"its reason, got {state!r}"
                )
            if not reason.strip():
                raise RecordsError(f"{where}: withhold {first} {state} needs a reason")
            target = _target(first, where)
            if target[0] == "added" and state == WITHHELD_DROPPED:
                raise RecordsError(
                    f"{where}: withhold {first} {state} means leaving the finding out; remove "
                    "its add record"
                )
            withholds.append(Withhold(number, target, state, reason))
        elif keyword == "tag":
            if not (_FINDING_ID_RE.match(first) or _ADDED_ID_RE.match(first)):
                raise RecordsError(
                    f"{where}: {first!r} is not a finding position (0, 1, ...) or an added "
                    "finding (a1, a2, ...)"
                )
            if value not in SPEC_TAGS:
                raise RecordsError(f"{where}: tag must be one of {list(SPEC_TAGS)}, got {value!r}")
            tags.append(Tag(number, _target(first, where), value))
        else:
            if value not in COVERAGE_STATUSES:
                raise RecordsError(
                    f"{where}: cover status must be one of {list(COVERAGE_STATUSES)}, got {value!r}"
                )
            covers.append(Cover(number, first, value))
    return Records(
        path, tuple(drops), tuple(tags), tuple(covers), tuple(rejects), label, unit, text,
        tuple(withholds), tuple(adds),
    )


__all__ = [
    "Add",
    "Cover",
    "Drop",
    "Records",
    "RecordsError",
    "Reject",
    "Tag",
    "Withhold",
    "facts_form",
    "parse_arguments",
    "parse_records",
]
