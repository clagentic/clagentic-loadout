"""spec.verb -- `loadout-spec`: create, seal and read the standard spec.

  loadout-spec new  --role ROLE [--repo-path DIR] [--ref REV] [--repo NAME] [--groups-file FILE]
                    [--consumers-file FILE] [--path GLOB]... [--element NAME]... [--symbol SYMBOL]...
                    [--removed-at REV] [--supersedes HASH] [--from-review COMMENT_ID]... [--out FILE]
  loadout-spec seal --file FILE [--repo-path DIR] [--head SHA]
  loadout-spec show HASH [--chain | [--out FILE] [--field NAME]...]

`new` writes a draft for ROLE: the sections the repo profile can fill (the class
rules, the declared test commands and the profile completeness items) are filled
from it, the group rules from the groups file (for every role; see rules.applying),
and every other section is present and empty. A groups problem leaves the group
rules empty with a note and never changes the exit code. When --path or --element names what the change touches, the
consumers are filled from the consumer map (interface.consumers), each with a placeholder disposition for the author
to replace; an unavailable map leaves the section empty with a note, again without changing the exit code. --path also
fills an impact section: the files and test files that import each matching Python file, from the tree at --ref read
through git objects (see spec.impact); a path in another language is listed as not computed. Each --symbol fills a
call-sites section: every place that refers to a function, export or verb, from the same tree, each with an empty
disposition for the author to fill (see spec.call_sites). --removed-at REV fills a removal ledger section: each test
case, public symbol and verb removed between the merge base of --ref and REV, and REV, with an empty disposition (see
spec.removals). The draft
is an ordinary file for the author to edit. With --supersedes it starts from a sealed spec instead, which is the only
way to change one.

The draft also carries a remedy section and a guidance section. Each --from-review
COMMENT_ID names a posted review: its review record is read through the review
records reader and every open blocking finding becomes a remedy entry (id, rule,
file, line, fingerprint, the reviewer's defect_class and class_fix kept as reviewer
text, an empty decision of fix_shared, fix_here or decline, and an empty list of
sites). Without --from-review, or with records that hold no blocking finding, the
section is empty and says so; a comment id with no usable record is a warning that
names it. The guidance section is the text the profile brief prints for a build role.

`seal` validates a finished draft, binds it to a branch head (--head, or the head
of the repository at --repo-path), stores it as a content-addressed artifact under
the specs root, and prints its hash with the copy to put in the pull request body.
The copy is one JSON object holding the spec hash, the acceptance criteria and the
scope: what `show HASH --field acceptance_criteria --field scope` prints. The stored
artifact is the record of the whole spec. The sections the repo profile fills (class rules,
declared test commands, profile completeness) are taken from the profile of --repo-path
at the bound head: a draft section that differs is replaced and named on stderr, the
author's test plan is kept, and an invalid profile leaves the draft's sections with one
notice (a head that is not a commit of --repo-path leaves them as they are). A document that already carries a seal is
refused: no verb edits a sealed spec in place. Remedy entries with no decision are
listed (stderr, and ``remedy_undecided`` in the output) and the seal still succeeds. So
are call sites with no disposition (stderr, and ``call_sites_undisposed`` in the output) and
removal ledger lines with no disposition (stderr, and ``removal_ledger_undisposed``).

`show` prints the sealed spec stored under HASH, byte for byte, after recomputing
the hash and refusing a file that does not match its name. With --chain it prints
the hashes of the seals HASH supersedes instead. A large spec does not fit a caller's
read of standard output: --out FILE writes the stored bytes to a new file (never replacing
one) and prints one JSON line naming it, and each --field NAME prints only ``spec_hash``
and that top-level field. --out with --field writes the field object. --chain cannot be
combined with --out or --field. Without them the output is unchanged.

The specs root is resolved as in spec.store: the CLAGENTIC_LOADOUT_SPECS_DIR
environment variable, the user-level ``specs.dir`` setting, then the default under
the user config root. A root inside the repository under review is refused.

The verb binds no caller and mints no credential; the role is the author's own
statement, kept in the sealed record. A sealed spec is protected from the verbs,
not from a process that can write the specs root as the same user.

Exit codes (the reserved range for this verb):

  0   ok
  1   usage error
  3   the specs root cannot be used or read
  50  no sealed spec has that hash
  51  a stored file is not the spec its name says (hash mismatch or invalid)
  52  the draft is not a complete, valid spec
  53  refused: the document is already sealed, or the supersession is not the
      same role's
  54  the repo profile is invalid
  55  a file or the repository could not be read or written
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from clagentic_loadout._version import get_version
from clagentic_loadout.artifact_store import RootUnreadableError, StoreError
from clagentic_loadout.git_origin import OriginBindingError, read_origin_target
from clagentic_loadout.interface.consumers import consumers_of, locate_consumers
from clagentic_loadout.interface.notice import draft_items
from clagentic_loadout.new_file_out import NewFileError, emit_new_file
from clagentic_loadout.review.policy_source import PROFILE_INVALID, PROFILE_MISSING, PROFILE_PATH
from clagentic_loadout.review.profile_brief import (
    ProfileReadError,
    ProfileSnapshot,
    completeness_of,
    profile_brief,
    read_snapshot,
)
from clagentic_loadout.review.repo_profile import RepoProfile
from clagentic_loadout.rules.applying import (
    applying_group_rules,
    format_rule_item,
    groups_file_of_source,
    source_label,
)
from clagentic_loadout.rules import groups as gr
from clagentic_loadout.rules.groups import GroupsFileError
from clagentic_loadout.merge.guidance_section import builder_guidance
from clagentic_loadout.spec import call_sites as call_sites_mod
from clagentic_loadout.spec import impact as impact_mod
from clagentic_loadout.spec import model
from clagentic_loadout.review.policy_reader import GitPolicyReader, PolicyReadError
from clagentic_loadout.spec import removals as removals_mod
from clagentic_loadout.spec import remedy as remedy_mod
from clagentic_loadout.spec import store as spec_store
from clagentic_loadout.spec.repo_roots import git_output as _git_output
from clagentic_loadout.spec.repo_roots import untrusted_roots as _untrusted_roots
from clagentic_loadout.verdict_record.record import is_full_sha, utc_timestamp
from clagentic_loadout.verdict_record.review_record import review_records_root

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_STORE_UNUSABLE = 3
EXIT_NOT_FOUND = 50
EXIT_STORED_INVALID = 51
EXIT_DRAFT_INVALID = 52
EXIT_REFUSED = 53
EXIT_PROFILE_INVALID = 54
EXIT_IO_FAILED = 55

GUIDANCE_SOURCE = "profile brief, build role"
_BODY_COPY_FIELDS = ("acceptance_criteria", "scope")
_MAX_DRAFT_BYTES = 1024 * 1024


class SpecVerbError(Exception):
    """A failure that ends the verb with a specific exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loadout-spec",
        description=(
            "loadout-spec -- the standard spec. `new` writes a draft for a role with the "
            "sections the repo profile can fill already filled, `seal` stores a finished "
            "draft as a content-addressed artifact bound to a branch head and prints its "
            "hash and the pull request body copy (the spec hash, acceptance_criteria and "
            "scope), and `show` prints a sealed spec by hash "
            "after verifying it. A sealed spec is never edited: a change is a new draft "
            "that supersedes it, sealed again."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  loadout-spec new --role some-role --repo-path . --out spec.json\n"
            "  loadout-spec seal --file spec.json --repo-path .\n"
            "  loadout-spec show <64-character spec hash>\n"
            "  loadout-spec new --role some-role --supersedes <spec hash> --from-review <comment id> --out spec-2.json\n"
            "\n"
            "Exit codes: 0 ok, 1 usage, 3 specs root unusable, 50 no such spec, 51 stored "
            "spec invalid, 52 draft invalid, 53 refused, 54 repo profile invalid, 55 file or "
            "repository unreadable."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"loadout-spec {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser(
        "new",
        help="Write a draft spec for a role.",
        description="Write a draft spec as JSON. The class rules, the declared test "
        "commands and the profile completeness items are filled from the repo profile, and "
        "the group rules from the groups file; every other section is present and empty. A "
        "problem with the groups file leaves the group rules empty with a note and never "
        "stops the draft.",
    )
    new.add_argument("--role", required=True, help="The role authoring the spec, an opaque key.")
    new.add_argument(
        "--repo-path", default=".", help="Repository whose profile fills the draft (default: the current directory)."
    )
    new.add_argument(
        "--ref",
        default=None,
        help="Read the repo profile, and the tree the impact section is computed from, at this "
        "revision instead of the working tree.",
    )
    new.add_argument(
        "--repo",
        default=None,
        help="Repository name for group rules (default: the name of the origin of --repo-path).",
    )
    new.add_argument(
        "--groups-file",
        default=None,
        help="The groups file for group rules; see `loadout-rules --help` for the other sources.",
    )
    new.add_argument(
        "--consumers-file",
        default=None,
        help="The consumer map for the consumers section; see `loadout-interface --help` for "
        "the other sources.",
    )
    new.add_argument(
        "--path",
        action="append",
        default=[],
        metavar="GLOB",
        help="A glob over the files the change touches; the consumers section is filled from the "
        "consumer map for it, and the impact section lists the files and tests that import each "
        "match at --ref (Python, and JavaScript: .js .jsx .mjs .cjs). May be repeated.",
    )
    new.add_argument(
        "--element",
        action="append",
        default=[],
        metavar="NAME",
        help="An interface element the change touches, such as a verb; the consumers section is "
        "filled from the consumer map for it. May be repeated.",
    )
    new.add_argument(
        "--symbol",
        action="append",
        default=[],
        metavar="SYMBOL",
        help="A function, export or verb the change touches: '<path>::<name>' for a Python "
        "top-level function or class or a JavaScript exported name defined in <path>, or a bare "
        "name for a command-line verb. The call-sites section lists every reference to it at "
        "--ref, each with an empty disposition for the author to fill. May be repeated.",
    )
    new.add_argument(
        "--removed-at",
        default=None,
        metavar="REV",
        help="Fill the removal ledger with the test cases, public symbols and command-line verbs "
        "removed between the merge base of --ref (default HEAD) and REV, and REV, each with an "
        "empty disposition for the author to fill. Lines the draft already holds keep their "
        "disposition. Without it the section is left as the draft holds it.",
    )
    new.add_argument(
        "--supersedes",
        default=None,
        metavar="HASH",
        help="Start from this sealed spec (same role) and name it in the draft's supersedes.",
    )
    new.add_argument(
        "--from-review",
        action="append",
        default=[],
        metavar="COMMENT_ID",
        help="The comment id of a posted review: each open blocking finding of its review "
        "record becomes a remedy entry with an empty decision. A comment id with no usable "
        "record is a warning and the draft is still written. May be repeated.",
    )
    new.add_argument(
        "--out",
        default=None,
        help="Write the draft to this new file instead of standard output. An existing file is never replaced.",
    )

    seal = sub.add_parser(
        "seal",
        help="Seal a finished draft.",
        description="Validate a draft, bind it to a branch head, store it as an artifact, "
        "and print its hash and the pull request body copy as one JSON object. The copy "
        "holds the spec hash, acceptance_criteria and scope.",
    )
    seal.add_argument("--file", required=True, help="The finished draft (JSON).")
    seal.add_argument(
        "--repo-path",
        default=".",
        help="The repository under review: the default source of --head, and a location the "
        "specs root may not be inside (default: the current directory).",
    )
    seal.add_argument(
        "--head",
        default=None,
        help="Full commit sha to bind the spec to (default: the head of --repo-path).",
    )

    show = sub.add_parser(
        "show",
        help="Print a sealed spec by hash.",
        description="Print the sealed spec stored under HASH, byte for byte, after verifying it.",
    )
    show.add_argument("spec_hash", metavar="HASH", help="The spec hash, as printed by seal.")
    show.add_argument(
        "--chain",
        action="store_true",
        help="Print the hashes of the seals HASH supersedes, newest first, as JSON.",
    )
    show.add_argument(
        "--out",
        default=None,
        help="Write the output (the stored bytes, or the --field object) to this new file and "
        "print one JSON line naming it. An existing file is never replaced.",
    )
    show.add_argument(
        "--field",
        action="append",
        default=[],
        metavar="NAME",
        help="Print only spec_hash and this top-level field of the spec, as JSON. May be "
        "repeated. An unknown name is a usage error that lists the spec's fields.",
    )
    show.add_argument(
        "--repo-path",
        default=None,
        help="A repository the specs root may not be inside.",
    )
    return parser


