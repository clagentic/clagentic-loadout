"""report -- the parts of one repository, the oldest entry of all, and the two
renderings. The text holds the same entries as the JSON."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

#: Version of the JSON object's shape. Raised when a field is removed or changes
#: its meaning; a new field does not raise it.
SCHEMA_VERSION = 1

STATE_OK = "ok"
STATE_UNKNOWN = "unknown"

PART_PULL_REQUESTS = "pull_requests"
PART_NOT_INSTALLED = "not_installed"
PART_NEVER_PUSHED = "never_pushed"
PARTS = (PART_PULL_REQUESTS, PART_NOT_INSTALLED, PART_NEVER_PUSHED)


#: The commands that show what a reason does not say.
DOCTOR = "`loadout-doctor --caller <role>` checks the credential and the host"


def git_shows(path: object, *args: str) -> str:
    command = shlex.join(["git", "-C", str(path), *(args or ("status",))])
    return f"`{command}` shows what git says"


class Reason(Exception):
    """Why something is unknown, as a sentence written in this package. Its text
    is the only error text that is ever printed: the text of another module's or
    program's error can hold a credential."""


def reason_for(step: str, exc: BaseException, see: str = "") -> str:
    if isinstance(exc, Reason):
        return str(exc)
    return f"{step} failed with {type(exc).__name__}" + (f"; {see}" if see else "")


@dataclass
class Part:
    """Every entry carries ``age_seconds``; entries are kept oldest first."""

    state: str = STATE_OK
    reason: str | None = None
    notes: list[str] = field(default_factory=list)
    entries: list[dict] = field(default_factory=list)

    @classmethod
    def unknown(cls, reason: str) -> "Part":
        return cls(STATE_UNKNOWN, reason)

    def as_json(self) -> dict:
        return {
            "state": self.state,
            "reason": self.reason,
            "notes": self.notes,
            "entries": sorted(self.entries, key=lambda e: -(e.get("age_seconds") or 0)),
        }


@dataclass
class RepositoryReport:
    name: str
    path: str
    parts: dict[str, Part]


def entry_label(part: str, entry: dict) -> str:
    if part == PART_PULL_REQUESTS:
        return f"#{entry['number']} {entry['title']}"
    if part == PART_NOT_INSTALLED:
        return f"{entry['commit'][:10]} {entry['subject']}"
    names = entry["branches"] or entry["worktrees"]
    return f"{entry['head'][:10]} {names[0] if names else ''}".rstrip()


def document(reports: list[RepositoryReport]) -> dict:
    repositories = [
        {"name": r.name, "path": r.path, **{p: r.parts[p].as_json() for p in PARTS}} for r in reports
    ]
    aged = [
        (entry["age_seconds"], repo["name"], part, entry_label(part, entry))
        for repo in repositories
        for part in PARTS
        for entry in repo[part]["entries"]
        if entry.get("age_seconds") is not None
    ]
    oldest = None
    if aged:
        age, name, part, label = max(aged, key=lambda item: item[0])
        oldest = {"repository": name, "part": part, "label": label, "age_seconds": age}
    return {"schema_version": SCHEMA_VERSION, "repositories": repositories, "oldest": oldest}


def age_text(seconds: int | None) -> str:
    if seconds is None:
        return "?"
    if seconds >= 86400:
        return f"{seconds // 86400}d {seconds % 86400 // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    return f"{seconds // 60}m"


def _printable(text: str) -> str:
    """One line with no control characters: titles, subjects and names come from
    outside and are printed to a terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _details(part: str, entry: dict) -> list[str]:
    if part == PART_PULL_REQUESTS:
        lines = []
        if entry["waits_for"]:
            lines.append(f"waits for: {', '.join(entry['waits_for'])}")
        lines.extend(f"{what}: unknown, {why}" for what, why in entry["unknown"].items())
        if entry["required_reviewers"]:
            lines.append(f"required reviewers: {', '.join(entry['required_reviewers'])}")
        lines.append(f"head {entry['head']}  {entry['url']}")
        return lines
    if part == PART_NOT_INSTALLED:
        return [f"commit {entry['commit']}"]
    lines = [
        f"head {entry['head']}",
        f"{entry['commits']} commit(s) not on the origin, +{entry['lines_added']} "
        f"-{entry['lines_removed']} lines",
    ]
    lines.extend(f"branch {name}" for name in entry["branches"])
    lines.extend(f"worktree {path}" for path in entry["worktrees"])
    return lines


_TITLES = {
    PART_PULL_REQUESTS: "open pull requests",
    PART_NOT_INSTALLED: "on the default branch, not installed",
    PART_NEVER_PUSHED: "never pushed",
}


def render_text(data: dict) -> str:
    out: list[str] = []
    for repo in data["repositories"]:
        out.append(f"{repo['name']}  ({repo['path']})")
        for part in PARTS:
            body = repo[part]
            if body["state"] == STATE_UNKNOWN:
                out.append(f"  {_TITLES[part]}: unknown, {body['reason']}")
            else:
                out.append(f"  {_TITLES[part]}: {len(body['entries'])}")
            out.extend(f"    note: {note}" for note in body["notes"])
            for entry in body["entries"]:
                out.append(f"    {age_text(entry['age_seconds'])}  {entry_label(part, entry)}")
                out.extend(f"      {line}" for line in _details(part, entry))
    oldest = data["oldest"]
    if oldest is None:
        out.append("oldest of all: nothing listed")
    else:
        out.append(
            f"oldest of all: {age_text(oldest['age_seconds'])}  {oldest['repository']}  "
            f"{_TITLES[oldest['part']]}: {oldest['label']}"
        )
    return "\n".join(_printable(line) for line in out)
