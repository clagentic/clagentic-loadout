"""review.profile_verb — `loadout-profile`: validate a repo profile, or draft one.

  loadout-profile check [--repo-path DIR] [--ref REV]
  loadout-profile init  [--repo-path DIR] [--ref REV] [--force] [--stdout]
  loadout-profile brief --role ROLE [--step STEP] [--repo-path DIR] [--ref REV] [--repo NAME]
                        [--groups-file FILE] [--spec HASH [--spec-form document|reference]]
                        [--out FILE]

``brief`` prints the profile shaped for the role that will read it: for a role of
the scope class (a planner) the class and group rules as acceptance-criteria
candidates, for a build role (a builder) what the build envelope carries, and for
a gate role only the statement that a gate reads policy from the merge base by
its own path. Risk posture is never part of a brief. The role is any word of the
role vocabulary (role_vocabulary), a legacy alias, or a role the deployment's
``role_classes`` names. A word in none of them is reported and shaped as context.

Every brief, of any class, also carries a ``rules`` section: the group rules that
apply to the repository, narrowed to the role and to the optional --step (a name
from the ``rules.steps`` list of the user-level config file). The brief reports
only; no role, step or rule changes the exit code.

With --spec HASH the brief also carries a ``spec`` section for a role of any class:
the sealed spec exactly as stored, read through the loader `loadout-spec show` uses
(which recomputes the hash), with its head, seal time, author role and supersession.
When --ref names a commit other than the one the spec was sealed at, the section
carries a note naming both; the exit code does not change. With --spec-form reference the
section is a fixed-size index of the spec (each top-level field's name, size and the
`loadout-spec show` line that prints it) instead of the document. Without --spec the output is
what it was before the flag existed. With --out FILE the brief is written to a new file
(never replacing one) and standard output carries one JSON line naming it.

The profile is ``.clagentic/loadout/profile.yaml`` (see review.repo_profile).
``check`` reads it from the working tree, or from revision REV when given (the
way the review reads it from the base revision), and reports the class, the
rules that class carries, the per-path overrides and the completeness items:
posture keys that are missing, unrecognised or unconfirmed (review.profile_posture),
and a retired stakes file still present. Completeness items are reporting only. ``init`` drafts a profile
for a repository that has none from the file list of a revision (default HEAD)
and writes it for a person to review; it never overwrites a file without
``--force``. Both are local and read-only apart from ``init``'s one write; they
need no credential and bind no caller.

Exit codes (the reserved range for this verb; git's own exit codes are never
passed through):

  0   valid (check), or written / printed (init), or printed (brief)
  1   usage error
  60  check, brief: there is no profile
  61  check, brief: the profile is invalid
  62  the repository, the revision, the file or the groups file could not be read or written
  63  init: the profile already exists (use --force to replace it)
  64  brief --spec: the sealed spec cannot be read (no spec has that hash, the stored file
      does not verify, or the specs root cannot be used)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from clagentic_loadout._version import get_version
from clagentic_loadout.artifact_store import StoreError
from clagentic_loadout.new_file_out import NewFileError, emit_new_file
from clagentic_loadout.push.verify_config import InvalidVerifyConfigError, load_verify_entries
from clagentic_loadout.review import repo_profile as rp
from clagentic_loadout.review.atomic_io import write_bytes_atomic
from clagentic_loadout.review.policy_reader import (
    GitPolicyReader,
    PolicyReader,
    PolicyReadError,
    decode_policy_bytes,
)
from clagentic_loadout.review.policy_source import (
    PROFILE_MISSING,
    PROFILE_OK,
    PROFILE_PATH,
    STAKES_PATH,
    profile_completeness,
    read_repo_profile,
)
from clagentic_loadout.review.profile_role_brief import role_brief
from clagentic_loadout.review.profile_rules import classes_in_effect, rule_statements
from clagentic_loadout.review.profile_spec_section import FORM_DOCUMENT, SPEC_FORMS, spec_section
from clagentic_loadout.role_vocabulary import (
    CLASS_BUILD,
    CLASS_GATE,
    CLASS_SCOPE,
    SOURCE_UNDECLARED,
    RoleResolution,
    RoleVocabularyError,
    known_roles,
    load_role_classes,
    resolve_role,
    undeclared_resolution,
)
from clagentic_loadout.spec.model import is_spec_hash
from clagentic_loadout.spec.repo_roots import untrusted_roots
from clagentic_loadout.spec.store import StoredSpec, load_sealed, specs_root

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_PROFILE_MISSING = 60
EXIT_PROFILE_INVALID = 61
EXIT_IO_FAILED = 62
EXIT_EXISTS = 63
EXIT_SPEC_UNREADABLE = 64

_WORKING_TREE = "working tree"


class ProfileVerbError(Exception):
    """A failure that ends the verb with a specific exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