def _store_error_code(exc: StoreError) -> int:
    if isinstance(exc, spec_store.SpecNotFoundError):
        return EXIT_NOT_FOUND
    if isinstance(exc, spec_store.SpecInvalidError):
        return EXIT_STORED_INVALID
    return EXIT_STORE_UNUSABLE


def _load(root: Path, spec_hash: str, untrusted: tuple[Path, ...]) -> spec_store.StoredSpec:
    if not model.is_spec_hash(spec_hash):
        raise SpecVerbError(
            f"{spec_hash!r} is not a spec hash (expected 64 lowercase hex digits)", EXIT_USAGE
        )
    try:
        return spec_store.load_sealed(root, spec_hash, untrusted_roots=untrusted)
    except StoreError as exc:
        raise SpecVerbError(str(exc), _store_error_code(exc)) from exc


_ABSENT_PROFILE_REASONS = ("no repo profile", "the repo profile was not read")
_PROFILE_SECTIONS = ("class_rules", "test_plan", "profile_completeness")


def _with_profile_sections(
    draft: dict[str, object],
    snapshot: ProfileSnapshot,
    repo_path: str,
    now: dt.datetime | None,
) -> dict[str, object]:
    """*draft* with the sections the repo profile fills (class rules, declared test
    commands, profile completeness) set from *snapshot*. The one path `new` and
    `seal` share, so the two cannot disagree about what a profile fills."""
    if snapshot.profile is not None:
        draft = model.apply_brief(draft, profile_brief(snapshot.profile), absent_note="")
    else:
        reason = _ABSENT_PROFILE_REASONS[0 if snapshot.state == PROFILE_MISSING else 1]
        draft = model.apply_brief(
            draft, None, absent_note=f"{reason} at {PROFILE_PATH} in {repo_path!r}"
        )
    items = completeness_of(snapshot, now=now)
    return model.apply_completeness(draft, [item.render() for item in items])


