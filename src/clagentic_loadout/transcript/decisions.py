"""transcript.decisions -- permission decisions recorded in a session transcript.

A transcript is a JSONL file, one record per line. A decision is the
``permissionDecision`` object (``decision``, ``source``, ``reasonType``, and
optionally ``ruleSource``) on a tool-result record: ``type`` is ``user`` and
``message.content[]`` holds a ``tool_result`` block with a ``tool_use_id``. The tool
name and its full input come from the ``tool_use`` block (``id``, ``name``,
``input``) of the assistant record that issued the call.

Subagent transcripts sit at ``<transcript dir>/<session id>/subagents/agent-<id>.jsonl``
where ``<session id>`` is the transcript file's stem. Every record in them carries
``agentId``, which attributes the decision; the transcript given on the command
line is the main session.

Each decision is put in one class by CLASSIFICATION, a table over the raw
``decision``, ``source`` and ``reasonType`` values. A combination no row matches, or
that rows of two classes match, is ``unclassified``: it is counted and listed with
its raw values, never guessed. A newly recorded value is added as one row. Reading never
writes, and nothing here refuses on a count.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAIN_AGENT = "main"
RULE_OR_CONFIG = "rule-or-config"
PERSON_ASKED = "person-asked"
UNCLASSIFIED = "unclassified"
CLASSES = (PERSON_ASKED, UNCLASSIFIED, RULE_OR_CONFIG)

class _Absent:
    """Marks a row value that matches only a missing or null field, unlike None,
    which matches any value."""

    def __repr__(self) -> str:
        return "ABSENT"


ABSENT = _Absent()


@dataclass(frozen=True)
class _AnyBut:
    """Marks a row value that matches every reasonType (missing or null included)
    except *value*."""

    value: str

    def __repr__(self) -> str:
        return f"ANY_BUT({self.value!r})"


NOT_RULE = _AnyBut("rule")

#: (class, decision, source, reasonType); None matches any value, ABSENT matches only a
#: missing or null reasonType, NOT_RULE matches every reasonType but "rule". A decision
#: is in the one class its matching rows name; rows of two classes are a conflict.
#: A saved allow rule (reasonType "rule") matches with no person asked even when its
#: source reads user_permanent or user_temporary: the card was the earlier answer that
#: saved the rule. Every other user-sourced decision (user_temporary, user_permanent,
#: user_reject) is a card a person answered or that timed out. The person-asked rows for
#: user_temporary and user_permanent therefore use NOT_RULE, so (user_permanent, rule)
#: is matched by the rule row alone and never by two classes. user_reject keeps its
#: wildcard rows, so user_reject with reasonType rule stays a two-class conflict.
#: The accept rows for source config and for source hook name each
#: recorded combination: an allow decided by configuration the operator approved (the
#: sandbox auto-allow or the permission mode; a configured hook), with no person asked.
#: The reject row for source hook is the same basis: a configured hook's denial asks
#: no person; the verb still prints source and reasonType in its combination output.
#: The reject row for source config with reasonType mode is the same basis: the
#: configured permission mode (don't-ask) refused an uncovered call, no person was asked.
#: It stays a denial under denials.by_source.config; only its class is set here.
CLASSIFICATION: tuple[tuple[str, str | None, str | None, str | _Absent | _AnyBut | None], ...] = (
    (RULE_OR_CONFIG, None, None, "rule"),
    (RULE_OR_CONFIG, None, "config", "subcommandResults"),
    (RULE_OR_CONFIG, "accept", "config", "other"),
    (RULE_OR_CONFIG, "accept", "config", "mode"),
    (RULE_OR_CONFIG, "accept", "config", ABSENT),
    (RULE_OR_CONFIG, "accept", "hook", "hook"),
    (RULE_OR_CONFIG, "reject", "hook", "hook"),
    (RULE_OR_CONFIG, "reject", "config", "mode"),
    (PERSON_ASKED, None, "user_reject", None),
    (PERSON_ASKED, "user_reject", None, None),
    (PERSON_ASKED, None, "user_temporary", NOT_RULE),
    (PERSON_ASKED, None, "user_permanent", NOT_RULE),
)


def _reason_matches(want: str | _Absent | _AnyBut | None, reason_type: str | None) -> bool:
    if want is None:
        return True
    if isinstance(want, _AnyBut):
        return reason_type != want.value
    if isinstance(want, _Absent):
        return reason_type is None
    return want == reason_type


def classify(decision: str | None, source: str | None, reason_type: str | None) -> str:
    matched = {
        cls
        for cls, want_decision, want_source, want_reason in CLASSIFICATION
        if want_decision in (None, decision)
        and want_source in (None, source)
        and _reason_matches(want_reason, reason_type)
    }
    # Rows of two classes matching is a combination never recorded: the evidence
    # cannot settle it, so it is shown with its raw values rather than guessed.
    return matched.pop() if len(matched) == 1 else UNCLASSIFIED


SUBAGENT_DIR = "subagents"
SUBAGENT_SUFFIX = ".jsonl"
SUBAGENT_FILE_PREFIX = "agent-"


@dataclass(frozen=True)
class Decision:
    agent: str
    tool: str | None
    input: Any
    decision: str | None
    source: str | None
    reason_type: str | None
    rule_source: str | None
    timestamp: str | None

    @property
    def cls(self) -> str:
        return classify(self.decision, self.source, self.reason_type)

    def to_json_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "class": self.cls,
            "agent": self.agent,
            "tool": self.tool,
            "input": self.input,
            "decision": self.decision,
            "source": self.source,
            "reasonType": self.reason_type,
            "timestamp": self.timestamp,
        }
        if self.rule_source is not None:
            out["ruleSource"] = self.rule_source
        return out


#: Said in the text and JSON output and in the docs: a sandbox network-access prompt and
#: its answer leave no structured record, so prompts cannot be counted from a transcript.
NETWORK_PROMPTS_STATEMENT = "not countable from a transcript"
NETWORK_PROMPTS_TEXT_LINE = (
    "network prompts: not countable from a transcript (an allowed prompt leaves no record; "
    "a denied one leaves one line per connection, not per prompt)"
)

_VIOLATIONS_OPEN = "<sandbox_violations>"
_VIOLATIONS_CLOSE = "</sandbox_violations>"
_NETWORK_DENIAL = re.compile(r"deny network-outbound (?P<host>.+):(?P<port>\d+) \((?P<reason>.*)\)")


@dataclass(frozen=True)
class NetworkDenial:
    """One ``deny network-outbound <host>:<port> (<reason>)`` line of a sandbox
    violations block in a Bash tool result. Per connection, not per prompt."""

    agent: str
    tool_use_id: str | None
    host: str
    port: str
    reason: str
    timestamp: str | None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "tool_use_id": self.tool_use_id,
            "host": self.host,
            "port": self.port,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }


#: Said in the text and JSON output and in the docs: the call that is running while this
#: verb reads its own session has a tool_use and no tool_result, and a prompt shown for
#: such a call has left no permissionDecision, so it is not in any count.
UNRESULTED_STATEMENT = (
    "a prompt for a call without a result, including this verb's own call, "
    "cannot be counted from the transcript"
)
NETWORK_DENIALS_LABEL = "per connection, not per prompt"

DENIAL_DECISIONS = ("reject", "deny", "user_reject")
USER_SOURCES = ("user_temporary", "user_permanent", "user_reject")
#: Source of a denial -> its bucket in the denials count; any other source is unclassified.
DENIAL_SOURCE_BUCKETS = {"hook": "hook", "config": "config", **{s: "user" for s in USER_SOURCES}}
DENIAL_BUCKETS = ("hook", "config", "user", "network", UNCLASSIFIED)


@dataclass(frozen=True)
class UnresolvedCall:
    """A ``tool_use`` block with no ``tool_result`` block anywhere in the same file."""

    agent: str
    tool: str | None
    tool_use_id: str

    def to_json_dict(self) -> dict[str, Any]:
        return {"agent": self.agent, "tool": self.tool, "tool_use_id": self.tool_use_id}


def denial_bucket(item: "Decision") -> str | None:
    """The denials bucket of *item*, or None when it is not a denial. A null decision
    is not a denial."""
    if item.decision not in DENIAL_DECISIONS and item.source != "user_reject":
        return None
    return DENIAL_SOURCE_BUCKETS.get(item.source or "", UNCLASSIFIED)


@dataclass(frozen=True)
class TranscriptInfo:
    """One counted transcript: *agent* is ``main`` or the subagent id, *agent_type*
    what the harness recorded for it (null when it recorded nothing readable)."""

    path: str
    agent: str
    agent_type: str | None
    decisions: int
    counts_by_class: dict[str, int]

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "agent": self.agent,
            "agent_type": self.agent_type,
            "decisions": self.decisions,
            "counts_by_class": dict(self.counts_by_class),
        }


@dataclass
class Report:
    transcript: str
    decisions: list[Decision] = field(default_factory=list)
    transcripts: list[TranscriptInfo] = field(default_factory=list)
    network_denials: list[NetworkDenial] = field(default_factory=list)
    unresolved_calls: list[UnresolvedCall] = field(default_factory=list)
    subagent_transcripts: int = 0
    skipped_lines: int = 0
    ambiguous_records: int = 0
    unreadable: list[str] = field(default_factory=list)

    @property
    def counts_by_class(self) -> dict[str, int]:
        counts = {cls: 0 for cls in CLASSES}
        for item in self.decisions:
            counts[item.cls] += 1
        return counts

    @property
    def counts_by_combination(self) -> list[dict[str, Any]]:
        counts: dict[tuple[str | None, str | None, str | None], int] = {}
        for item in self.decisions:
            key = (item.decision, item.source, item.reason_type)
            counts[key] = counts.get(key, 0) + 1
        return [
            {"class": classify(*key), "decision": key[0], "source": key[1],
             "reasonType": key[2], "count": count}
            for key, count in sorted(counts.items(), key=lambda kv: tuple(map(str, kv[0])))
        ]

    @property
    def listed(self) -> list[Decision]:
        """Decisions a reader must see: person-asked and unclassified."""
        return [d for d in self.decisions if d.cls != RULE_OR_CONFIG]

    @property
    def network_denials_by_host(self) -> list[dict[str, Any]]:
        counts: dict[tuple[str, str, str], int] = {}
        for item in self.network_denials:
            key = (item.host, item.port, item.reason)
            counts[key] = counts.get(key, 0) + 1
        return [
            {"host": host, "port": port, "reason": reason, "count": count}
            for (host, port, reason), count in sorted(counts.items())
        ]

    @property
    def denials_by_source(self) -> dict[str, int]:
        counts = {bucket: 0 for bucket in DENIAL_BUCKETS}
        for item in self.decisions:
            bucket = denial_bucket(item)
            if bucket is not None:
                counts[bucket] += 1
        counts["network"] = len(self.network_denials)
        return counts

    @property
    def unclassified_denials(self) -> list[Decision]:
        return [d for d in self.decisions if denial_bucket(d) == UNCLASSIFIED]

    def denials_json(self) -> dict[str, Any]:
        by_source = self.denials_by_source
        return {
            "total": sum(by_source.values()),
            "by_source": by_source,
            "network_unit": NETWORK_DENIALS_LABEL,
            "unclassified_listed": [d.to_json_dict() for d in self.unclassified_denials],
        }

    def calls_without_result_json(self) -> dict[str, Any]:
        return {
            "total": len(self.unresolved_calls),
            "listed": [c.to_json_dict() for c in self.unresolved_calls],
            "statement": UNRESULTED_STATEMENT,
        }

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "denials": self.denials_json(),
            "calls_without_result": self.calls_without_result_json(),
            "transcript": self.transcript,
            "decisions": len(self.decisions),
            "counts_by_class": self.counts_by_class,
            "counts_by_combination": self.counts_by_combination,
            "listed_decisions": [d.to_json_dict() for d in self.listed],
            "network_denials": {
                "total": len(self.network_denials),
                "by_host": self.network_denials_by_host,
                "listed": [d.to_json_dict() for d in self.network_denials],
            },
            "network_prompts": NETWORK_PROMPTS_STATEMENT,
            "transcripts": [t.to_json_dict() for t in self.transcripts],
            "subagent_transcripts": self.subagent_transcripts,
            "skipped_lines": self.skipped_lines,
            "ambiguous_records": self.ambiguous_records,
        }


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def subagent_paths(transcript: Path) -> list[Path]:
    """The subagent transcripts of *transcript*'s session, sorted. Raises OSError
    when the directory exists but cannot be listed."""
    directory = transcript.parent / transcript.stem / SUBAGENT_DIR
    if not directory.is_dir():
        return []
    # iterdir, not glob: glob swallows a PermissionError and would report zero
    # subagents for a directory that could not be listed.
    return sorted(
        p
        for p in directory.iterdir()
        if p.name.startswith(SUBAGENT_FILE_PREFIX) and p.suffix == SUBAGENT_SUFFIX and p.is_file()
    )


def _blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict)]


def _read_records(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Parsed object records of one JSONL file and the number of lines skipped
    because they were not a JSON object. Blank lines are ignored and not counted.
    Raises OSError when unreadable."""
    records: list[dict[str, Any]] = []
    skipped = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
            else:
                skipped += 1
    return records, skipped


