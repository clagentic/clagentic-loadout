"""issue_lookup -- which issue belongs to a work item, asked of a command the
user names.

    issue_lookup:
      command: [<argv>, ..., "{task_id}", ...]   # run without a shell
      field: item.issue                          # dotted path in its JSON answer
      timeout_seconds: 10                        # at most 60

Off unless set. Only the user-level config file is read: a repository must not
be able to name a command that these verbs then run. A file that does not parse
is reported when its text names the section; otherwise, and when it cannot be
read at all, the lookup is off, so nobody who never set it is stopped by it.

No message built here holds the command's arguments, its output or the work
item: arguments and output may carry a secret, and a work item is not for
publishing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

from clagentic_loadout.numeric_validation import is_finite_positive_number
from clagentic_loadout.process_tree import run_to_tail
from clagentic_loadout.push.issue_link import IssueRef, RepoRef, in_repository, parse_issue_value, parse_task_trailer
from clagentic_loadout.repo_config import DEFAULT_CONFIG_RELATIVE_PATH, LEGACY_CONFIG_RELATIVE_PATH
from clagentic_loadout.transport.credential_provider import GIT_HOST_TOKEN_ENV_KEY, command_label
from clagentic_loadout.transport.provider_config import (
    UserConfigError,
    load_user_config_strict,
    user_config_path,
)

CONFIG_SECTION = "issue_lookup"
KEY_COMMAND = "command"
KEY_FIELD = "field"
KEY_TIMEOUT = "timeout_seconds"
CONFIG_SECRET_KEYS = (
    {
        "section": CONFIG_SECTION,
        "reason": "lookup command argv after argv[0] can carry a secret",
        "argv_paths": (KEY_COMMAND,),
    },
)

WORK_ITEM_PLACEHOLDER = "{task_id}"
DEFAULT_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 60
OUTPUT_LIMIT_BYTES = 1024 * 1024
#: The section's key at the start of a line, plain or quoted.
_SECTION_LINE_RE = re.compile(rf"(?m)^[\"']?{CONFIG_SECTION}\b")
_WORK_ITEM_RE = re.compile(r"(?!-)[A-Za-z0-9._#/-]{1,128}")

STATUS_ISSUE = "issue"
STATUS_NO_ISSUE = "no_issue"
STATUS_OTHER_REPOSITORY = "other_repository"
STATUS_NO_WORK_ITEM = "no_work_item"
STATUS_LOOKUP_FAILED = "lookup_failed"
#: Statuses a verb sets on what it did with the link.
STATUS_ADDED = "added"
STATUS_PRESENT = "present"
STATUS_NOT_WRITTEN = "not_written"

_TEXTS = {
    STATUS_NO_ISSUE: "the work item has no issue; nothing is added",
    STATUS_OTHER_REPOSITORY: "the work item's issue is in another repository; nothing is added",
    STATUS_NO_WORK_ITEM: "no work item is named, so no issue is looked up",
    STATUS_LOOKUP_FAILED: "the issue lookup failed",
    STATUS_ADDED: "the closing link was added to the pull request",
    STATUS_PRESENT: "the pull request holds the closing link",
    STATUS_NOT_WRITTEN: "the closing link could not be written",
}


class LookupFailed(Exception):
    """The setting cannot be used, or the command gave no usable answer."""


@dataclass(frozen=True)
class Settings:
    command: tuple[str, ...]
    field: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


@dataclass(frozen=True)
class Finding:
    """What was found out, or done, about a pull request's issue."""

    status: str
    issue: int | None = None
    reason: str = ""

    def text(self) -> str:
        number = f" (#{self.issue})" if self.issue is not None else ""
        reason = f": {self.reason}" if self.reason else ""
        return f"{_TEXTS.get(self.status, self.status)}{number}{reason}"

    def as_dict(self) -> dict:
        result: dict = {"status": self.status}
        if self.issue is not None:
            result["issue"] = self.issue
        if self.reason:
            result["reason"] = self.reason
        return result


def load_settings(config_root: str | Path | None = None) -> Settings | None:
    """The setting, or None when the lookup is off: no file, a section that is
    absent, null or an empty mapping, a file that cannot be read, or one that
    does not parse and does not name the section.

    Raises LookupFailed, naming the key."""
    path = user_config_path(config_root)
    try:
        raw = load_user_config_strict(config_root)
    except (ValueError, RecursionError) as exc:
        if not _names_the_section(path):
            return None
        # The parser raises a plain ValueError for a value it cannot build, such
        # as a date that does not exist; its text would quote the file.
        detail = str(exc) if isinstance(exc, UserConfigError) else f"{path}: a value in it cannot be read"
        raise LookupFailed(f"the user config cannot be used: {detail}") from None
    section = (raw or {}).get(CONFIG_SECTION)
    if section is None or section == {}:
        return None
    where = f"{path}: {CONFIG_SECTION}"
    if not isinstance(section, dict):
        raise LookupFailed(f"{where} must be a mapping")
    unknown = sorted(str(key) for key in set(section) - {KEY_COMMAND, KEY_FIELD, KEY_TIMEOUT})
    if unknown:
        raise LookupFailed(f"{where} has unknown keys {unknown}")
    command = section.get(KEY_COMMAND)
    if (
        not isinstance(command, list)
        or not all(isinstance(part, str) and part and "\0" not in part for part in command)
        or command.count(WORK_ITEM_PLACEHOLDER) != 1
        or command[0] == WORK_ITEM_PLACEHOLDER
    ):
        raise LookupFailed(
            f"{where}.{KEY_COMMAND} must be a list of strings, the executable first and one "
            f"element after it exactly {WORK_ITEM_PLACEHOLDER}"
        )
    field = section.get(KEY_FIELD)
    if not isinstance(field, str) or not all(field.split(".")):
        raise LookupFailed(f"{where}.{KEY_FIELD} must be a dotted path of keys")
    timeout = section.get(KEY_TIMEOUT, DEFAULT_TIMEOUT_SECONDS)
    if not is_finite_positive_number(timeout) or timeout > MAX_TIMEOUT_SECONDS:
        raise LookupFailed(
            f"{where}.{KEY_TIMEOUT} must be a number above 0 and at most {MAX_TIMEOUT_SECONDS}"
        )
    return Settings(tuple(command), field, timeout)


