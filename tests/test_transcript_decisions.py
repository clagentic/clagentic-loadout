"""`loadout-transcript decisions` through its real entry points, on synthetic transcripts
(invented session and agent ids, example tool inputs, temp dirs)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from clagentic_loadout.cli import main as umbrella_main
from clagentic_loadout.transcript import verb
from clagentic_loadout.transcript.verb import EXIT_OK, EXIT_UNREADABLE_INPUT, main

SESSION = "sess-0001"
AGENT = "a1b2c3"
NETWORK_LINE = (
    "network prompts: not countable from a transcript (an allowed prompt leaves no record; "
    "a denied one leaves one line per connection, not per prompt)"
)


UNRESULTED_LINE = (
    "a prompt for a call without a result, including this verb's own call, "
    "cannot be counted from the transcript"
)


def denial_tail(total: int, hook: int = 0, config: int = 0, user: int = 0, network: int = 0) -> list[str]:
    """The lines the verb appends after the network-prompts line when no call lacks a result."""
    return [
        f"denials: {total}",
        f"  hook: {hook}",
        f"  config: {config}",
        f"  user: {user}",
        f"  network: {network} (per connection, not per prompt)",
        "  unclassified: 0",
        "calls without a result: 0",
        UNRESULTED_LINE,
    ]


#: Passed as source or reason to write the record without that key at all.
KEY_MISSING: Any = object()


def _use(use_id: str, name: str, tool_input: dict, agent: str | None = None) -> str:
    rec = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": use_id, "name": name, "input": tool_input}]},
    }
    if agent:
        rec["agentId"] = agent
    return json.dumps(rec)


def _result(
    use_id: str,
    source: str | None,
    reason: str | None = "other",
    decision: str = "accept",
    rule_source: str | None = None,
    agent: str | None = None,
) -> str:
    perm = {"decision": decision, "source": source, "reasonType": reason}
    if reason is KEY_MISSING:
        del perm["reasonType"]
    if source is KEY_MISSING:
        del perm["source"]
    if rule_source:
        perm["ruleSource"] = rule_source
    rec = {
        "type": "user",
        "timestamp": "2026-01-02T03:04:05Z",
        "message": {"content": [{"type": "tool_result", "tool_use_id": use_id, "content": "ok"}]},
        "permissionDecision": perm,
        "sandboxed": False,
    }
    if agent:
        rec["agentId"] = agent
    return json.dumps(rec)


def _write(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _lead(tmp_path: Path, lines: list[str]) -> Path:
    return _write(tmp_path / f"{SESSION}.jsonl", lines)


def _sub(tmp_path: Path, lines: list[str], agent: str = AGENT) -> Path:
    return _write(tmp_path / SESSION / "subagents" / f"agent-{agent}.jsonl", lines)


def _run(argv: list[str], capsys, entry=main) -> tuple[int, str, str]:
    rc = entry(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


#: (decision, source, reasonType, ruleSource, expected class)
CLASS_ROWS = [
    ("accept", "user_permanent", "rule", "userSettings", "rule-or-config"),
    ("accept", "config", "rule", "flagSettings", "rule-or-config"),
    ("accept", "config", "subcommandResults", None, "rule-or-config"),
    ("reject", "user_reject", "other", None, "person-asked"),
    ("user_reject", "config", "other", None, "person-asked"),
    ("accept", "never_recorded", "other", None, "unclassified"),
    ("accept", "user_permanent", "other", None, "person-asked"),
    ("accept", None, None, None, "unclassified"),
    ("reject", "user_reject", "rule", None, "unclassified"),
    ("accept", "hook", "hook", None, "rule-or-config"),
    ("accept", "config", "other", None, "rule-or-config"),
    ("accept", "config", "mode", None, "rule-or-config"),
    ("accept", "config", KEY_MISSING, None, "rule-or-config"),
    ("accept", "config", None, None, "rule-or-config"),
    ("accept", "hook", "other", None, "unclassified"),
    ("accept", "hook", KEY_MISSING, None, "unclassified"),
    ("accept", "hook", None, None, "unclassified"),
    ("deny", "hook", "hook", None, "unclassified"),
    ("reject", "hook", "hook", None, "rule-or-config"),
    ("accept", "config", "unrecorded_reason", None, "unclassified"),
    ("accept", KEY_MISSING, KEY_MISSING, None, "unclassified"),
    ("accept", "user_temporary", KEY_MISSING, None, "person-asked"),
    ("accept", "user_temporary", None, None, "person-asked"),
    ("accept", "user_temporary", "other", None, "person-asked"),
    ("accept", "user_permanent", KEY_MISSING, None, "person-asked"),
    ("accept", "user_permanent", None, None, "person-asked"),
    ("accept", "user_permanent", "unrecorded_reason", None, "person-asked"),
    ("accept", "user_permanent", "rule", "userSettings", "rule-or-config"),
    ("accept", "user_temporary", "rule", "session", "rule-or-config"),
    ("reject", "user_reject", None, None, "person-asked"),
    ("user_reject", "user_temporary", "other", None, "person-asked"),
    ("reject", "config", "mode", None, "rule-or-config"),
    ("reject", "config", "other", None, "unclassified"),
    ("reject", "config", KEY_MISSING, None, "unclassified"),
    ("reject", "config", None, None, "unclassified"),
    ("deny", "config", "mode", None, "unclassified"),
]


@pytest.mark.parametrize("decision,source,reason,rule_source,expected", CLASS_ROWS)
def test_each_recorded_shape_lands_in_its_class(tmp_path, capsys, decision, source, reason, rule_source, expected):
    lead = _lead(
        tmp_path,
        [_use("t1", "Bash", {"command": "ls"}), _result("t1", source, reason, decision, rule_source)],
    )

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(out)
    assert rc == EXIT_OK
    assert data["counts_by_class"][expected] == 1 and sum(data["counts_by_class"].values()) == 1
    listed = [d["class"] for d in data["listed_decisions"]]
    assert listed == ([] if expected == "rule-or-config" else [expected])


def test_person_asked_lead_decision_is_shown_in_full(tmp_path, capsys):
    tool_input = {"command": "ls -la", "description": "list " + "x" * 400}
    lead = _lead(
        tmp_path,
        [_use("t1", "Bash", tool_input), _result("t1", "user_reject", "other", "reject")],
    )

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(out)
    assert rc == EXIT_OK
    assert data["listed_decisions"] == [
        {
            "class": "person-asked",
            "agent": "main",
            "tool": "Bash",
            "input": tool_input,
            "decision": "reject",
            "source": "user_reject",
            "reasonType": "other",
            "timestamp": "2026-01-02T03:04:05Z",
        }
    ]
    assert data["counts_by_combination"] == [
        {"class": "person-asked", "decision": "reject", "source": "user_reject",
         "reasonType": "other", "count": 1}
    ]


def test_ruleSource_is_shown_when_present(tmp_path, capsys):
    lead = _lead(
        tmp_path,
        [_use("t1", "Bash", {}), _result("t1", "weird", "other", "accept", "userSettings")],
    )

    _, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    (only,) = json.loads(out)["listed_decisions"]
    assert only["class"] == "unclassified" and only["ruleSource"] == "userSettings"


def test_subagent_decisions_are_counted_and_attributed_by_agent_id(tmp_path, capsys):
    lead = _lead(
        tmp_path,
        [_use("t1", "Read", {"file_path": "a.txt"}), _result("t1", "config", "subcommandResults")],
    )
    _sub(
        tmp_path,
        [
            _use("s1", "Write", {"file_path": "b.txt"}, AGENT),
            _result("s1", "user_reject", "other", "reject", agent=AGENT),
            _use("s2", "Read", {"file_path": "c.txt"}, AGENT),
            _result("s2", "config", "rule", agent=AGENT),
        ],
    )

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(out)
    assert rc == EXIT_OK and data["subagent_transcripts"] == 1 and data["decisions"] == 3
    assert data["counts_by_class"] == {"person-asked": 1, "unclassified": 0, "rule-or-config": 2}
    (only,) = data["listed_decisions"]
    assert (only["agent"], only["tool"], only["input"]) == (AGENT, "Write", {"file_path": "b.txt"})


def test_all_rule_or_config_prints_zero_and_exits_ok(tmp_path, capsys):
    lead = _lead(tmp_path, [_use("t1", "Read", {}), _result("t1", "config", "rule")])

    rc, out, _ = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_OK
    assert "person-asked: 0" in out and "unclassified: 0" in out and "rule-or-config: 1" in out
    assert "accept/config/rule: 1 (rule-or-config)" in out


@pytest.mark.parametrize("entry", [main, umbrella_main], ids=["verb", "umbrella"])
def test_unreadable_lead_names_the_path_and_prints_no_count(tmp_path, capsys, entry):
    missing = tmp_path / "absent.jsonl"
    argv = ["decisions", str(missing)]

    rc, out, err = _run(argv if entry is main else ["transcript", *argv], capsys, entry)

    assert rc == EXIT_UNREADABLE_INPUT == 118
    assert out == "" and str(missing) in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files whatever their mode")
def test_unreadable_subagent_transcript_is_named_and_no_count_printed(tmp_path, capsys):
    lead = _lead(tmp_path, [_use("t1", "Read", {}), _result("t1", "config", "rule")])
    sub = _sub(tmp_path, [_use("s1", "Read", {}, AGENT)])
    sub.chmod(0)
    try:
        rc, out, err = _run(["decisions", str(lead)], capsys)
    finally:
        sub.chmod(stat.S_IRUSR | stat.S_IWUSR)

    assert rc == EXIT_UNREADABLE_INPUT and out == "" and str(sub) in err


def test_malformed_lines_are_skipped_and_counted(tmp_path, capsys):
    lead = _lead(
        tmp_path, ["not json", "[1, 2]", _use("t1", "Read", {}), _result("t1", "config", "rule")]
    )

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(out)
    assert rc == EXIT_OK and data["skipped_lines"] == 2 and data["decisions"] == 1


def _record_with_blocks(blocks: list[dict]) -> str:
    return json.dumps(
        {
            "type": "user",
            "message": {"content": blocks},
            "permissionDecision": {"decision": "accept", "source": "config", "reasonType": "rule"},
        }
    )


def _tool_result(use_id: str) -> dict:
    return {"type": "tool_result", "tool_use_id": use_id, "content": "ok"}


#: (label, content blocks of a record that carries permissionDecision, decisions emitted,
#: ambiguous records)
RECORD_SHAPE_ROWS = [
    ("one tool_result", [_tool_result("t1")], 1, 0),
    ("no tool_result", [{"type": "text", "text": "hi"}], 0, 1),
    ("two tool_results", [_tool_result("t1"), _tool_result("t2")], 0, 1),
]


@pytest.mark.parametrize("label,blocks,emitted,ambiguous", RECORD_SHAPE_ROWS, ids=[r[0] for r in RECORD_SHAPE_ROWS])
def test_only_a_record_with_exactly_one_tool_result_yields_a_decision(
    tmp_path, capsys, label, blocks, emitted, ambiguous
):
    lead = _lead(tmp_path, ["", _record_with_blocks(blocks), "   "])

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(out)
    assert rc == EXIT_OK
    assert (data["decisions"], data["ambiguous_records"]) == (emitted, ambiguous)
    assert data["skipped_lines"] == 0


def test_an_unlistable_subagents_directory_is_named_and_no_count_printed(tmp_path, capsys, monkeypatch):
    lead = _lead(tmp_path, [_use("t1", "Read", {}), _result("t1", "config", "rule")])
    _sub(tmp_path, [_use("s1", "Read", {}, AGENT)])
    subagents_dir = tmp_path / SESSION / "subagents"

    def _refuse(self):
        raise PermissionError(13, "denied", str(self))

    monkeypatch.setattr(Path, "iterdir", _refuse)

    rc, out, err = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_UNREADABLE_INPUT and out == "" and str(subagents_dir) in err


def test_a_decision_without_its_tool_use_is_still_counted(tmp_path, capsys):
    lead = _lead(tmp_path, [_result("orphan", "user_reject", "other", "reject")])

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)

    (only,) = json.loads(out)["listed_decisions"]
    assert rc == EXIT_OK and only["tool"] is None and only["input"] is None


def test_running_it_changes_nothing(tmp_path, capsys):
    lead = _lead(tmp_path, [_use("t1", "Bash", {"command": "ls"}), _result("t1", "user_reject")])
    _sub(tmp_path, [_use("s1", "Read", {}, AGENT), _result("s1", "config", "rule", agent=AGENT)])
    before = _snapshot(tmp_path)

    rc, _, _ = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_OK and _snapshot(tmp_path) == before


def test_counts_never_change_the_exit_code(tmp_path, capsys):
    lines = []
    for n in range(5):
        lines += [_use(f"t{n}", "Bash", {"command": f"echo {n}"}), _result(f"t{n}", "user_reject")]
        lines += [_use(f"u{n}", "Bash", {}), _result(f"u{n}", "odd")]
    lead = _lead(tmp_path, lines)

    rc, out, _ = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_OK and "person-asked: 5" in out and "unclassified: 5" in out


def test_text_and_json_output_on_a_mixed_session(tmp_path, capsys):
    lead = _lead(
        tmp_path,
        [
            _use("t1", "Bash", {"command": "ls -la"}),
            _result("t1", "user_reject", "other", "reject"),
            _use("t2", "Write", {"file_path": "notes.txt"}),
            _result("t2", "never_recorded", "other"),
        ],
    )
    _sub(
        tmp_path,
        [
            _use("s1", "Read", {"file_path": "a.txt"}, AGENT),
            _result("s1", "user_permanent", "rule", rule_source="userSettings", agent=AGENT),
        ],
    )
    stamp = "2026-01-02T03:04:05Z"

    _, text, _ = _run(["decisions", str(lead)], capsys)
    _, raw, _ = _run(["decisions", str(lead), "--json"], capsys)

    assert text == "\n".join(
        [
            f"transcript: {lead}",
            "subagent transcripts read: 1",
            "decisions: 3",
            "  person-asked: 1",
            "  unclassified: 1",
            "  rule-or-config: 1",
            "transcript agent main, agent type None: person-asked 1, unclassified 1, rule-or-config 0",
            f"transcript agent {AGENT}, agent type None: person-asked 0, unclassified 0, rule-or-config 1",
            "by decision/source/reasonType:",
            "  accept/never_recorded/other: 1 (unclassified)",
            "  accept/user_permanent/rule: 1 (rule-or-config)",
            "  reject/user_reject/other: 1 (person-asked)",
            "listed (person-asked and unclassified): 2",
            "  class: person-asked",
            "    agent: main",
            "    tool: Bash",
            '    input: {"command": "ls -la"}',
            "    decision: reject",
            "    source: user_reject",
            "    reasonType: other",
            f"    timestamp: {stamp}",
            "  class: unclassified",
            "    agent: main",
            "    tool: Write",
            '    input: {"file_path": "notes.txt"}',
            "    decision: accept",
            "    source: never_recorded",
            "    reasonType: other",
            f"    timestamp: {stamp}",
            "ambiguous records: 0",
            "skipped lines: 0",
            "network denials seen: 0",
            NETWORK_LINE,
            *denial_tail(total=1, user=1),
            "",
        ]
    )
    data = json.loads(raw)
    assert data["counts_by_class"] == {"person-asked": 1, "unclassified": 1, "rule-or-config": 1}
    assert [(d["class"], d["agent"], d["tool"]) for d in data["listed_decisions"]] == [
        ("person-asked", "main", "Bash"),
        ("unclassified", "main", "Write"),
    ]


def test_hook_allowed_session_has_no_unclassified_and_keeps_source_visible(tmp_path, capsys):
    commands = ["find . -name a", "loadout-transcript decisions x", "send-input --help"]
    lines = []
    for n, command in enumerate(commands):
        lines += [_use(f"h{n}", "Bash", {"command": command}), _result(f"h{n}", "hook", "hook")]
    lines += [_use("c1", "Bash", {"command": "echo hi"}), _result("c1", "config", "other")]
    lead = _lead(tmp_path, lines)

    rc, out, _ = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_OK
    assert "unclassified: 0" in out and "person-asked: 0" in out and "rule-or-config: 4" in out
    assert "accept/hook/hook: 3 (rule-or-config)" in out
    assert "accept/config/other: 1 (rule-or-config)" in out
    assert "listed (person-asked and unclassified): 0" in out


def test_answered_card_is_person_asked_beside_hook_allows(tmp_path, capsys):
    lines = []
    for n in range(3):
        lines += [_use(f"h{n}", "Bash", {"command": f"find . -name {n}"}), _result(f"h{n}", "hook", "hook")]
    lines += [_use("c1", "Bash", {"command": "touch card"}), _result("c1", "user_temporary", None)]
    lead = _lead(tmp_path, lines)

    rc, out, _ = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_OK
    assert "person-asked: 1" in out and "unclassified: 0" in out and "rule-or-config: 3" in out
    assert "accept/hook/hook: 3 (rule-or-config)" in out
    assert "accept/user_temporary/None: 1 (person-asked)" in out
    assert "listed (person-asked and unclassified): 1" in out
    assert '    input: {"command": "touch card"}' in out


def test_a_dont_ask_mode_refusal_is_rule_or_config_and_still_a_config_denial(tmp_path, capsys):
    lead = _lead(
        tmp_path,
        [
            _use("a1", "Read", {"file_path": "a.txt"}), _result("a1", "config", "rule"),
            _use("a2", "Read", {"file_path": "b.txt"}), _result("a2", "config", "subcommandResults"),
            _use("r1", "Bash", {"command": "uncovered"}), _result("r1", "config", "mode", "reject"),
        ],
    )

    rc, raw, _ = _run(["decisions", str(lead), "--json"], capsys)
    _, text, _ = _run(["decisions", str(lead)], capsys)

    data = json.loads(raw)
    assert rc == EXIT_OK
    assert data["counts_by_class"] == {"person-asked": 0, "unclassified": 0, "rule-or-config": 3}
    assert data["denials"]["total"] == 1
    assert data["denials"]["by_source"] == {"hook": 0, "config": 1, "user": 0, "network": 0, "unclassified": 0}
    assert data["denials"]["unclassified_listed"] == [] and data["listed_decisions"] == []
    assert {"class": "rule-or-config", "decision": "reject", "source": "config",
            "reasonType": "mode", "count": 1} in data["counts_by_combination"]
    assert "person-asked: 0" in text and "unclassified: 0" in text
    assert "reject/config/mode: 1 (rule-or-config)" in text
    assert text.splitlines()[-8:] == denial_tail(total=1, config=1)


API = "api.example.test"
SIDE ="side.example.test"


def _deny(host: str, reason: str = "user denied") -> str:
    return f"deny network-outbound {host}:443 ({reason})"


def _block(*lines: str) -> str:
    return "\n".join(["output", "<sandbox_violations>", *lines, "</sandbox_violations>"])


def _tool_result_record(use_id: str, content: Any, agent: str | None = None) -> str:
    rec = {
        "type": "user",
        "timestamp": "2026-01-02T03:04:05Z",
        "sandboxed": True,
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use_id, "content": content}]},
    }
    if agent:
        rec["agentId"] = agent
    return json.dumps(rec)


def _plain_record(rtype: str, text: str) -> str:
    return json.dumps({"type": rtype, "message": {"content": [{"type": "text", "text": text}]}})


QUOTED = "see `<sandbox_violations>` then " + _deny(API)

#: (label, tool the call used, result content, total, by_host as (host, reason, count))
NETWORK_ROWS = [
    ("string content", "Bash", _block(_deny(API), _deny(API), _deny(SIDE)), 3,
     [(API, "user denied", 2), (SIDE, "user denied", 1)]),
    ("list of text blocks", "Bash",
     [{"type": "text", "text": _block(_deny(API), _deny(API), _deny(SIDE))}], 3,
     [(API, "user denied", 2), (SIDE, "user denied", 1)]),
    ("non-Bash result quoting a block", "Read", _block(_deny(API)), 0, []),
    ("backtick-quoted tag in a Bash result", "Bash", QUOTED, 0, []),
    ("denial line outside any block", "Bash", _deny(API), 0, []),
    ("filesystem line beside a network line", "Bash",
     _block("deny file-write-create /x/y", _deny(API, "policy")), 1, [(API, "policy", 1)]),
    ("block without a close tag", "Bash", "<sandbox_violations>\n" + _deny(API), 1, [(API, "user denied", 1)]),
]


@pytest.mark.parametrize(
    "label,tool,content,total,by_host", NETWORK_ROWS, ids=[r[0] for r in NETWORK_ROWS]
)
def test_network_denials_are_read_from_bash_results_only(tmp_path, capsys, label, tool, content, total, by_host):
    lead = _lead(
        tmp_path,
        [
            _plain_record("attachment", QUOTED),
            _plain_record("user", QUOTED),
            _use("t1", "Bash", {"command": "ls"}),
            _result("t1", "config", "rule"),
        ],
    )
    _sub(
        tmp_path,
        [_use("s1", tool, {}, AGENT), _tool_result_record("s1", content, AGENT)],
    )
    plain = _lead(tmp_path / "plain", [_use("t1", "Bash", {"command": "ls"}), _result("t1", "config", "rule")])

    rc, out, _ = _run(["decisions", str(lead), "--json"], capsys)
    _, base, _ = _run(["decisions", str(plain), "--json"], capsys)

    data = json.loads(out)
    assert rc == EXIT_OK
    assert data["network_prompts"] == "not countable from a transcript"
    assert data["network_denials"]["total"] == total
    assert [(r["host"], r["reason"], r["count"]) for r in data["network_denials"]["by_host"]] == by_host
    assert all(r["port"] == "443" for r in data["network_denials"]["by_host"])
    assert [(d["agent"], d["tool_use_id"]) for d in data["network_denials"]["listed"]] == [(AGENT, "s1")] * total
    assert data["counts_by_class"] == json.loads(base)["counts_by_class"]


def test_text_output_ends_with_denials_and_the_not_countable_line(tmp_path, capsys):
    lead = _lead(tmp_path, [_use("t1", "Bash", {}), _tool_result_record("t1", _block(_deny(API), _deny(API)))])

    rc, out, _ = _run(["decisions", str(lead)], capsys)

    assert rc == EXIT_OK
    lines = out.splitlines()
    start = lines.index("skipped lines: 0")
    assert lines[start : start + 4] == [
        "skipped lines: 0",
        "network denials seen: 2",
        f"  {API}:443 (user denied): 2",
        NETWORK_LINE,
    ]
    assert lines[start + 4 :] == denial_tail(total=2, network=2)


def _denial_session(tmp_path: Path) -> Path:
    lead = _lead(
        tmp_path,
        [
            _use("h1", "Bash", {"command": "a"}), _result("h1", "hook", "hook", "reject"),
            _use("h2", "Bash", {"command": "b"}), _result("h2", "hook", "hook", "accept"),
            _use("c1", "Bash", {"command": "c"}), _result("c1", "config", "rule", "reject"),
            _use("c2", "Bash", {"command": "d"}), _result("c2", "config", "rule", "accept"),
            _use("u1", "Bash", {"command": "e"}), _result("u1", "user_reject", None, "reject"),
            _use("u2", "Bash", {"command": "f"}), _result("u2", "user_temporary", "other", "accept"),
        ],
    )
    _sub(
        tmp_path,
        [_use("n1", "Bash", {}, AGENT), _tool_result_record("n1", _block(_deny(API), _deny(SIDE)), AGENT)],
    )
    return lead


def test_denials_count_by_source_and_leave_class_counts_alone(tmp_path, capsys):
    lead = _denial_session(tmp_path)

    _, raw, _ = _run(["decisions", str(lead), "--json"], capsys)
    _, text, _ = _run(["decisions", str(lead)], capsys)

    data = json.loads(raw)
    assert data["denials"]["by_source"] == {"hook": 1, "config": 1, "user": 1, "network": 2, "unclassified": 0}
    assert data["denials"]["total"] == 5 and data["denials"]["network_unit"] == "per connection, not per prompt"
    assert data["counts_by_class"] == {"person-asked": 2, "unclassified": 0, "rule-or-config": 4}
    assert text.splitlines()[-8:] == denial_tail(total=5, hook=1, config=1, user=1, network=2)


#: (decision, source, reasonType, tool) of a denial outside the known sources
UNKNOWN_SOURCE_DENIALS = [
    ("reject", "never_recorded", "other", "Write"),
    ("deny", "weird", None, "Bash"),
]


@pytest.mark.parametrize("decision,source,reason,tool", UNKNOWN_SOURCE_DENIALS)
def test_a_denial_from_an_unknown_source_is_unclassified_with_its_raw_values(
    tmp_path, capsys, decision, source, reason, tool
):
    lead = _lead(tmp_path, [_use("t1", tool, {}), _result("t1", source, reason, decision)])

    _, raw, _ = _run(["decisions", str(lead), "--json"], capsys)
    _, text, _ = _run(["decisions", str(lead)], capsys)

    denials = json.loads(raw)["denials"]
    assert denials["by_source"]["unclassified"] == 1 and denials["total"] == 1
    (only,) = denials["unclassified_listed"]
    assert (only["decision"], only["source"], only["reasonType"], only["agent"], only["tool"]) == (
        decision, source, reason, "main", tool,
    )
    assert f"  unclassified denial: decision {decision}, source {source}, reasonType {reason}, agent main, tool {tool}" in text


def test_calls_without_a_result_are_reported_with_the_blind_spot_statement(tmp_path, capsys):
    lead = _lead(
        tmp_path,
        [
            _use("t1", "Read", {}), _result("t1", "config", "rule"),
            _use("own", "Bash", {"command": "loadout-transcript decisions x"}),
        ],
    )
    _sub(tmp_path, [_use("s1", "Write", {}, AGENT)])

    _, raw, _ = _run(["decisions", str(lead), "--json"], capsys)
    _, text, _ = _run(["decisions", str(lead)], capsys)

    data = json.loads(raw)
    assert data["calls_without_result"] == {
        "total": 2,
        "listed": [
            {"agent": "main", "tool": "Bash", "tool_use_id": "own"},
            {"agent": AGENT, "tool": "Write", "tool_use_id": "s1"},
        ],
        "statement": UNRESULTED_LINE,
    }
    assert data["counts_by_class"] == {"person-asked": 0, "unclassified": 0, "rule-or-config": 1}
    assert "calls without a result: 2" in text and UNRESULTED_LINE in text
    assert f"  agent {AGENT}, tool Write, tool_use_id s1" in text


def test_no_denials_and_no_open_calls_print_zeros_and_exit_ok(tmp_path, capsys):
    lead = _lead(tmp_path, [_use("t1", "Read", {}), _result("t1", "config", "rule")])

    rc, raw, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(raw)
    assert rc == EXIT_OK
    assert data["denials"]["total"] == 0 and set(data["denials"]["by_source"].values()) == {0}
    assert data["calls_without_result"]["total"] == 0


def test_usage_error_exits_one(capsys):
    assert main(["decisions"]) == verb.EXIT_USAGE
    capsys.readouterr()


OTHER_AGENT = "d4e5f6"
THIRD_AGENT = "0a9b8c"


def _meta(tmp_path: Path, agent: str, content: str) -> None:
    (tmp_path / SESSION / "subagents" / f"agent-{agent}.meta.json").write_text(content, encoding="utf-8")


def _typed_session(tmp_path: Path) -> Path:
    lead = _lead(tmp_path, [_use("t1", "Bash", {}), _result("t1", "user_reject", "other", "reject")])
    _sub(tmp_path, [_use("s1", "Read", {}, AGENT), _result("s1", "config", "rule", agent=AGENT)])
    _sub(
        tmp_path,
        [
            _use("u1", "Write", {}, OTHER_AGENT),
            _result("u1", "never_recorded", "other", agent=OTHER_AGENT),
            _use("u2", "Read", {}, OTHER_AGENT),
            _result("u2", "config", "rule", agent=OTHER_AGENT),
        ],
        OTHER_AGENT,
    )
    _meta(tmp_path, AGENT, json.dumps({"agentType": "type-alpha", "description": "x"}))
    _meta(tmp_path, OTHER_AGENT, json.dumps({"agentType": "type-beta"}))
    return lead


def test_each_transcript_reports_its_agent_type_and_counts_that_sum_to_the_totals(tmp_path, capsys):
    lead = _typed_session(tmp_path)

    rc, raw, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(raw)
    assert rc == EXIT_OK
    assert [(t["agent"], t["agent_type"], t["decisions"]) for t in data["transcripts"]] == [
        ("main", None, 1),
        (AGENT, "type-alpha", 1),
        (OTHER_AGENT, "type-beta", 2),
    ]
    assert data["transcripts"][2]["counts_by_class"] == {"person-asked": 0, "unclassified": 1, "rule-or-config": 1}
    assert sum(t["decisions"] for t in data["transcripts"]) == data["decisions"]
    for cls, total in data["counts_by_class"].items():
        assert sum(t["counts_by_class"][cls] for t in data["transcripts"]) == total


#: (label, metadata file content or None for no file)
BAD_META_ROWS = [
    ("no file", None),
    ("not json", "{not json"),
    ("not an object", "[1, 2]"),
    ("type not a string", json.dumps({"agentType": 7})),
]


@pytest.mark.parametrize("label, content", BAD_META_ROWS, ids=[r[0] for r in BAD_META_ROWS])
def test_missing_or_bad_metadata_gives_a_null_agent_type_and_changes_no_count(tmp_path, capsys, label, content):
    lead = _typed_session(tmp_path)
    _, base, _ = _run(["decisions", str(lead), "--json"], capsys)
    _sub(tmp_path, [_use("v1", "Read", {}, THIRD_AGENT), _result("v1", "config", "rule", agent=THIRD_AGENT)], THIRD_AGENT)
    if content is not None:
        _meta(tmp_path, THIRD_AGENT, content)

    rc, raw, _ = _run(["decisions", str(lead), "--json"], capsys)

    data = json.loads(raw)
    assert rc == EXIT_OK
    assert {t["agent"]: t["agent_type"] for t in data["transcripts"]}[THIRD_AGENT] is None
    assert data["decisions"] == json.loads(base)["decisions"] + 1
    assert data["denials"] == json.loads(base)["denials"]


def test_text_output_has_one_line_per_transcript_and_keeps_the_rest(tmp_path, capsys):
    lead = _typed_session(tmp_path)

    _, text, _ = _run(["decisions", str(lead)], capsys)

    lines = text.splitlines()
    assert lines[lines.index("  rule-or-config: 2") + 1 :][:3] == [
        "transcript agent main, agent type None: person-asked 1, unclassified 0, rule-or-config 0",
        f"transcript agent {AGENT}, agent type type-alpha: person-asked 0, unclassified 0, rule-or-config 1",
        f"transcript agent {OTHER_AGENT}, agent type type-beta: person-asked 0, unclassified 1, rule-or-config 1",
    ]
    assert lines[:2] == [f"transcript: {lead}", "subagent transcripts read: 2"]
    assert NETWORK_LINE in lines


def test_main_agent_type_comes_from_its_own_records_only(tmp_path, capsys):
    named = json.dumps({"type": "system", "agentType": "type-gamma"})
    about_sub = json.dumps({"type": "user", "agentId": AGENT, "agentType": "type-alpha"})
    lead = _lead(tmp_path, [about_sub, named])

    _, raw, _ = _run(["decisions", str(lead), "--json"], capsys)

    assert json.loads(raw)["transcripts"][0]["agent_type"] == "type-gamma"
