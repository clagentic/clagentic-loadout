# `loadout-transcript decisions` — permission decisions in a session

```
loadout-transcript decisions TRANSCRIPT [--json]
clagentic-loadout transcript decisions TRANSCRIPT [--json]
```

Reads one session transcript (a JSONL file) and the subagent transcripts of the same
session, and prints how many permission decisions the session made per class and per
raw value combination, and, for every decision where a person was asked or the
combination is not classified, the agent that raised it, the tool and the tool's full
input. The caller passes the transcript path; the verb has no transcript store of its
own and resolves no session id.

The verb reports and changes nothing. It writes no file and exits `0` on readable
input whatever the counts; nothing in it checks, gates or refuses on a count.

## What it reads

| Item | Where |
|---|---|
| Decision | the `permissionDecision` object (`decision`, `source`, `reasonType`, optionally `ruleSource`) on a record whose `type` is `user` and whose `message.content[]` holds a `tool_result` block |
| Tool and input | the `tool_use` block (`id`, `name`, `input`) of an assistant record whose `id` equals the result's `tool_use_id`, in the same file |
| Subagent transcripts | `<directory of TRANSCRIPT>/<session id>/subagents/agent-<id>.jsonl`, where `<session id>` is the transcript file's stem |
| Network denial | a line `deny network-outbound <host>:<port> (<reason>)` inside a `<sandbox_violations>` block of the result text of a `Bash` call: a record whose `type` is `user`, whose `message.content[]` holds exactly one `tool_result` block, and whose `tool_use_id` is the `id` of a `tool_use` block named `Bash` in the same file. The result `content` is a string or a list of `text` blocks. The block opens on a line that is exactly `<sandbox_violations>` and closes on `</sandbox_violations>` (or runs to the end of the text); lines of other shapes inside it, such as filesystem denials, are not network denials. Host, port and reason are kept as raw strings |
| Attribution | the `agentId` each subagent record carries (the file name's `<id>` when a record has none); decisions in TRANSCRIPT itself are attributed to `main` |

One decision is counted per record whose `message.content[]` holds exactly one
`tool_result` block. A record carrying `permissionDecision` with no such block, or with
two or more, has no single call to tie the decision to: it yields no decision and is
counted in `ambiguous records`. A decision whose `tool_use` block is
not in the file is still counted; its tool and input print as `null`. A call that
has a `tool_use` and no result (a prompt unanswered when the session ended) is not
counted. The subagents' `meta.json` files are not read.

## Network denials, and why network prompts are not counted

A sandbox network-access prompt and its answer leave no `permissionDecision` and no
other structured record in a transcript. An allowed prompt leaves nothing at all. A
denied one leaves only text: one `deny network-outbound` line per refused connection
in the `<sandbox_violations>` block of the Bash result that ran under the prompt. Lines
are per connection, so they do not map one to one to prompts (a session with five
answered prompts can hold many more lines).

The verb therefore reports the denials it sees, never a prompt or card count, and says
so in its output. Network denials never enter `counts_by_class`, `counts_by_combination`
or the listed decisions, and a `user denied` reason is not read as a person-asked
decision. Text outside such a block is never read: backtick-quoted mentions of the tag in
system or attachment records or user prompts, and quoted blocks in the result of any
tool other than `Bash`, yield no denial. A count of network prompts needs a source other
than the transcript; this verb reads none.

## Classes

One table in the code (`CLASSIFICATION` in `transcript/decisions.py`) maps the raw
values to a class. A decision matched by rows of two classes (for example `user_reject`
with `reasonType` `rule`) is a combination never recorded and is `unclassified`.

| Class | Rows |
|---|---|
| `rule-or-config` | `reasonType` is `rule`, with any `source` or `ruleSource` (this includes `source` `user_permanent` with `ruleSource` `userSettings`: a saved allow rule matching, no card shown); `source` `config` with `reasonType` `subcommandResults`; `decision` `accept` with `source` `config` and `reasonType` `other` (sandbox auto-allow of a sandboxed Bash call, configured, no person asked), `mode` (the configured permission mode decided, no prompt record) or absent (a missing or null `reasonType`; configured, no person asked); `decision` `accept` with `source` `hook` and `reasonType` `hook` (an allow by a configured permission hook, no person asked); `decision` `reject` with `source` `hook` and `reasonType` `hook` (a configured hook's denial, decided by configuration the operator approved, no person asked; the combination stays visible in the by-combination output). A combination is matched only by the row written for it: `accept`/`hook`/`other`, `accept`/`hook` with no `reasonType`, `deny` with `hook`/`hook`, and `accept`/`config` with any other `reasonType` stay `unclassified`. A row written for an absent `reasonType` matches only a missing or null one; a row with no `reasonType` condition matches any |
| `person-asked` | every user-sourced decision: `user_temporary`, `user_permanent` or `user_reject` as the value of `source` (and `user_reject` as the value of `decision`), each a card a person answered or that timed out. The exception is `reasonType` `rule` with a `user_temporary` or `user_permanent` source: that is a saved rule matching, the card was the earlier answer that saved it, and it counts as `rule-or-config`. `user_reject` with `reasonType` `rule` stays `unclassified` |
| `unclassified` | every other combination, including a missing value and a combination that rows of two classes match. It is counted and listed with its raw values, never guessed |

A newly recorded value is added as one row of the table.

## Output

Text:

```
transcript: <path>
subagent transcripts read: <n>
decisions: <n>
  person-asked: <n>
  unclassified: <n>
  rule-or-config: <n>
by decision/source/reasonType:
  <decision>/<source>/<reasonType>: <n> (<class>)
listed (person-asked and unclassified): <n>
  class: <class>
    agent: <main | agent id>
    tool: <name>
    input: <the full tool input as JSON>
    decision: <decision>
    source: <source>
    reasonType: <reasonType>
    ruleSource: <ruleSource, when present>
    timestamp: <timestamp>
ambiguous records: <n>
skipped lines: <n>
network denials seen: <n>
  <host>:<port> (<reason>): <n>
network prompts: not countable from a transcript (an allowed prompt leaves no record; a denied one leaves one line per connection, not per prompt)
```

`--json` prints one object: `transcript`, `decisions`, `counts_by_class`,
`counts_by_combination` (a list of `class`, `decision`, `source`, `reasonType`,
`count`), `listed_decisions` (the person-asked and unclassified decisions, each with
`class`, `agent`, `tool`, `input`, `decision`, `source`, `reasonType`, `timestamp`,
plus `ruleSource` when present), `network_denials` (`total`, `by_host`: a sorted list
of `host`, `port`, `reason`, `count`, and `listed`: each denial with `agent`,
`tool_use_id`, `host`, `port`, `reason`, `timestamp`), `network_prompts` (the fixed
value `not countable from a transcript`), `subagent_transcripts`, `skipped_lines` and
`ambiguous_records`. Inputs are never truncated in either form.

A line that is not a JSON object is skipped and counted in `skipped lines`. Blank
lines are ignored and not counted.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok, whatever the counts |
| 1 | usage error |
| 118 | unreadable input: the transcript, a subagent transcript or the subagents directory could not be read. Each path is named on stderr and no count is printed |