def _names_the_section(path: Path) -> bool:
    """True when a line of the file starts with the section's key. False for a
    file that cannot be read as text."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False
    return _SECTION_LINE_RE.search(text) is not None


def repo_config_warnings(repo_root: str | Path | None) -> list[str]:
    """A warning for each config file of the repository that holds the section."""
    if not repo_root:
        return []
    warnings = []
    for relative in (DEFAULT_CONFIG_RELATIVE_PATH, LEGACY_CONFIG_RELATIVE_PATH):
        try:
            raw = yaml.safe_load((Path(repo_root) / relative).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError, yaml.YAMLError):
            continue
        if isinstance(raw, dict) and CONFIG_SECTION in raw:
            warnings.append(
                f"WARNING -- the {CONFIG_SECTION} section in the repository's {relative} is not "
                f"read; only the user-level config is."
            )
    return warnings


def choose_work_item(*sources: str | None, body: str = "") -> str | None:
    """The work item to look up: the first of *sources* that is given, else the
    Task line of *body*. None when there is none, or it has a shape that is not
    handed to a command."""
    named = next((source for source in sources if source), None) or parse_task_trailer(body)
    return named if named and _WORK_ITEM_RE.fullmatch(named) else None


def _answer(settings: Settings, work_item: str, hidden: Sequence[str]) -> IssueRef | None:
    """One run of the command. None is the answer 'no issue'."""
    argv = [work_item if part == WORK_ITEM_PLACEHOLDER else part for part in settings.command]
    label = command_label(settings.command)
    env = {
        name: value
        for name, value in os.environ.items()
        if name != GIT_HOST_TOKEN_ENV_KEY and not any(token and token in value for token in hidden)
    }
    # Every failure is raised outside its except block, so the caught
    # exception, whose text holds the whole command, is not chained to it.
    failure = ""
    try:
        with tempfile.TemporaryDirectory(prefix="loadout-issue-lookup-") as neutral:
            code, out = run_to_tail(
                argv, timeout=settings.timeout_seconds, limit=OUTPUT_LIMIT_BYTES, cwd=neutral, env=env
            )
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        failure = f"could not be started: {reason}"
    except subprocess.TimeoutExpired:
        failure = f"did not finish in {settings.timeout_seconds} seconds"
    if failure:
        raise LookupFailed(f"the command {label} {failure}")
    if code != 0:
        raise LookupFailed(f"the command {label} exited {code}")
    data = out.value()
    if out.dropped:
        raise LookupFailed(f"the command {label} printed more than {OUTPUT_LIMIT_BYTES} bytes")
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise LookupFailed(f"the command {label} printed no JSON object")
    for key in settings.field.split("."):
        if not isinstance(value, dict) or key not in value:
            raise LookupFailed(f"the answer has no field {settings.field!r}")
        value = value[key]
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    issue = parse_issue_value(value)
    if issue is None:
        raise LookupFailed(f"the field {settings.field!r} of the answer holds no issue")
    return issue


def find_issue(
    settings: Settings,
    work_item: str | None,
    repo: RepoRef,
    *,
    hidden: Sequence[str] = (),
    attempts: int = 1,
    pause_seconds: float = 0,
    sleep: Callable[[float], None] = time.sleep,
) -> Finding:
    """Look *work_item* up, up to *attempts* times until the command answers.
    *hidden* are tokens the caller resolved: no variable holding one reaches
    the command."""
    if work_item is None:
        return Finding(STATUS_NO_WORK_ITEM)
    for attempt in range(attempts):
        if attempt:
            sleep(pause_seconds)
        try:
            issue = _answer(settings, work_item, hidden)
        except LookupFailed as exc:
            reason = str(exc)
            continue
        if issue is None:
            return Finding(STATUS_NO_ISSUE)
        if not in_repository(issue, repo):
            return Finding(STATUS_OTHER_REPOSITORY)
        return Finding(STATUS_ISSUE, issue.number)
    return Finding(STATUS_LOOKUP_FAILED, reason=reason)