class WorkingTreeReader:
    """The policy-reader seam over a checked-out directory, for the one file the
    profile lives in. It lets ``check`` use the same loader the review uses."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def list_paths(self, base: str) -> list[str]:
        return [path for path in (PROFILE_PATH, STAKES_PATH) if (self._root / path).is_file()]

    def read_text(self, base: str, path: str) -> str:
        try:
            raw = (self._root / path).read_bytes()
        except OSError as exc:
            raise PolicyReadError(f"cannot read {path} in the {_WORKING_TREE}: {exc}") from exc
        return decode_policy_bytes(raw, path, _WORKING_TREE)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loadout-profile",
        description=(
            "loadout-profile -- validate a repository's profile, or draft one. The profile "
            f"({PROFILE_PATH}) states the shape the repository must keep: its class, "
            "released-tool or internal, and optional per-path overrides. Review reads it from "
            "the base revision and reports a missing or invalid one as a finding."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  loadout-profile check --repo-path .\n"
            "  loadout-profile init --repo-path . --stdout\n"
            "\n"
            "Exit codes: 0 ok, 1 usage, 60 no profile, 61 invalid profile, 62 repository or "
            "file unreadable or unwritable, 63 profile already exists, 64 brief --spec: the "
            "sealed spec cannot be read."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"loadout-profile {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--repo-path",
            default=".",
            help="Repository root (default: the current directory).",
        )
        command.add_argument(
            "--ref",
            default=None,
            help="Revision to read instead of the default: for check, the working tree; for "
            "init, HEAD.",
        )

    check = sub.add_parser(
        "check",
        help="Validate the repo profile and print what it declares.",
        description="Validate the repo profile and print its class, the rules the class "
        "carries, its overrides, and what is missing from its risk posture (completeness "
        "items; reporting only, they never change the exit code), as one JSON object.",
    )
    add_common(check)

    init = sub.add_parser(
        "init",
        help="Draft a repo profile from the file tree of a repository that has none.",
        description="Draft a repo profile from the repository's file list and write it for "
        "review. The draft says what it was inferred from. An existing profile is never "
        "overwritten without --force.",
    )
    add_common(init)
    init.add_argument(
        "--force", action="store_true", help="Replace an existing profile with the draft."
    )
    init.add_argument(
        "--stdout", action="store_true", help="Print the draft and write nothing."
    )

    brief = sub.add_parser(
        "brief",
        help="Print the repo profile shaped for a role.",
        description="Print the repo profile shaped for the role that will read it, as one JSON "
        "object. A scope role gets acceptance-criteria candidates, a build role gets the "
        "envelope, a gate role gets the statement that its read is unchanged. Risk posture is "
        "never printed.",
    )
    add_common(brief)
    brief.add_argument(
        "--role",
        required=True,
        help="The role (or legacy role word) to shape for. A word no vocabulary declares is "
        "reported, not refused.",
    )
    brief.add_argument(
        "--step",
        default=None,
        help="The step the role is about to take, narrowing the rules listed to those that name "
        "it or name no step. Steps are declared in the rules.steps list of the user-level "
        "config file; an undeclared step is reported, not refused.",
    )
    brief.add_argument(
        "--repo",
        default=None,
        help="Repository name for the rules section (default: the name of the origin of "
        "--repo-path).",
    )
    brief.add_argument(
        "--groups-file",
        default=None,
        help="The groups file for group rules; see `loadout-rules --help` for the other sources.",
    )
    brief.add_argument(
        "--spec",
        default=None,
        metavar="HASH",
        help="A sealed spec (see `loadout-spec`): the brief gains a `spec` section holding the "
        "spec as sealed, verified against HASH, for a role of any class. With --ref at a commit "
        "other than the one the spec was sealed at, the section carries a note naming both.",
    )
    brief.add_argument(
        "--spec-form",
        default=None,
        choices=SPEC_FORMS,
        help="With --spec: 'document' (the default) puts the whole sealed spec in the `spec` "
        "section; 'reference' puts a fixed-size index there instead (the hash, head, seal "
        "time, role, supersession, and per top-level field its name, size in bytes and the "
        "`loadout-spec show` line that prints it), so the brief does not grow with the spec. "
        "Without --spec it is a usage error.",
    )
    brief.add_argument(
        "--out",
        default=None,
        help="Write the brief to this new file and print one JSON line naming it. An existing "
        "file is never replaced.",
    )
    return parser


def _reader(args: argparse.Namespace) -> tuple[PolicyReader, str, str]:
    """``(reader, base, label)``: *base* is what every read is made at, and
    *label* is what the output reports. A --ref is resolved to one commit here
    so that listing the tree and reading the profile cannot see two commits."""
    root = Path(args.repo_path)
    if args.ref is None:
        return WorkingTreeReader(root), _WORKING_TREE, _WORKING_TREE
    git_reader = GitPolicyReader(root)
    try:
        commit = git_reader.resolve_commit(args.ref)
    except PolicyReadError as exc:
        raise ProfileVerbError(
            f"cannot list {args.repo_path!r} at {args.ref}: {exc}", EXIT_IO_FAILED
        ) from exc
    return git_reader, commit, args.ref


def _describe(profile: rp.RepoProfile) -> dict[str, object]:
    return {
        "class": profile.repo_class,
        "rules": rule_statements(profile, profile.repo_class),
        "class_rules": {
            name: rule_statements(profile, name) for name in classes_in_effect(profile)
        },
        "paths": [{"glob": glob, "class": value} for glob, value in profile.paths],
        "deny": {kind: len(getattr(profile.deny, kind)) for kind in rp.DENY_KINDS},
        "tool_packages": list(profile.tool_packages),
        "lint": [entry.name for entry in profile.lint],
        "build": [entry.name for entry in profile.build],
    }


def _check(args: argparse.Namespace, now: dt.datetime | None = None) -> int:
    reader, read_at, base = _reader(args)
    try:
        present = set(reader.list_paths(read_at))
    except PolicyReadError as exc:
        raise ProfileVerbError(f"cannot list {args.repo_path!r} at {base}: {exc}", EXIT_IO_FAILED) from exc
    profile, state, problem = read_repo_profile(reader, read_at, present)
    _, items = profile_completeness(
        profile, state, problem, stakes_present=STAKES_PATH in present, now=now
    )
    completeness = [item.as_dict() for item in items]
    for item in items:
        print(f"loadout-profile: incomplete profile: {item.render()}", file=sys.stderr)
    if state == PROFILE_OK and profile is not None:
        print(
            json.dumps(
                {
                    "result": "valid",
                    "path": PROFILE_PATH,
                    "at": base,
                    **_describe(profile),
                    "completeness": completeness,
                }
            )
        )
        return EXIT_OK
    if state == PROFILE_MISSING:
        print(json.dumps({"result": "missing", "path": PROFILE_PATH, "at": base, "completeness": completeness}))
        print(
            f"loadout-profile: no profile at {PROFILE_PATH} in {args.repo_path!r} ({base}); "
            "run `loadout-profile init` to draft one.",
            file=sys.stderr,
        )
        return EXIT_PROFILE_MISSING
    print(
        json.dumps(
            {
                "result": "invalid",
                "path": PROFILE_PATH,
                "at": base,
                "problem": problem,
                "completeness": completeness,
            }
        )
    )
    print(f"loadout-profile: {PROFILE_PATH} in {args.repo_path!r} is invalid: {problem}", file=sys.stderr)
    return EXIT_PROFILE_INVALID


def _brief_rules(
    args: argparse.Namespace,
    resolution: RoleResolution,
    role_note: str | None,
    known_class: str | None,
    config_root: str | Path | None,
) -> tuple[dict[str, object], list[dict[str, object]], str | None]:
    """``(section, rules, note)``: the ``rules`` section of the brief, the rules
    it lists, and a line saying why there are none when they could not be
    resolved. *known_class* is the profile class when the profile was read."""
    # Imported here: rules.verb reads profiles through review.profile_brief,
    # which imports this module.
    from clagentic_loadout.review.brief_rules import rules_section
    from clagentic_loadout.rules import groups as gr
    from clagentic_loadout.rules.applying import applying_group_rules

    try:
        found = applying_group_rules(
            args.repo,
            args.repo_path,
            args.groups_file,
            config_root,
            known_class=known_class,
        )
    except gr.GroupsFileError as exc:
        raise ProfileVerbError(str(exc), EXIT_IO_FAILED) from exc
    declared_steps, steps_problem = gr.read_declared_steps(config_root)
    section, items = rules_section(
        found,
        resolution,
        role_declared=resolution.source != SOURCE_UNDECLARED,
        role_note=role_note,
        step=args.step,
        declared_steps=declared_steps,
        steps_problem=steps_problem,
    )
    return section, items, found.note


def _resolve_brief_role(
    word: str, config_root: str | Path | None
) -> tuple[RoleResolution, str | None]:
    """``(resolution, note)``: the role *word* resolved, or, for a word in no
    vocabulary, the undeclared resolution and a note naming the known roles.
    The brief reports an undeclared role; it never refuses it."""
    try:
        overrides = load_role_classes(config_root)
    except RoleVocabularyError as exc:
        raise ProfileVerbError(str(exc), EXIT_USAGE) from exc
    try:
        return resolve_role(word, overrides), None
    except RoleVocabularyError:
        known = known_roles(overrides)
        return undeclared_resolution(word), (
            f"role {word!r} is not declared; known roles: {', '.join(known)}"
        )


def _load_spec(
    spec_hash: str, config_root: str | Path | None, repo_path: str
) -> StoredSpec:
    """The sealed spec *spec_hash*, verified by the store loader `loadout-spec
    show` uses, with a specs root inside the repository at *repo_path* refused as
    it refuses one. A hash of the wrong shape is a usage error; a spec that cannot
    be read is an input failure (EXIT_SPEC_UNREADABLE) naming the specs root."""
    if not is_spec_hash(spec_hash):
        raise ProfileVerbError(
            f"--spec must be 64 lowercase hex digits, got {spec_hash!r}", EXIT_USAGE
        )
    root = specs_root(config_root=config_root)
    try:
        return load_sealed(root, spec_hash, untrusted_roots=untrusted_roots(repo_path))
    except StoreError as exc:
        raise ProfileVerbError(
            f"cannot read the sealed spec {spec_hash} under the specs root {str(root)!r}: {exc}",
            EXIT_SPEC_UNREADABLE,
        ) from exc


def _emit_brief(args: argparse.Namespace, payload: dict[str, object]) -> int:
    """Print the brief, or with --out write it to a new file and print the line
    that names the file."""
    if args.out is None:
        print(json.dumps(payload))
        return EXIT_OK
    try:
        emit_new_file(args.out, json.dumps(payload) + "\n")
    except NewFileError as exc:
        raise ProfileVerbError(str(exc), EXIT_IO_FAILED) from exc
    return EXIT_OK


def _push_verify_summary(repo_path: str) -> dict[str, object]:
    """What a push's verification may take, read from the repo config the push
    itself reads. Entries run in order and stop at the first failure, so the
    bound is the sum of their timeouts, leaving out a detached_recorded entry,
    which the push does not wait for. A malformed block is reported, never
    refused: the brief is not a gate."""
    source = "repo config at the --repo-path working tree"
    try:
        entries = load_verify_entries(repo_path)
    except InvalidVerifyConfigError as exc:
        return {"timeout_seconds": None, "entries": [], "problem": str(exc), "source": source}
    if not entries:
        return {"timeout_seconds": None, "entries": [], "note": "none configured", "source": source}
    summary: dict[str, object] = {
        "timeout_seconds": sum(e.timeout_seconds for e in entries if not e.detached_recorded),
        "entries": [
            {"name": e.name, "detached_recorded": True}
            if e.detached_recorded
            else {"name": e.name, "timeout_seconds": e.timeout_seconds}
            for e in entries
        ],
        "source": source,
    }
    if any(e.detached_recorded for e in entries):
        summary["note"] = (
            "timeout_seconds sums the in-call entries only; a detached_recorded entry is not "
            "waited for: the push starts or reads its recorded run and may exit pending (40)"
        )
    return summary


def _brief(args: argparse.Namespace, config_root: str | Path | None) -> int:
    if args.spec_form is not None and args.spec is None:
        raise ProfileVerbError("--spec-form needs --spec", EXIT_USAGE)
    resolution, role_note = _resolve_brief_role(args.role, config_root)
    stored_spec = _load_spec(args.spec, config_root, args.repo_path) if args.spec is not None else None
    reader, read_at, base = _reader(args)
    try:
        present = set(reader.list_paths(read_at))
    except PolicyReadError as exc:
        if resolution.role_class == CLASS_GATE and args.ref is None:
            present = set()
        else:
            raise ProfileVerbError(
                f"cannot list {args.repo_path!r} at {base}: {exc}", EXIT_IO_FAILED
            ) from exc
    spec_extra: dict[str, object] = {}
    if stored_spec is not None:
        spec_extra["spec"] = spec_section(
            stored_spec,
            read_commit=read_at if args.ref is not None else None,
            form=args.spec_form or FORM_DOCUMENT,
        )
    if resolution.role_class == CLASS_GATE:
        # A gate's read of the profile is its own, at the merge base. The tree
        # is listed above so a --ref that does not exist is refused rather than
        # reported as read; without --ref a gate brief needs no tree at all.
        section, _, _ = _brief_rules(args, resolution, role_note, None, config_root)
        return _emit_brief(
            args,
            {"result": "brief", "at": base, **role_brief(None, resolution, rules=section), **spec_extra},
        )
    profile, state, problem = read_repo_profile(reader, read_at, present)
    if state == PROFILE_MISSING:
        print(json.dumps({"result": "missing", "path": PROFILE_PATH, "at": base}))
        print(
            f"loadout-profile: no profile at {PROFILE_PATH} in {args.repo_path!r} ({base}); "
            "run `loadout-profile init` to draft one.",
            file=sys.stderr,
        )
        return EXIT_PROFILE_MISSING
    if state != PROFILE_OK or profile is None:
        print(json.dumps({"result": "invalid", "path": PROFILE_PATH, "at": base, "problem": problem}))
        print(
            f"loadout-profile: {PROFILE_PATH} in {args.repo_path!r} is invalid: {problem}",
            file=sys.stderr,
        )
        return EXIT_PROFILE_INVALID
    section, rules, note = _brief_rules(args, resolution, role_note, profile.repo_class, config_root)
    result = role_brief(
        profile,
        resolution,
        group_rules=rules if resolution.role_class == CLASS_SCOPE else (),
        group_note=note,
        rules=section,
        push_verify=_push_verify_summary(args.repo_path) if resolution.role_class == CLASS_BUILD else None,
    )
    return _emit_brief(
        args, {"result": "brief", "path": PROFILE_PATH, "at": base, **result, **spec_extra}
    )


def _init(args: argparse.Namespace) -> int:
    ref = args.ref if args.ref is not None else "HEAD"
    try:
        paths = GitPolicyReader(Path(args.repo_path)).list_paths(ref)
    except PolicyReadError as exc:
        raise ProfileVerbError(
            f"cannot list the files of {args.repo_path!r} at {ref}: {exc}", EXIT_IO_FAILED
        ) from exc
    text = rp.render_profile_yaml(rp.infer_profile(paths))
    if args.stdout:
        print(text, end="")
        return EXIT_OK
    target = Path(args.repo_path) / PROFILE_PATH
    if target.exists() and not args.force:
        raise ProfileVerbError(
            f"{str(target)!r} already exists; review it, or pass --force to replace it", EXIT_EXISTS
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(target, text.encode("utf-8"))
    except OSError as exc:
        raise ProfileVerbError(f"cannot write {str(target)!r}: {exc}", EXIT_IO_FAILED) from exc
    print(json.dumps({"result": "written", "path": str(target), "inferred_from": ref}))
    print(
        f"loadout-profile: wrote a draft to {str(target)!r}; review it, then commit it to the "
        "base branch (the review reads it from the base revision).",
        file=sys.stderr,
    )
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    config_root: str | Path | None = None,
    now: dt.datetime | None = None,
) -> int:
    """CLI entrypoint. Returns the process exit code. *config_root* and *now*
    (the clock the posture's confirmation age is measured against) are for
    tests and embedding callers."""
    if argv is None:
        argv = sys.argv[1:]
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    try:
        if args.ref is not None and args.ref.startswith("-"):
            raise ProfileVerbError(f"--ref must be a revision, got {args.ref!r}", EXIT_USAGE)
        if args.command == "brief":
            return _brief(args, config_root)
        return _check(args, now) if args.command == "check" else _init(args)
    except ProfileVerbError as exc:
        print(f"loadout-profile: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