def _is_authored_test_note(note: object) -> bool:
    """Whether a draft's test plan note was written by its author rather than
    derived from the profile (the absent-profile note or the no-commands note)."""
    if not isinstance(note, str) or not note or note == model.NO_DECLARED_TESTS_NOTE:
        return False
    return not any(note.startswith(f"{reason} at {PROFILE_PATH}") for reason in _ABSENT_PROFILE_REASONS)


def _seal_profile_sections(
    draft: object, repo_path: str, head: str, now: dt.datetime | None
) -> object:
    """*draft* with its profile-derived sections taken from the profile of
    *repo_path* at *head*, so a draft made in another directory cannot seal
    sections of a repository it was not made for. The authored test plan and
    an authored note are kept. Each section that differs is replaced and named on
    stderr; one that matches is left untouched. An invalid profile leaves the draft's
    sections as they are, with one notice; a head that is not a commit of
    *repo_path* leaves them silently."""
    plan_holder = draft.get("test_plan") if isinstance(draft, dict) else None
    if not isinstance(plan_holder, dict) or "plan" not in plan_holder:
        return draft  # not a spec draft: sealing refuses it with its own message
    where = f"the repo profile of {repo_path!r} at {head}"
    try:
        snapshot = read_snapshot(repo_path, head)
    except ProfileReadError:
        # A head that is not a commit of --repo-path (a caller sealing for a head it
        # holds elsewhere) has no profile to read; the draft stands, as it always has.
        return draft
    if snapshot.state == PROFILE_INVALID:
        print(
            f"loadout-spec: the profile sections are kept as the draft has them: {where} is "
            f"invalid: {snapshot.problem}",
            file=sys.stderr,
        )
        return draft
    try:
        fresh = _with_profile_sections(draft, snapshot, repo_path, now)
    except (KeyError, TypeError):
        return draft  # a malformed section: sealing refuses it with its own message
    if _is_authored_test_note(plan_holder.get("note")):
        fresh["test_plan"]["note"] = plan_holder["note"]
    sealed_draft = dict(draft)
    for section in _PROFILE_SECTIONS:
        if fresh[section] != draft.get(section):
            sealed_draft[section] = fresh[section]
            print(
                f"loadout-spec: the draft's {section} differed from {where}; re-derived from it",
                file=sys.stderr,
            )
    return _seal_group_rules(sealed_draft, repo_path, snapshot.profile, where)


