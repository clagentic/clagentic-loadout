"""config_show.verb -- `clagentic-loadout config show`: the effective user-level config.

  clagentic-loadout config show [--section NAME] [--json] [--config-root DIR]

`show` prints the user-level config file loadout reads (the path the shared
resolver in transport.provider_config gives, named in the output), whole or one
section. Secret-bearing values are masked: each section's owner declares which
of its keys can carry a secret, every other string goes through the shared push
redaction, and every leaf of a section loadout does not own is masked. The output
lists every masked key path. The verb writes nothing and has no unmasked mode.

Output is YAML in the file's own key order, or with --json one object:
{path, path_source, present, sections | section, masked_paths}. With --section the
`section` member holds that one section, keyed by its name.

Exit codes:

  0   ok (an absent file is reported as absent and is ok)
  1   usage error
  82  config_invalid: the file cannot be read, does not parse, or its top level is
      not a mapping; the path and the problem are named on stderr and nothing is
      printed as an empty config
  83  section_not_found: --section names a section the file does not have; the
      sections present are listed on stderr

`config set` shares this module's parser and codes (see config_show.set_verb and
config_show.exits).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from clagentic_loadout._version import get_version
from clagentic_loadout.config_show import set_verb
from clagentic_loadout.config_show.exits import (
    EXIT_CONFIG_INVALID,
    EXIT_OK,
    EXIT_SECTION_NOT_FOUND,
    EXIT_USAGE,
)
from clagentic_loadout.config_show.masking import mask_section
from clagentic_loadout.config_show.registry import secret_keys_by_section
from clagentic_loadout.transport.provider_config import (
    UserConfigError,
    load_user_config_strict,
    user_config_path,
)

PATH_SOURCE_DEFAULT = "default"
PATH_SOURCE_FLAG = "--config-root"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clagentic-loadout config",
        description="Show the user-level config file loadout reads, with secrets masked (show), or set keys in it (set).",
    )
    parser.add_argument("--version", action="version", version=f"clagentic-loadout config {get_version()}")
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser(
        "show",
        help="Print the effective user config file, whole or one section, secret values masked.",
    )
    show.add_argument("--version", action="version", version=f"clagentic-loadout config show {get_version()}")
    show.add_argument("--section",help="Print only this top-level section.")
    show.add_argument("--json", action="store_true", help="Print one JSON object instead of YAML.")
    show.add_argument(
        "--config-root",
        help="Read <DIR>/config.yaml instead of the default user config root.",
    )
    set_verb.add_parser(sub)
    return parser


def _document(
    path: Path, path_source: str, config: dict | None, section: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """The output document, or (None, message) when *section* is not in the file."""
    owners = secret_keys_by_section()
    document: dict[str, Any] = {"path": str(path), "path_source": path_source, "present": config is not None}
    if config is None:
        document["sections" if section is None else "section"] = {}
        document["masked_paths"] = []
        return document, None
    names = [str(name) for name in config]
    if section is not None and section not in names:
        present = ", ".join(names) if names else "(none)"
        return None, f"no section {section!r} in {path}; sections present: {present}"
    shown: dict[str, Any] = {}
    masked_paths: list[str] = []
    for key, value in config.items():
        name = str(key)
        if section is not None and name != section:
            continue
        shown[name], masked = mask_section(name, value, owners.get(name))
        masked_paths.extend(masked)
    document["sections" if section is None else "section"] = shown
    document["masked_paths"] = masked_paths
    return document, None


def render(document: dict[str, Any], *, as_json: bool) -> str:
    if as_json:
        return json.dumps(document, default=str)
    return yaml.safe_dump(document, sort_keys=False, default_flow_style=False).rstrip("\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns the process exit code."""
    if argv is None:
        argv = sys.argv[1:]
    try:
        args = _build_arg_parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    if args.command == "set":
        return set_verb.run(args)
    root = args.config_root
    path_source = PATH_SOURCE_FLAG if root else PATH_SOURCE_DEFAULT
    path = user_config_path(root or None)
    try:
        config = load_user_config_strict(root or None)
    except UserConfigError as exc:
        print(f"clagentic-loadout config: {exc.path}: {exc.detail}", file=sys.stderr)
        return EXIT_CONFIG_INVALID
    document, problem = _document(path, path_source, config, args.section)
    if document is None:
        print(f"clagentic-loadout config: {problem}", file=sys.stderr)
        return EXIT_SECTION_NOT_FOUND
    print(render(document, as_json=args.json))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
