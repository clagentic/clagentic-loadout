"""config_show.set_verb -- `clagentic-loadout config set`: write keys of the user config.

  clagentic-loadout config set KEY=VALUE [KEY=VALUE ...] [--check] [--json] [--config-root DIR]

KEY is a dotted path of a top-level section and nested mapping keys; VALUE is
parsed with yaml.safe_load, so a list or mapping is given in YAML flow form and a
bare true or 12 becomes a boolean or a number (quote it for a string). All pairs
are applied in one atomic write; keys not named keep their values. Output names
changed key paths only, never a value.

A write re-serializes the whole file, so YAML comments and formatting are not
kept; the prior bytes are copied to `<file>.bak` (mode 0600) first. The new file
is staged beside the original at mode 0600, fsynced, parsed strictly, compared
with the intended mapping, renamed over the original and read back; a mismatch
restores the prior file. Nothing changed means nothing is written: bytes and
mtime stay, and no backup is made.

Exit codes are in `config_show.exits`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from clagentic_loadout._version import get_version
from clagentic_loadout.config_show import keyedit
from clagentic_loadout.config_show.exits import (
    EXIT_CHECK_CHANGED,
    EXIT_CONFIG_INVALID,
    EXIT_IDENTITY_INVALID,
    EXIT_OK,
    EXIT_USAGE,
    EXIT_WRITE_FAILED,
)
from clagentic_loadout.identity import errors as identity_errors
from clagentic_loadout.identity.config import SECTION as IDENTITY_SECTION
from clagentic_loadout.identity.config import validate_identity_candidate
from clagentic_loadout.transport.provider_config import (
    UserConfigError,
    load_config_file_strict,
    load_user_config_strict,
    user_config_path,
)

BACKUP_SUFFIX = ".bak"
PATH_SOURCE_DEFAULT = "default"
PATH_SOURCE_FLAG = "--config-root"
_PREFIX = "clagentic-loadout config set:"


def add_parser(sub: Any) -> None:
    parser = sub.add_parser(
        "set",
        help="Set keys of the user config file in one atomic write; prints changed key paths, never values.",
    )
    parser.add_argument("--version", action="version", version=f"clagentic-loadout config set {get_version()}")
    parser.add_argument("pairs", nargs="+", metavar="KEY=VALUE", help="Dotted key path and a YAML value.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Print the key paths that would change and exit non-zero if any; write nothing.",
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON object instead of text.")
    parser.add_argument("--config-root", help="Write <DIR>/config.yaml instead of the default user config root.")


def _fail(message: str, code: int) -> int:
    print(f"{_PREFIX} {message}", file=sys.stderr)
    return code


def _render(config: dict) -> str:
    return yaml.safe_dump(config, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _make_dirs(directory: Path) -> None:
    """Create *directory* and any missing ancestor at mode 0700."""
    missing = []
    node = directory
    while not node.exists():
        missing.append(node)
        node = node.parent
    for created in reversed(missing):
        created.mkdir(mode=0o700)
        os.chmod(created, 0o700)


def _write_private(path: Path, data: bytes) -> None:
    """Write *data* to *path* at mode 0600 and fsync it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _stage(path: Path, data: bytes) -> Path:
    """A fsynced 0600 temp file beside *path* holding *data*."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def _restore(path: Path, prior: bytes | None) -> None:
    if prior is None:
        path.unlink(missing_ok=True)
        return
    staged = _stage(path, prior)
    os.replace(staged, path)


def _write_config(root: str | None, path: Path, intended: dict, prior: bytes | None) -> tuple[str | None, str | None]:
    """The atomic write. Returns (backup path, None), or (None, problem)."""
    _make_dirs(path.parent)
    backup = None
    if prior is not None:
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        _write_private(backup, prior)
    staged = _stage(path, _render(intended).encode("utf-8"))
    try:
        candidate = load_config_file_strict(staged)
        if candidate is None or not keyedit.strict_equal(candidate, intended):
            staged.unlink(missing_ok=True)
            return None, "the candidate file does not parse to the intended mapping; nothing was written"
        os.replace(staged, path)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    try:
        read_back = load_user_config_strict(root)
    except UserConfigError:
        read_back = None
    if not keyedit.strict_equal(read_back, intended):
        _restore(path, prior)
        return None, "the file read back differs from the intended mapping; the prior file was restored"
    return (str(backup) if backup else None), None


def run(args: Any) -> int:
    root = args.config_root or None
    path = user_config_path(root)
    path_source = PATH_SOURCE_FLAG if root else PATH_SOURCE_DEFAULT
    try:
        pairs = [keyedit.parse_pair(i, arg) for i, arg in enumerate(args.pairs, start=1)]
        keyedit.check_overlap(pairs)
    except keyedit.PairError as exc:
        return _fail(str(exc), EXIT_USAGE)
    try:
        current = load_user_config_strict(root)
    except UserConfigError as exc:
        return _fail(f"{exc.path}: {exc.detail}", EXIT_CONFIG_INVALID)
    try:
        intended, changed = keyedit.apply_pairs(current, pairs)
    except keyedit.PairError as exc:
        return _fail(str(exc), EXIT_USAGE)
    if keyedit.touches_section(pairs, IDENTITY_SECTION):
        try:
            validate_identity_candidate(intended.get(IDENTITY_SECTION))
        except identity_errors.IdentityError as exc:
            return _fail(keyedit.scrub(str(exc), pairs), EXIT_IDENTITY_INVALID)

    written, backup, code = False, None, EXIT_OK
    if changed and args.check:
        code = EXIT_CHECK_CHANGED
    elif changed:
        try:
            prior = path.read_bytes() if current is not None else None
            backup, problem = _write_config(root, path, intended, prior)
        except (OSError, UserConfigError) as exc:
            return _fail(f"{path}: write failed ({type(exc).__name__}); the prior file is unchanged or restored", EXIT_WRITE_FAILED)
        if problem:
            return _fail(f"{path}: {problem}", EXIT_WRITE_FAILED)
        written = True

    if args.json:
        document = {
            "path": str(path),
            "path_source": path_source,
            "changed": changed,
            "written": written,
            "check": bool(args.check),
            "backup": backup,
        }
        print(json.dumps(document))
    elif not changed:
        print(f"nothing changed in {path}")
    else:
        for key in changed:
            print(f"changed {key}")
        if written:
            print(f"wrote {path}")
    return code