def _seal_group_rules(
    draft: dict[str, object], repo_path: str, profile: RepoProfile | None, where: str
) -> dict[str, object]:
    """*draft* with its group rules re-derived for *repo_path* through the path
    `new` uses: the groups file is the one the draft's source names, the
    repository is the origin of *repo_path*, the class is that of *profile*. The
    draft's own source label is kept so a matching section seals unchanged. A draft
    with no source, or any failure to re-derive, keeps the section (at most one
    notice); a groups problem never stops a seal."""
    section = draft.get("group_rules")
    source = section.get("source") if isinstance(section, dict) else None
    if source is None:
        return draft
    path = groups_file_of_source(source)
    if path is None:
        print(
            f"loadout-spec: the group_rules are left as the draft has them: its source {source!r} "
            "does not name a groups file",
            file=sys.stderr,
        )
        return draft
    names = argparse.Namespace(repo=None, repo_path=repo_path, groups_file=path)
    fresh = _with_group_rules(draft, names, profile, None)["group_rules"]
    if fresh["source"] is None:
        print(
            f"loadout-spec: the group_rules are left as the draft has them: {fresh['note']}",
            file=sys.stderr,
        )
        return draft
    fresh["source"] = source
    if fresh == section:
        return draft
    print(
        f"loadout-spec: the draft's group_rules differed from {where}; re-derived from it",
        file=sys.stderr,
    )
    return {**draft, "group_rules": fresh}


