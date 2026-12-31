"""workfile.verb -- ``clagentic-loadout workfile``.

Keep a working file under a key, so that any process of the same user can
replace, fetch and list it by key and name, and the file ends by itself. A key
is any text. Exit codes are in ``workfile.exits``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from clagentic_loadout._version import get_version
from clagentic_loadout.new_file_out import NewFileError, emit_new_file
from clagentic_loadout.workfile import config, exits
from clagentic_loadout.workfile.store import Entry, FullError, Store, StoreError, UsageError
from clagentic_loadout.workfile.sweep import clear_ended

_PROG = "clagentic-loadout workfile"
_NO_SECRETS = "Do not put secrets here: the files are not encrypted."


class _Refused(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise SystemExit(exits.EXIT_USAGE)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=_PROG,
        allow_abbrev=False,
        description=(
            f"{_PROG} -- keep a working file under a key, replace, fetch and list it by key "
            f"and name, and let it end by itself. {_NO_SECRETS}"
        ),
        epilog=(
            f"Settings, section {config.CONFIG_SECTION!r} of the user config: dir, "
            f"default_days (7), max_days (30), max_total_mb (100). {config.DIR_ENV_VAR} "
            "overrides dir. A KEY or NAME that starts with '-' goes after '--'."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"{_PROG} {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def add(command: str, text: str) -> argparse.ArgumentParser:
        return commands.add_parser(command, help=text, description=text, allow_abbrev=False)

    put = add("put", f"Keep a file, replacing the one of the same key and name. {_NO_SECRETS}")
    put.add_argument("key", metavar="KEY")
    put.add_argument("file", metavar="FILE", help="The file to keep; '-' reads standard input.")
    put.add_argument("--name", help="Name to keep it under. Default: the file name of FILE.")
    put.add_argument("--days", type=int, help="Life in days, from 1 to max_days. Default: default_days.")
    get = add("get", "Write a kept file's bytes to standard output, or to a new file.")
    get.add_argument("key", metavar="KEY")
    get.add_argument("name", metavar="NAME")
    get.add_argument("--out", metavar="NEWFILE", help="Write a new file; an existing one is never replaced.")
    listing = add("list", "List the kept files: key, name, bytes and end.")
    listing.add_argument("key", metavar="KEY", nargs="?")
    listing.add_argument("--json", action="store_true", help="Print one JSON object.")
    remove = add("remove", "Delete one file of a key, or all of them.")
    remove.add_argument("key", metavar="KEY")
    remove.add_argument("name", metavar="NAME", nargs="?")
    add("sweep", "Delete the ended files now. Every other call does this too.")
    return parser


def _utc(seconds: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _record(entry: Entry) -> dict:
    return {"key": entry.key, "name": entry.name, "bytes": entry.size, "ends": _utc(entry.ends)}


def _column(text: str) -> str:
    # A leading quote is quoted too, so no plain text reads as a quoted one.
    return text if text.isprintable() and not text.startswith('"') else json.dumps(text)


def _source(path: str, limit: int) -> bytes:
    """The bytes to keep, read no further than one byte past *limit*."""
    try:
        if path == "-":
            return sys.stdin.buffer.read(limit + 1)
        with open(path, "rb") as handle:
            return handle.read(limit + 1)
    except OSError as exc:
        raise _Refused(exits.EXIT_USAGE, f"cannot read {path!r}: {exc}") from exc


def _put(store: Store, args: argparse.Namespace) -> None:
    settings = store.settings
    days = args.days
    if days is None:
        days = min(settings.default_days, settings.max_days)
    elif not 1 <= days <= settings.max_days:
        raise _Refused(
            exits.EXIT_USAGE,
            f"--days {days} is not from 1 to max_days ({settings.max_days}); nothing was written",
        )
    name = args.name
    if name is None:
        if args.file == "-":
            raise _Refused(exits.EXIT_USAGE, "standard input needs --name")
        name = os.path.basename(args.file)
    data = _source(args.file, settings.max_total_bytes)
    entry = store.put(args.key, name, data, days)
    print(json.dumps({"result": "stored", **_record(entry)}))


def _get(store: Store, args: argparse.Namespace) -> None:
    data = store.read(args.key, args.name)
    if data is None:
        raise _Refused(
            exits.EXIT_NOT_FOUND,
            f"no file {args.name!r} is kept under the key {args.key!r}, or it has ended",
        )
    if args.out is None:
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    emit_new_file(args.out, data)


def _list(store: Store, args: argparse.Namespace) -> None:
    entries = store.entries(args.key)
    if args.json:
        print(json.dumps({"files": [_record(e) for e in entries]}))
        return
    for e in entries:
        print(f"{_column(e.key)}\t{_column(e.name)}\t{e.size}\t{_utc(e.ends)}")


def _remove(store: Store, args: argparse.Namespace) -> None:
    print(json.dumps({"result": "removed", "removed": store.remove(args.key, args.name)}))


def _sweep(store: Store, args: argparse.Namespace) -> None:
    result = store.sweep()
    print(json.dumps({"result": "swept", "removed": result.removed}))
    if result.failed:
        raise _Refused(exits.EXIT_STORE, "could not be removed: " + "; ".join(result.failed))


_COMMANDS = {"put": _put, "get": _get, "list": _list, "remove": _remove, "sweep": _sweep}
#: put sweeps under its own lock and sweep is one; the rest clear ended files first.
_CLEAR_FIRST = ("get", "list", "remove")


def main(argv: list[str] | None = None) -> int:
    """Returns the exit code."""
    try:
        args = _build_arg_parser().parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return exc.code
    try:
        store = Store(config.load())
        if args.command in _CLEAR_FIRST:
            clear_ended()
        _COMMANDS[args.command](store, args)
        return exits.EXIT_OK
    except _Refused as exc:
        code, message = exc.code, exc
    except UsageError as exc:
        code, message = exits.EXIT_USAGE, exc
    except FullError as exc:
        code, message = exits.EXIT_FULL, exc
    except StoreError as exc:
        code, message = exits.EXIT_STORE, exc
    except config.ConfigInvalidError as exc:
        code, message = exits.EXIT_CONFIG, exc
    except NewFileError as exc:
        code, message = exits.EXIT_OUT_FILE, exc
    print(f"{_PROG}: {message}", file=sys.stderr)
    return code