def _decisions_of(records: list[dict[str, Any]], agent_for: Any) -> tuple[list[Decision], int]:
    """Decisions in *records* (*agent_for(record)* names the agent of each) and the
    number of ambiguous records: a record carrying ``permissionDecision`` whose
    content holds zero or several ``tool_result`` blocks has no single call to tie the
    decision to, so it yields no decision."""
    uses: dict[str, tuple[Any, Any]] = {}
    for record in records:
        if record.get("type") != "assistant":
            continue
        for block in _blocks(record):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                uses[block["id"]] = (block.get("name"), block.get("input"))
    found: list[Decision] = []
    ambiguous = 0
    for record in records:
        perm = record.get("permissionDecision")
        if record.get("type") != "user" or not isinstance(perm, dict):
            continue
        results = [b for b in _blocks(record) if b.get("type") == "tool_result"]
        if len(results) != 1:
            ambiguous += 1
            continue
        use_id = results[0].get("tool_use_id")
        name, tool_input = uses.get(use_id, (None, None)) if isinstance(use_id, str) else (None, None)
        found.append(
            Decision(
                agent=agent_for(record),
                tool=_str_or_none(name),
                input=tool_input,
                decision=_str_or_none(perm.get("decision")),
                source=_str_or_none(perm.get("source")),
                reason_type=_str_or_none(perm.get("reasonType")),
                rule_source=_str_or_none(perm.get("ruleSource")),
                timestamp=_str_or_none(record.get("timestamp")),
            )
        )
    return found, ambiguous