def _with_group_rules(
    draft: dict[str, object],
    args: argparse.Namespace,
    profile: RepoProfile | None,
    config_root: str | Path | None,
) -> dict[str, object]:
    """*draft* with its group rules filled for the repository, for every role. A
    groups problem never stops the draft: the section stays empty and its note
    says why."""
    try:
        found = applying_group_rules(
            args.repo,
            args.repo_path,
            args.groups_file,
            config_root,
            known_class=profile.repo_class if profile is not None else None,
        )
    except GroupsFileError as exc:
        return model.apply_group_rules(draft, [], source=None, note=f"group rules not read: {exc}")
    items = [format_rule_item(rule) for rule in found.rules]
    source = source_label(found.location) if found.location is not None else None
    note = found.note
    if not items and note is None and found.location is not None:
        note = f"no group rules: no group in {found.location.path!r} applies to this repository"
    return model.apply_group_rules(draft, items, source=source, note=note)


def _with_consumers(
    draft: dict[str, object], args: argparse.Namespace, config_root: str | Path | None
) -> dict[str, object]:
    """*draft* with its consumers filled from the consumer map for the paths and
    elements the author named. Without any named, the section is left as it is.
    A map that is unavailable, or a producer that cannot be named, leaves the
    section as it is with a note saying why; the draft is never stopped."""
    if not (args.path or args.element):
        return draft
    producer = gr.bare_repo_name(args.repo) if args.repo else ""
    if not producer:
        try:
            producer = read_origin_target(args.repo_path).name
        except OriginBindingError:
            return model.apply_consumers(
                draft, [], source=None,
                note="consumers not filled: no --repo and no readable origin to name the producer",
            )
    status = locate_consumers(args.consumers_file, config_root=config_root)
    if status.consumers is None:
        return model.apply_consumers(
            draft, [], source=None, note=f"consumers not filled: {status.unavailable}"
        )
    hits = consumers_of(status.consumers, producer, names=args.element, paths=args.path)
    source = f"{status.consumers.path} ({status.location.origin})"
    return model.apply_consumers(
        draft,
        draft_items(hits),
        source=source,
        note=f"no consumers: {source} lists none of the named elements or paths for {producer!r}",
    )


