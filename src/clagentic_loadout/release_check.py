"""release_check -- are a release's tag, version, channel and page text in order?

The rules that are the same for every product, as ``judge``, and the command
``clagentic-loadout release-check`` around them. It is given everything it
judges: it asks no host, needs no credential and writes nothing.
``loadout-tag-release`` applies the same ``judge`` before it makes a tag.

This file imports Python's own library and nothing else, and has to stay so: a
release fetches the repository at one commit and starts the file directly on a
machine where no package is installed. That is also why it does not live in
``clagentic_loadout.release``, whose import needs a third-party package.

Exit codes
----------

  0    everything given is in order
  1    usage error: the arguments
  170  not in order; every fault is named
  171  a file that was given cannot be read or is no text
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NOT_IN_ORDER = 170
EXIT_UNREADABLE = 171

#: The longest text a GitHub release page takes, in characters.
DEFAULT_LIMIT = 125_000

#: The word that says an input does not exist.
NONE = "none"

STABLE = "stable"
PRERELEASE = "prerelease"

#: ``last_version`` of ``judge`` when the caller looked and there is no earlier
#: version, which is not the same as not having given one.
NO_EARLIER_VERSION = ""

#: v-prefixed semantic version with an optional dot-separated prerelease. Numeric
#: parts carry no leading zero. Build metadata is not accepted: a tag name with
#: '+' is not a form the release detector reads.
TAG_NAME_RE = re.compile(
    r"\Av(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(-(0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(\.(0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?\Z",
    re.ASCII,
)

#: The lines a tag file holds: a name alone (``git tag -l``), or an object id and
#: a tag ref (``git ls-remote --tags``).
_TAG_LINE_RE = re.compile(
    r"(?:(?:[0-9a-f]{40}|[0-9a-f]{64})\s+refs/tags/(?P<ref>\S+?)(?:\^\{\})?|(?P<name>\S+))\Z"
)

RULE_TAG_FORM = "tag-form"
RULE_TAG_FREE = "tag-free"
RULE_PRODUCT_VERSION = "product-version"
RULE_NEWER = "newer-version"
RULE_CHANNEL = "channel"
RULE_TEXT_LENGTH = "text-length"

_NOT_GIVEN = "nothing was given for it"
_TAG_MALFORMED = "the tag is no version"


class UnreadableInputError(Exception):
    """A file that was given cannot be read, or does not hold text."""


@dataclass(frozen=True)
class Verdict:
    """What ``judge`` found: one (rule, sentence) per fault, the rules it
    checked, and one (rule, reason) per rule it did not check."""

    faults: tuple[tuple[str, str], ...]
    checked: tuple[str, ...]
    not_checked: tuple[tuple[str, str], ...]


def is_version(version: str) -> bool:
    """A semantic version as a tag or a product's file holds it: the v is optional."""
    return TAG_NAME_RE.match(f"v{version.removeprefix('v')}") is not None


def _precedence(version: str) -> tuple:
    """A sort key in the order of semantic versioning. *version* passes is_version."""
    core, _, pre = version.removeprefix("v").partition("-")
    # A number without leading zeros compares by its length, then its digits.
    # int() would refuse one of more than 4300 digits.
    numbers = tuple((len(part), part) for part in core.split("."))
    if not pre:
        return numbers, (1,)
    # Numeric identifiers sort as numbers and before all others; a shorter list
    # that is a prefix of a longer one sorts first, as tuples do.
    identifiers = tuple(
        (0, len(part), part) if part.isdigit() else (1, 0, part) for part in pre.split(".")
    )
    return numbers, (0, identifiers)


def channel_of(version: str) -> str:
    """The channel a version's own form puts it on."""
    return PRERELEASE if "-" in version else STABLE


def newest_of_channel(tags: Iterable[str], channel: str) -> str:
    """The newest version tag of *channel* among *tags*, or NO_EARLIER_VERSION.
    Tags that are no version tags are passed over."""
    versions = [t for t in tags if TAG_NAME_RE.match(t) and channel_of(t) == channel]
    return max(versions, key=_precedence, default=NO_EARLIER_VERSION)