def _result_text(content: Any) -> str:
    """The text of a tool_result's content: a string, or a list of text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b["text"] for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    return ""


def _denial_lines(text: str) -> list[re.Match[str]]:
    """Network denial lines inside ``<sandbox_violations>`` blocks of *text*. A block
    opens on a line that is exactly the open tag and closes on the close tag (or runs
    to the end of the text). Text outside a block is never read."""
    found: list[re.Match[str]] = []
    inside = False
    for line in text.splitlines():
        if inside:
            if line == _VIOLATIONS_CLOSE:
                inside = False
                continue
            match = _NETWORK_DENIAL.fullmatch(line)
            if match:
                found.append(match)
        elif line == _VIOLATIONS_OPEN:
            inside = True
    return found


def _network_denials_of(records: list[dict[str, Any]], agent_for: Any) -> list[NetworkDenial]:
    """Network denials in the Bash tool results of *records*. Only a user record with
    exactly one ``tool_result`` whose call is a ``Bash`` tool_use in the same file is
    read: a quoted block in any other record or tool's result is not a denial."""
    bash_ids: set[str] = set()
    for record in records:
        if record.get("type") != "assistant":
            continue
        for block in _blocks(record):
            if (
                block.get("type") == "tool_use"
                and block.get("name") == "Bash"
                and isinstance(block.get("id"), str)
            ):
                bash_ids.add(block["id"])
    found: list[NetworkDenial] = []
    for record in records:
        if record.get("type") != "user":
            continue
        results = [b for b in _blocks(record) if b.get("type") == "tool_result"]
        if len(results) != 1 or results[0].get("tool_use_id") not in bash_ids:
            continue
        for match in _denial_lines(_result_text(results[0].get("content"))):
            found.append(
                NetworkDenial(
                    agent=agent_for(record),
                    tool_use_id=results[0]["tool_use_id"],
                    host=match["host"],
                    port=match["port"],
                    reason=match["reason"],
                    timestamp=_str_or_none(record.get("timestamp")),
                )
            )
    return found