def _with_impact(draft: dict[str, object], args: argparse.Namespace) -> dict[str, object]:
    """*draft* with its impact section computed for the --path globs from the tree
    at --ref. Without --path, a section carried from a superseded spec describes
    the head it was sealed at, so it is recomputed at --ref from its own item
    paths, or dropped when it names none."""
    paths = list(args.path)
    if not paths:
        carried = draft.get("impact")
        if not isinstance(carried, dict):
            return draft
        items = carried.get("items")
        paths = list(dict.fromkeys(
            item["path"] for item in items if isinstance(item, dict) and isinstance(item.get("path"), str)
        )) if isinstance(items, list) else []
        if not paths:
            return {key: value for key, value in draft.items() if key != "impact"}
    return model.apply_impact(draft, impact_mod.compute_impact(args.repo_path, args.ref, paths))


def _with_call_sites(draft: dict[str, object], args: argparse.Namespace) -> dict[str, object]:
    """*draft* with its call-sites section computed for the --symbol values from
    the tree at --ref. Without --symbol, a section carried from a superseded spec
    describes the head it was sealed at, so it is recomputed at --ref from its own
    symbols, or dropped when it names none. A disposition moves to a recomputed
    site with the same symbol, file and line text."""
    carried = draft.get("call_sites")
    symbols = list(args.symbol) or call_sites_mod.carried_symbols(carried)
    if not symbols:
        return {key: value for key, value in draft.items() if key != "call_sites"}
    try:
        section = call_sites_mod.compute_call_sites(
            args.repo_path, args.ref, symbols,
            carried=carried if isinstance(carried, dict) else None,
        )
    except ValueError as exc:
        raise SpecVerbError(f"--symbol {exc}", EXIT_USAGE) from exc
    return model.apply_call_sites(draft, section)


def _with_removal_ledger(draft: dict[str, object], args: argparse.Namespace) -> dict[str, object]:
    """*draft* with its removal ledger computed between the merge base of --ref
    (default HEAD) and --removed-at, and --removed-at itself, read from git
    objects. Without --removed-at the section is left as the draft holds it. A
    revision that cannot be read leaves the held lines, says so in the section's
    note and in a warning, and never stops the draft."""
    if args.removed_at is None:
        return draft
    reader = GitPolicyReader(args.repo_path)
    ref = args.ref or "HEAD"
    try:
        head = reader.resolve_commit(args.removed_at)
        base = reader.merge_base(ref, head)
    except PolicyReadError as exc:
        print(f"loadout-spec: WARNING -- removal ledger not computed: {exc}", file=sys.stderr)
        return model.apply_removal_ledger(draft, removals_mod.not_computed_report(str(exc)), source=None)
    report = removals_mod.report_between(reader, base, head)
    if report["status"] != removals_mod.STATUS_COMPUTED:
        print(f"loadout-spec: WARNING -- removal ledger not computed: {report['note']}", file=sys.stderr)
    source = f"removals between the merge base of {ref} and {args.removed_at}, and {args.removed_at}"
    return model.apply_removal_ledger(draft, report, source=source)


def _with_remedy(
    draft: dict[str, object], args: argparse.Namespace, config_root: str | Path | None
) -> dict[str, object]:
    """*draft* with its remedy section filled from the review records the author
    named with --from-review: one entry per open blocking finding, no decision.
    The section is replaced on every draft, so a fold round starts from its own
    reviews. A record that cannot be used is a warning naming the comment id and
    never stops the draft."""
    ids = list(dict.fromkeys(args.from_review))
    read = remedy_mod.RemedyRead((), (), ())
    if ids:
        read = remedy_mod.read_remedy(
            review_records_root(config_root=config_root),
            ids,
            untrusted_roots=_untrusted_roots(args.repo_path),
        )
    for warning in read.warnings:
        print(f"loadout-spec: WARNING -- {warning}", file=sys.stderr)
    return model.apply_remedy(
        draft,
        read.entries,
        source=remedy_mod.remedy_source(read),
        note=remedy_mod.remedy_note(ids, read),
    )