def judge(
    tag: str,
    *,
    product_version: str | None = None,
    channel: str | None = None,
    last_version: str | None = None,
    existing_tags: Collection[str] | None = None,
    text: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> Verdict:
    """Apply every rule something was given for. None means nothing was given.
    *last_version* is a version (see is_version) or NO_EARLIER_VERSION."""
    faults: list[tuple[str, str]] = []
    checked: list[str] = []
    not_checked: list[tuple[str, str]] = []

    well_formed = TAG_NAME_RE.match(tag) is not None
    version = tag.removeprefix("v")

    def rule(name: str, given: object, broken, message, *, reads_tag: bool = False) -> None:
        if reads_tag and not well_formed:
            not_checked.append((name, _TAG_MALFORMED))
        elif given is None:
            not_checked.append((name, _NOT_GIVEN))
        else:
            checked.append(name)
            if broken():
                faults.append((name, message()))

    rule(
        RULE_TAG_FORM,
        tag,
        lambda: not well_formed,
        lambda: f"tag {tag!r} is not a v-prefixed semantic version "
        "(vMAJOR.MINOR.PATCH with an optional -prerelease)",
    )
    rule(
        RULE_TAG_FREE,
        existing_tags,
        lambda: tag in existing_tags,
        lambda: f"tag {tag!r} already exists",
    )
    rule(
        RULE_PRODUCT_VERSION,
        product_version,
        lambda: product_version.removeprefix("v") != version,
        lambda: f"the product's version is {product_version!r}, the tag's is {version!r}",
        reads_tag=True,
    )
    rule(
        RULE_NEWER,
        last_version,
        lambda: last_version != NO_EARLIER_VERSION
        and _precedence(version) <= _precedence(last_version),
        lambda: f"version {version!r} is not newer than {last_version.removeprefix('v')!r}, "
        "the last one of its channel",
        reads_tag=True,
    )
    rule(
        RULE_CHANNEL,
        channel,
        lambda: channel == STABLE and channel_of(version) == PRERELEASE,
        lambda: f"version {version!r} is a prerelease and does not go to the stable channel",
        reads_tag=True,
    )
    rule(
        RULE_TEXT_LENGTH,
        text,
        lambda: len(text) > limit,
        lambda: f"the text is too long: {len(text)} characters, the limit is {limit}",
    )
    return Verdict(tuple(faults), tuple(checked), tuple(not_checked))


def _read(path: str) -> str:
    try:
        # Bytes, so that line ends are counted as they are sent.
        content = Path(path).read_bytes().decode("utf-8")
    except OSError as exc:
        raise UnreadableInputError(f"cannot read {path!r}: {exc.strerror or exc}") from exc
    except UnicodeDecodeError as exc:
        raise UnreadableInputError(f"{path!r} is no UTF-8 text") from exc
    if "\0" in content:
        raise UnreadableInputError(f"{path!r} is no text: it holds a NUL byte")
    return content


def read_text(paths: Sequence[str]) -> str | None:
    """The joined text of *paths*, or None for the single word ``none``.
    Raises ValueError when the word stands beside files."""
    if list(paths) == [NONE]:
        return None
    if NONE in paths:
        raise ValueError(f"--text {NONE} stands alone, not beside files")
    return "".join(_read(path) for path in paths)


def read_tag_list(path: str) -> frozenset[str] | None:
    """The tag names in *path*, one per line, or None for the word ``none``. The
    output of ``git tag -l`` and of ``git ls-remote --tags`` both serve. Any
    other line refuses the file, and so does a file without any name: both are
    what a listing that did not work leaves behind."""
    if path == NONE:
        return None
    names = set()
    for number, line in enumerate(_read(path).splitlines(), start=1):
        if not line.strip():
            continue
        match = _TAG_LINE_RE.match(line.strip())
        if match is None:
            raise UnreadableInputError(
                f"{path!r} is no list of tags: line {number} is neither a tag name "
                "nor a line of git ls-remote --tags"
            )
        names.add(match["ref"] or match["name"])
    if not names:
        raise UnreadableInputError(f"{path!r} names no tag; if there is none, say {NONE}")
    return frozenset(names)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: {message}\n")


class _VersionAction(argparse.Action):
    """Reads the package version only when asked, so that a check imports
    nothing of the package."""

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        if not __package__:
            # Started as a file: the package's parent is not on the path.
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from clagentic_loadout._version import get_version

        print(f"{parser.prog} {get_version()}")
        parser.exit(EXIT_OK)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="clagentic-loadout release-check",
        allow_abbrev=False,
        description=(
            "Say whether a release is in order before its first step that cannot be "
            "taken back. Asks no host, needs no credential, writes nothing. Every "
            f"input has to be given; for what does not exist, give the word {NONE}."
        ),
        epilog=(
            "Without anything installed, from a copy of this repository at one commit:\n"
            "  python3 -I <copy>/src/clagentic_loadout/release_check.py ...\n\n"
            "Exit codes: 0 in order, 1 usage, 170 not in order, 171 a file cannot be "
            "read or is no text."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action=_VersionAction,
        nargs=0,
        help="Show the clagentic-loadout package version and exit.",
    )
    parser.add_argument("--tag", required=True, help="The tag the release will make.")
    parser.add_argument(
        "--product-version",
        required=True,
        help=f"The version in the product's own file, or {NONE} when it has no such file.",
    )
    parser.add_argument(
        "--channel", required=True, choices=(STABLE, PRERELEASE), help="Where the release goes."
    )
    parser.add_argument(
        "--last-version",
        required=True,
        help=f"The last version of that channel, or {NONE} for a first release.",
    )
    parser.add_argument(
        "--existing-tags",
        required=True,
        metavar="FILE",
        help="A file of the tags that exist, one per line (git tag -l or git ls-remote "
        f"--tags), or {NONE}.",
    )
    parser.add_argument(
        "--text",
        required=True,
        action="append",
        metavar="FILE",
        help=f"The text of the release page as a file, or {NONE}. Repeatable; the files "
        "are joined. For a prerelease, give the texts of all prereleases since the last "
        "stable version.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help="Longest text in characters (default: %(default)s, a GitHub release page).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint; returns the exit code."""
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
        for option in ("tag", "product_version", "last_version"):
            if not getattr(args, option):
                parser.error(
                    f"--{option.replace('_', '-')} is empty; for what does not exist, say {NONE}"
                )
        if args.last_version != NONE and not is_version(args.last_version):
            parser.error(f"--last-version {args.last_version!r} is no semantic version")
        if args.limit < 1:
            parser.error("--limit has to be a positive number")
        try:
            text = read_text(args.text)
            existing_tags = read_tag_list(args.existing_tags)
        except ValueError as exc:
            parser.error(str(exc))
    except SystemExit as exc:
        return exc.code
    except UnreadableInputError as exc:
        print(f"release-check: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE

    verdict = judge(
        args.tag,
        product_version=None if args.product_version == NONE else args.product_version,
        channel=args.channel,
        last_version=None if args.last_version == NONE else args.last_version,
        existing_tags=existing_tags,
        text=text,
        limit=args.limit,
    )
    for _rule, message in verdict.faults:
        print(f"release-check: not in order: {message}", file=sys.stderr)
    if not verdict.faults:
        print(f"release-check: in order: {args.tag!r}", file=sys.stderr)
    for rule, reason in verdict.not_checked:
        print(f"release-check: not checked: {rule} ({reason})", file=sys.stderr)
    print(
        json.dumps(
            {
                "in_order": not verdict.faults,
                "tag": args.tag,
                "channel": args.channel,
                "text_length": None if text is None else len(text),
                "limit": args.limit,
                "faults": [{"rule": r, "message": m} for r, m in verdict.faults],
                "checked": list(verdict.checked),
                "not_checked": [{"rule": r, "reason": why} for r, why in verdict.not_checked],
            }
        )
    )
    return EXIT_NOT_IN_ORDER if verdict.faults else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