def _unresolved_calls_of(records: list[dict[str, Any]], agent_for: Any) -> list[UnresolvedCall]:
    """Calls in *records* with a ``tool_use`` block and no ``tool_result`` block with
    its id anywhere in the same file."""
    answered: set[str] = set()
    for record in records:
        if record.get("type") != "user":
            continue
        for block in _blocks(record):
            if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                answered.add(block["tool_use_id"])
    found: list[UnresolvedCall] = []
    for record in records:
        if record.get("type") != "assistant":
            continue
        for block in _blocks(record):
            use_id = block.get("id")
            if block.get("type") == "tool_use" and isinstance(use_id, str) and use_id not in answered:
                found.append(
                    UnresolvedCall(agent=agent_for(record), tool=_str_or_none(block.get("name")), tool_use_id=use_id)
                )
    return found


SUBAGENT_META_SUFFIX = ".meta.json"
AGENT_TYPE_KEY = "agentType"


def _subagent_type(path: Path) -> str | None:
    """The agent type the harness recorded beside subagent transcript *path*
    (``agent-<id>.meta.json``, key ``agentType``). Metadata is optional: a missing,
    unreadable or unparseable file, or a non-string value, is None."""
    try:
        meta = json.loads(path.with_name(path.stem + SUBAGENT_META_SUFFIX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _str_or_none(meta.get(AGENT_TYPE_KEY)) if isinstance(meta, dict) else None


def _main_type(records: list[dict[str, Any]]) -> str | None:
    """The agent type a main-session record carries itself: a top-level ``agentType``
    on a record with no ``agentId`` (a record naming a subagent is about that subagent)."""
    for record in records:
        if "agentId" not in record and isinstance(record.get(AGENT_TYPE_KEY), str):
            return record[AGENT_TYPE_KEY]
    return None


def _counts_of(decisions: list[Decision]) -> dict[str, int]:
    counts = {cls: 0 for cls in CLASSES}
    for item in decisions:
        counts[item.cls] += 1
    return counts


def read_decisions(transcript: Path) -> Report:
    """Read *transcript* and its subagent transcripts. Every path that could not be
    read is listed in ``Report.unreadable``; the decisions are then incomplete and a
    caller must not present them as counts."""
    report = Report(transcript=str(transcript))
    try:
        subagents = subagent_paths(transcript)
    except OSError:
        report.unreadable.append(str(transcript.parent / transcript.stem / SUBAGENT_DIR))
        subagents = []
    sources: list[tuple[Path, Any, str]] = [(transcript, lambda _record: MAIN_AGENT, MAIN_AGENT)]
    for path in subagents:
        fallback = path.stem[len(SUBAGENT_FILE_PREFIX) :]
        sources.append((path, lambda record, fb=fallback: _str_or_none(record.get("agentId")) or fb, fallback))
    for path, agent_for, agent_id in sources:
        try:
            records, skipped = _read_records(path)
        except OSError:
            report.unreadable.append(str(path))
            continue
        if path is not transcript:
            report.subagent_transcripts += 1
        report.skipped_lines += skipped
        decisions, ambiguous = _decisions_of(records, agent_for)
        report.decisions.extend(decisions)
        report.transcripts.append(
            TranscriptInfo(
                path=str(path),
                agent=agent_id,
                agent_type=_main_type(records) if path is transcript else _subagent_type(path),
                decisions=len(decisions),
                counts_by_class=_counts_of(decisions),
            )
        )
        report.ambiguous_records += ambiguous
        report.network_denials.extend(_network_denials_of(records, agent_for))
        report.unresolved_calls.extend(_unresolved_calls_of(records, agent_for))
    return report