def _new(
    args: argparse.Namespace,
    root: Path,
    now: dt.datetime | None = None,
    config_root: str | Path | None = None,
) -> int:
    try:
        draft = model.new_draft(args.role)
    except model.SpecFormatError as exc:
        raise SpecVerbError(str(exc), EXIT_USAGE) from exc
    if args.supersedes is not None:
        prior = _load(root, args.supersedes, _untrusted_roots(args.repo_path))
        if prior.doc["role"] != args.role:
            raise SpecVerbError(
                f"the spec {args.supersedes} was sealed by role {prior.doc['role']!r}; only that "
                f"role supersedes it, and --role is {args.role!r}",
                EXIT_REFUSED,
            )
        draft = model.draft_from_sealed(prior.doc, prior.spec_hash)
    # One read feeds both sections: a second read of a ref that moved in between
    # would describe another commit.
    try:
        snapshot = read_snapshot(args.repo_path, args.ref)
    except ProfileReadError as exc:
        raise SpecVerbError(str(exc), EXIT_IO_FAILED) from exc
    if snapshot.state == PROFILE_INVALID:
        raise SpecVerbError(
            f"the repo profile {PROFILE_PATH} in {args.repo_path!r} is invalid: {snapshot.problem}",
            EXIT_PROFILE_INVALID,
        )
    draft = _with_profile_sections(draft, snapshot, args.repo_path, now)
    draft = _with_group_rules(draft, args, snapshot.profile, config_root)
    draft = _with_consumers(draft, args, config_root)
    draft = _with_impact(draft, args)
    draft = _with_call_sites(draft, args)
    draft = _with_removal_ledger(draft, args)
    draft = _with_remedy(draft, args, config_root)
    draft = model.apply_guidance(draft, builder_guidance(), source=GUIDANCE_SOURCE)
    text = json.dumps(draft, indent=2) + "\n"
    if args.out is None:
        sys.stdout.write(text)
        return EXIT_OK
    _emit_file(args.out, text)
    return EXIT_OK


def _emit_file(path: str, data: bytes | str) -> None:
    try:
        emit_new_file(path, data)
    except NewFileError as exc:
        raise SpecVerbError(str(exc), EXIT_IO_FAILED) from exc


def _read_draft(path: str) -> object:
    try:
        size = Path(path).stat().st_size
        if size > _MAX_DRAFT_BYTES:
            raise SpecVerbError(
                f"{path!r} is {size} bytes, larger than the {_MAX_DRAFT_BYTES} byte limit",
                EXIT_IO_FAILED,
            )
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SpecVerbError(f"cannot read the draft {path!r}: {exc}", EXIT_IO_FAILED) from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise SpecVerbError(f"the draft {path!r} is not valid JSON: {exc}", EXIT_DRAFT_INVALID) from exc


def _seal(args: argparse.Namespace, root: Path, now: dt.datetime | None = None) -> int:
    draft = _read_draft(args.file)
    head = args.head if args.head is not None else _git_output(args.repo_path, "rev-parse", "HEAD")
    if head is None:
        raise SpecVerbError(
            f"cannot read the head of the repository at {args.repo_path!r}; pass --head", EXIT_IO_FAILED
        )
    if not is_full_sha(head):
        raise SpecVerbError(
            f"the head to bind is {head!r}, not a full commit sha (40 or 64 lowercase hex digits)",
            EXIT_USAGE,
        )
    untrusted = _untrusted_roots(args.repo_path)
    draft = _seal_profile_sections(draft, args.repo_path, head, now)
    try:
        sealed = model.seal(draft, head_sha=head, sealed_at=utc_timestamp())
    except model.AlreadySealedError as exc:
        raise SpecVerbError(str(exc), EXIT_REFUSED) from exc
    except model.SpecFormatError as exc:
        raise SpecVerbError(f"the draft {args.file!r} is not a valid spec: {exc}", EXIT_DRAFT_INVALID) from exc
    prior_hash = sealed.doc["supersedes"]
    if prior_hash is not None:
        prior = _load(root, prior_hash, untrusted)
        if prior.doc["role"] != sealed.doc["role"]:
            raise SpecVerbError(
                f"the spec {prior_hash} was sealed by role {prior.doc['role']!r}; only that role "
                f"supersedes it, and this draft is for role {sealed.doc['role']!r}",
                EXIT_REFUSED,
            )
    try:
        path = spec_store.write_sealed(root, sealed, untrusted_roots=untrusted)
    except StoreError as exc:
        raise SpecVerbError(str(exc), _store_error_code(exc)) from exc
    # Reporting only: an entry with no decision is listed for the author to act
    # on, and the seal has already succeeded.
    undecided = model.undecided_remedy(sealed.doc)
    for entry in undecided:
        print(
            f"loadout-spec: remedy entry {entry['id']} ({entry['rule']} at {entry['file']}:"
            f"{entry['line']}) has no decision; a fold spec records fix_shared, fix_here or decline",
            file=sys.stderr,
        )
    unaddressed = model.undisposed_call_sites(sealed.doc)
    for site in unaddressed:
        print(
            f"loadout-spec: call site {site['symbol']} at {site['file']}:{site['line']} has no "
            "disposition; record changed, unaffected or out with a note",
            file=sys.stderr,
        )
    unreplaced = model.undisposed_removals(sealed.doc)
    for line in unreplaced:
        print(
            f"loadout-spec: removed {line['kind']} {line['item']} has no disposition; record "
            "replaced_by, moved_to or retired_by",
            file=sys.stderr,
        )
    print(
        json.dumps(
            {
                "spec_hash": sealed.spec_hash,
                "head_sha": head,
                "role": sealed.doc["role"],
                "sealed_at": sealed.doc["sealed_at"],
                "supersedes": prior_hash,
                "artifact": str(path),
                "remedy_undecided": [entry["id"] for entry in undecided],
                "call_sites_undisposed": unaddressed,
                "removal_ledger_undisposed": unreplaced,
                # Parsed from the stored bytes so nested key order matches `show`.
                "pr_body_copy": _fields_text(
                    sealed.spec_hash,
                    model.parse_sealed(sealed.data, sealed.spec_hash),
                    _BODY_COPY_FIELDS,
                ),
            }
        )
    )
    return EXIT_OK


