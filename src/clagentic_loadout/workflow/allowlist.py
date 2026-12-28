"""workflow.allowlist -- the ``workflow_dispatch`` list of a repo config.

    workflow_dispatch:
      - workflow: release.yml
        refs: [main]

Matching is exact on both fields: no globs, no prefixes. The list is read from
the config file inside the checkout only, never from a directory above it and
never from the legacy path. No message here quotes the YAML reader's own text.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from clagentic_loadout.repo_config import DEFAULT_CONFIG_RELATIVE_PATH

CONFIG_KEY = "workflow_dispatch"

#: A file name, never a path: it becomes one segment of the request URL.
WORKFLOW_FILE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml\Z")


class AllowlistError(ValueError):
    """The list is malformed or cannot be read."""


def parse_allowlist(value: object, source: str) -> dict[str, frozenset[str]]:
    """Workflow file name -> listed refs, from the value of the key in *source*."""
    if not isinstance(value, list):
        raise AllowlistError(f"{source}: {CONFIG_KEY} must be a list")
    listed: dict[str, frozenset[str]] = {}
    for index, entry in enumerate(value):
        where = f"{source}: {CONFIG_KEY}[{index}]"
        if not isinstance(entry, dict) or set(entry) != {"workflow", "refs"}:
            raise AllowlistError(f"{where} must be a mapping of exactly 'workflow' and 'refs'")
        workflow, refs = entry["workflow"], entry["refs"]
        if not isinstance(workflow, str) or not WORKFLOW_FILE_RE.match(workflow):
            raise AllowlistError(f"{where}.workflow must be a workflow file name, with no path")
        if not isinstance(refs, list) or not refs or not all(
            isinstance(ref, str) and ref for ref in refs
        ):
            raise AllowlistError(f"{where}.refs must be a non-empty list of ref names")
        listed[workflow] = listed.get(workflow, frozenset()) | frozenset(refs)
    return listed


def read_allowlist(top_level: str) -> tuple[Path, dict[str, frozenset[str]]]:
    """The config path of the checkout at *top_level* and what it lists. An empty
    result means nothing is enabled: no file, no key, or an empty list."""
    path = Path(top_level) / DEFAULT_CONFIG_RELATIVE_PATH
    if not path.exists():
        return path, {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise AllowlistError(f"{path} could not be read as YAML") from None
    if raw is None:
        return path, {}
    if not isinstance(raw, dict):
        raise AllowlistError(f"{path} is not a mapping of sections")
    if CONFIG_KEY not in raw:
        return path, {}
    return path, parse_allowlist(raw[CONFIG_KEY], str(path))