def _fields_text(spec_hash: str, doc: dict[str, object], names: Sequence[str]) -> str:
    """One JSON line holding ``spec_hash`` and the top-level fields of *doc* named
    in *names*. `show --field` and the pull request body copy are both this."""
    unknown = [name for name in names if name not in doc]
    if unknown:
        raise SpecVerbError(
            f"the spec {spec_hash} has no field {', '.join(map(repr, unknown))}; "
            f"its fields are: {', '.join(doc)}",
            EXIT_USAGE,
        )
    return json.dumps({"spec_hash": spec_hash, **{name: doc[name] for name in names}}) + "\n"


def _show(args: argparse.Namespace, root: Path) -> int:
    untrusted = _untrusted_roots(args.repo_path)
    if args.chain and (args.out is not None or args.field):
        raise SpecVerbError("--chain cannot be combined with --out or --field", EXIT_USAGE)
    if args.chain:
        if not model.is_spec_hash(args.spec_hash):
            raise SpecVerbError(
                f"{args.spec_hash!r} is not a spec hash (expected 64 lowercase hex digits)",
                EXIT_USAGE,
            )
        try:
            links = spec_store.chain(root, args.spec_hash, untrusted_roots=untrusted)
        except StoreError as exc:
            raise SpecVerbError(str(exc), _store_error_code(exc)) from exc
        print(json.dumps({"spec_hash": args.spec_hash, "chain": [link.spec_hash for link in links]}))
        return EXIT_OK
    stored = _load(root, args.spec_hash, untrusted)
    if args.field:
        text = _fields_text(stored.spec_hash, stored.doc, args.field)
        if args.out is None:
            sys.stdout.write(text)
        else:
            _emit_file(args.out, text)
    elif args.out is None:
        sys.stdout.write(stored.data.decode("ascii"))
    else:
        _emit_file(args.out, stored.data)
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    config_root: str | Path | None = None,
    now: dt.datetime | None = None,
) -> int:
    """CLI entrypoint. Returns the process exit code. *config_root* and *now*
    (the clock the profile completeness is measured against) are for tests and
    embedding callers."""
    if argv is None:
        argv = sys.argv[1:]
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    root = spec_store.specs_root(config_root=config_root)
    try:
        if args.command == "new":
            return _new(args, root, now, config_root)
        if args.command == "seal":
            return _seal(args, root, now)
        return _show(args, root)
    except SpecVerbError as exc:
        print(f"loadout-spec: {exc}", file=sys.stderr)
        return exc.code
    except RootUnreadableError as exc:
        print(f"loadout-spec: {exc}", file=sys.stderr)
        return EXIT_STORE_UNUSABLE


if __name__ == "__main__":
    sys.exit(main())
