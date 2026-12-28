"""repo_test.verb — ``clagentic-loadout test``: run a repository's declared tests
and read the results by run id.

  clagentic-loadout test run full|impacted [--repo-root DIR] [--base REV] [--timeout S] [--detach]
                                           [--isolated-home] [--env NAME=VALUE]...
  clagentic-loadout test run files PATH... [--repo-root DIR] [--timeout S] [--detach]
                                           [--isolated-home] [--env NAME=VALUE]...
  clagentic-loadout test run tier NAME [--repo-root DIR] [--timeout S] [--detach]
                                       [--isolated-home] [--env NAME=VALUE]...
  clagentic-loadout test report [RUN_ID|latest] [--repo R] [--sha S] [--wait SECONDS]
                                [--summary | --failing-ids | --failures | --collected-ids
                                 | --diff BASE_RUN_ID [--collected]]
  clagentic-loadout test list [--repo R] [--limit N]
  clagentic-loadout test stop RUN_ID

The exit codes are in ``repo_test.exits``; a test command's own exit code is
recorded in the run and never returned. ``run`` and ``report`` print JSON
(``--failing-ids`` prints one id per line, ``list`` one JSON object per line);
diagnostics go to stderr.

Each subcommand has its own parser so options and positionals may be given in any
order (``run files --repo-root DIR a.py``), which a shared parser with
subcommands cannot do for an optional positional. Everything after a literal
``--`` is positional, so a path that starts with ``-`` can still be named (and is
then refused by ``run`` with the path in the message).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from clagentic_loadout._version import get_version
from clagentic_loadout.child_sandbox import parse_env_override
from clagentic_loadout.process_tree import raise_on_termination
from clagentic_loadout.repo_test import exits, report_cmd, store
from clagentic_loadout.repo_test.report_cmd import LATEST, ReportRefused
from clagentic_loadout.repo_test.detach import resolve_scope_setting, start_detached
from clagentic_loadout.repo_test.run_cmd import RunRefused, execute_run, prepare_run
from clagentic_loadout.repo_test.store import RunRecord
from clagentic_loadout.repo_test.spec import MODE_TIER, RUN_MODES, is_positive_number
from clagentic_loadout.repo_test.stop_cmd import StopRefused, stop_run

_PROG = "clagentic-loadout test"

# How often `report --wait` re-reads the run.
_WAIT_POLL_SECONDS = 0.5

_DEFAULT_LIST_LIMIT = 20

_EXIT_CODES_TEXT = (
    "Exit codes: 0 ok, 1 usage, 70 tests failed, 71 no valid profile, 72 profile does not "
    "declare the command (or base), 73 command could not run or left no JUnit report, "
    "74 run could not be recorded, 75 no reports root or no matching run, 76 bad or unknown "
    "run id, 77 no run for --sha, 78 refused (not the expected repository or commit, a repository "
    "to scope `latest` to is ambiguous, different repositories, unlike tiers, or a run without results), "
    "79 report: the run is still running (--wait timed out, or `latest` without --wait found only a running run). "
    "`run` exits 73 when the command timed out (the run reads timed_out) or when its wait for a lock "
    "passed the lock wait budget so nothing ran (the run reads not_started). `stop` exits 0 when the run "
    "was stopped or was already not running, 76 for a bad or unknown run id, 78 when the run is "
    "another user's or its processes could not be ended, 74 when the stop could not be recorded."
)

_TOP_HELP = f"""{_PROG} -- run the tests a repository declares, and read the results by run id.

Usage: {_PROG} run full|impacted [--repo-root DIR] [--base REV] [--timeout SECONDS]
                                    [--expect-repo R] [--expect-head SHA] [--detach]
                                    [--isolated-home] [--env NAME=VALUE]...
       {_PROG} run files PATH... [--repo-root DIR] [--timeout SECONDS] [--detach]
                                    [--isolated-home] [--env NAME=VALUE]...
       {_PROG} run tier NAME [--repo-root DIR] [--timeout SECONDS] [--detach]
                                    [--isolated-home] [--env NAME=VALUE]...
       {_PROG} report [RUN_ID|latest] [--repo R] [--sha S] [--wait SECONDS]
                                    [--summary | --failing-ids | --failures | --collected-ids
                                     | --diff BASE_RUN_ID [--collected]]
       {_PROG} list [--repo R] [--limit N]
       {_PROG} stop RUN_ID
       {_PROG} --help | --version

Commands:
  run     Run the profile's declared tests and record the run.
  report  Read a recorded run by id (read-only).
  list    List a repository's recorded runs, newest first (read-only).
  stop    End a running detached run and its test command; the run reads `stopped`.

Run `{_PROG} <command> --help` for a command's own arguments.
{_EXIT_CODES_TEXT}"""


def _new_parser(command: str, help_text: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{_PROG} {command}",
        description=help_text,
        epilog=_EXIT_CODES_TEXT,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{_PROG} {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    return parser


def _run_parser() -> argparse.ArgumentParser:
    run = _new_parser(
        "run",
        "Run the command the repo profile declares as test.<mode>, record the run, and print "
        "its summary as JSON. A non-zero command exit counts as a failed run.",
    )
    run.add_argument("mode", choices=RUN_MODES, help="Which declared command to run.")
    run.add_argument("paths", nargs="*", help="Test files for `files`; the tier name for `tier`.")
    run.add_argument(
        "--repo-root",
        default=".",
        help="Directory holding the repo profile (default: the current directory). It need "
        "not be a git work tree.",
    )
    run.add_argument(
        "--base",
        default=None,
        help="Base revision: substituted for {base} in `impacted`, defaulting to test.base "
        "from the profile; recorded with the run.",
    )
    run.add_argument(
        "--timeout",
        type=_timeout_seconds,
        default=None,
        help="Seconds after which the command and its child processes are killed and the run "
        "reads timed_out; the wait for a lock is not counted. Overrides the profile's "
        "test.timeout_seconds; with neither, 14400.",
    )
    run.add_argument(
        "--expect-repo",
        default=None,
        help="Refuse (exit 78) unless the tree to test is this repository: path, name or remote "
        "URL. Nothing is run or recorded on a mismatch.",
    )
    run.add_argument(
        "--expect-head",
        default=None,
        help="Refuse (exit 78) unless HEAD is this commit: full SHA or a prefix of 7 or more hex "
        "characters. Also refused when the head is unknown.",
    )
    run.add_argument(
        "--detach",
        action="store_true",
        help="Check the arguments and the tree as usual, then start the run in a separate "
        "session that outlives this command, print its run id as JSON and exit 0. Read it "
        "with `report RUN_ID`, optionally with --wait.",
    )
    run.add_argument(
        "--isolated-home",
        action="store_true",
        help="Run the test command with HOME set to a fresh, empty directory inside the run's own "
        "scratch, removed with it, so a test that reads state under the real HOME fails here as it "
        "would on a clean runner. Off by default; recorded in the run as isolated_home.",
    )
    run.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        type=_env_override,
        help="Set NAME to VALUE for the test command; repeatable. NAME is upper-case letters, digits "
        "and '_'; PATH, TMPDIR, HOME (use --isolated-home) and LD_* are refused. It wins over the same "
        "name in the user config key test.env, which sets variables without this option. The run records "
        "the names only, never the values. The values are not put in the arguments of any process the "
        "run starts, but they are in this command's own arguments while it runs, so do not use it for "
        "secrets.",
    )
    return run


def _report_parser() -> argparse.ArgumentParser:
    report = _new_parser(
        "report",
        "Print a summary, the failing test ids, the failure messages, the collected test ids, or a comparison of a recorded run. A run is "
        "chosen by run id, or `latest` (the default), optionally narrowed with --repo and "
        "--sha. Without --repo, `latest` is scoped to the git repository of the current directory, "
        "or refused when that is none and several repositories are on record. With a run id, "
        "--repo asserts the run's repository. --sha never falls back to the latest run. Read-only.",
    )
    report.add_argument("run_id", nargs="?", default=None, help="A run id, or `latest` (default).")
    report.add_argument(
        "--repo", default=None, help="Narrow `latest` to a repository, or assert the repository of a run id: path, name or remote URL."
    )
    report.add_argument(
        "--sha",
        default=None,
        help="Select the newest clean run for this commit (full SHA or a prefix of 7 or more).",
    )
    report.add_argument(
        "--wait",
        metavar="SECONDS",
        type=_seconds,
        default=None,
        help="Wait up to this many seconds for the run to end (complete, unrunnable, "
        "interrupted, timed_out, not_started or stopped) before printing. Exit 79 when it is still running after that. "
        "With `latest` and without --sha, the run is the newest one finished, running or queued at the call; "
        "its id is printed to stderr first. Give the run id to wait for a particular run.",
    )
    shape = report.add_mutually_exclusive_group()
    shape.add_argument("--summary", action="store_true", help="Print the run summary (default).")
    shape.add_argument(
        "--failing-ids", action="store_true", help="Print the failing test ids, one per line."
    )
    shape.add_argument(
        "--failures",
        action="store_true",
        help="Print a JSON list with one record per failed test case, in report order: id, kind "
        "(failure or error), message and a text excerpt, each redacted and size-capped (a cut "
        "value keeps its start and its end, with a marker stating the characters dropped in "
        "the middle). A run with no failed case "
        "prints an empty list. If the total cap is reached, a last record without an id gives "
        "omitted_cases.",
    )
    shape.add_argument(
        "--collected-ids",
        action="store_true",
        help="Print every test id the run collected (passed, failed and skipped), read from its "
        "stored JUnit report, sorted, one line per test case. A run recorded as go-test-json is refused.",
    )
    shape.add_argument(
        "--diff",
        metavar="BASE_RUN_ID",
        default=None,
        help="Print the failing ids only in this run, only in BASE_RUN_ID, and the shared "
        "count, as JSON. Refuses runs from different repositories.",
    )
    report.add_argument(
        "--collected",
        action="store_true",
        help="With --diff: compare the collected ids of the two runs instead of the failing ids. "
        "Same JSON shape, same refusals.",
    )
    return report


def _list_parser() -> argparse.ArgumentParser:
    listing = _new_parser(
        "list",
        "List the recorded runs of a repository, newest first, one JSON object per line: run id, "
        "state, mode, tier, head SHA, dirty, start and finish, command exit code, counts and "
        "date_mark. Every state is listed, including running, interrupted and unrunnable runs; a "
        "run dated later than now, or whose date cannot be read, is marked in date_mark, not "
        "hidden. Without --repo the list is scoped to the git repository of the current "
        "directory, or refused when that is none and several repositories are on record. "
        "Read-only.",
    )
    listing.add_argument(
        "--repo", default=None, help="Narrow the list to a repository: path, name or remote URL."
    )
    listing.add_argument(
        "--limit",
        type=_positive_int,
        default=_DEFAULT_LIST_LIMIT,
        help=f"At most this many runs, newest first (default: {_DEFAULT_LIST_LIMIT}).",
    )
    return listing


def _stop_parser() -> argparse.ArgumentParser:
    stop = _new_parser(
        "stop",
        "End a run that is still running, started detached by you: its supervisor and the test "
        "command's process group. The run then reads `stopped`, with the time and the stopping "
        "user, and the run summary is printed. A run that is not running (complete, unrunnable, "
        "interrupted, timed_out, not_started or stopped) is printed as it is, unchanged, and the exit is 0. "
        "Exits: 0 stopped or already ended, 76 bad or unknown run id, 78 the run is another "
        "user's or its processes could not be ended, 74 the stop could not be recorded.",
    )
    stop.add_argument("run_id", help="The run to stop, as printed by `run --detach`.")
    return stop


def _timeout_seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not is_positive_number(value):
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds above zero")
    return value


def _env_override(text: str) -> tuple[str, str]:
    try:
        return parse_env_override(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of one or more")
    return value


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not value >= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds of zero or more")
    return value


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _describe_start(run_id: str, recorded: Mapping[str, Any], phase: str) -> str:
    repo = recorded.get("repo") if isinstance(recorded.get("repo"), dict) else {}
    dirty = recorded.get("dirty")
    return (
        f"{_PROG}: run {run_id} {phase}: repo={repo.get('name') or 'unknown'} "
        f"path={repo.get('path') or 'unknown'} head={recorded.get('head_sha') or 'unknown'} "
        f"dirty={'unknown' if dirty is None else str(dirty).lower()}"
    )


def _warn_about_timeout(recorded: Mapping[str, Any]) -> None:
    timeout = recorded.get("timeout")
    warning = timeout.get("warning") if isinstance(timeout, dict) else None
    if warning:
        print(f"{_PROG}: warning: {warning}", file=sys.stderr)


def _run(args: argparse.Namespace) -> int:
    paths, tier = list(args.paths), None
    if args.mode == MODE_TIER:
        if len(paths) != 1:
            print(f"{_PROG}: `tier` takes exactly one tier name, got {len(paths)}", file=sys.stderr)
            return exits.EXIT_USAGE
        tier, paths = paths[0], []
    env_overrides = dict(args.env)
    if len(env_overrides) != len(args.env):
        names = [name for name, _ in args.env]
        repeated = sorted({name for name in names if names.count(name) > 1})
        print(f"{_PROG}: --env names given more than once: {', '.join(repeated)}", file=sys.stderr)
        return exits.EXIT_USAGE
    if args.detach:
        return _run_detached(args, paths, tier, env_overrides)
    started: list[tuple[str, Mapping[str, Any]]] = []

    def announce(run_id: str, recorded: Mapping[str, Any]) -> None:
        started.append((run_id, recorded))
        _warn_about_timeout(recorded)
        print(_describe_start(run_id, recorded, "started"), file=sys.stderr, flush=True)

    try:
        with raise_on_termination():
            outcome = execute_run(
                mode=args.mode,
                paths=paths,
                repo_root=args.repo_root,
                base=args.base,
                timeout_seconds=args.timeout,
                tier=tier,
                expect_repo=args.expect_repo,
                expect_head=args.expect_head,
                on_start=announce,
                isolated_home=args.isolated_home,
                env_overrides=env_overrides,
            )
    except SystemExit:
        # A termination signal: the run is already recorded as interrupted, and the
        # pair of start and finish lines is closed before the exit.
        if started:
            run_id, recorded = started[0]
            print(_describe_start(run_id, recorded, "finished (interrupted)"), file=sys.stderr, flush=True)
        raise
    except RunRefused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        if started:
            # A refusal after the start line (the result could not be recorded) still
            # closes the pair so a reader never sees a run that began and never ended.
            run_id, recorded = started[0]
            print(
                _describe_start(run_id, recorded, f"finished (refused, exit {exc.code})"),
                file=sys.stderr,
                flush=True,
            )
        return exc.code
    _print_json(outcome.summary)
    if outcome.failure_log_tail:
        print(f"{_PROG}: end of the command's output:\n{outcome.failure_log_tail}", file=sys.stderr)
    print(
        _describe_start(outcome.summary["run_id"], outcome.summary, f"finished ({outcome.summary['state']})"),
        file=sys.stderr,
    )
    return outcome.exit_code


def _run_detached(args: argparse.Namespace, paths: list[str], tier: str | None, env_overrides: dict[str, str]) -> int:
    try:
        # Before the run is recorded, so a setting that is not a switch leaves nothing behind.
        scope = resolve_scope_setting()
        prepared = prepare_run(
            mode=args.mode,
            paths=paths,
            repo_root=args.repo_root,
            base=args.base,
            timeout_seconds=args.timeout,
            tier=tier,
            expect_repo=args.expect_repo,
            expect_head=args.expect_head,
            isolated_home=args.isolated_home,
            env_overrides=env_overrides,
        )
        summary = start_detached(prepared, scope)
    except RunRefused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return exc.code
    _print_json(summary)
    _warn_about_timeout(prepared.recorded)
    print(_describe_start(summary["run_id"], summary, "started (detached)"), file=sys.stderr)
    return exits.EXIT_OK


def _stop(args: argparse.Namespace) -> int:
    try:
        outcome = stop_run(store.reports_root(), args.run_id)
    except StopRefused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return exc.code
    _print_json(report_cmd.summary_of(outcome.run))
    if outcome.ended_now and outcome.run.state == store.STATE_INTERRUPTED:
        what = "was interrupted; its surviving command was ended"
    else:
        what = "stopped" if outcome.ended_now else f"not running (state {outcome.run.state}); nothing changed"
    print(f"{_PROG}: run {outcome.run.run_id} {what}", file=sys.stderr)
    return exits.EXIT_OK


def _scoping_cwd(args: argparse.Namespace) -> Path | None:
    """The working directory, read only where `latest` scoping uses it (no run id,
    no --repo). A directory that no longer exists or cannot be read counts as
    not inside a git work tree rather than aborting the report."""
    if args.run_id != LATEST or args.repo is not None:
        return None
    try:
        return Path.cwd()
    except OSError:
        return None


def _report(args: argparse.Namespace) -> int:
    root = store.reports_root()

    def note(text: str) -> None:
        print(f"{_PROG}: {text}", file=sys.stderr)

    def select(note: Callable[[str], None] | None, following: bool = False) -> RunRecord:
        return report_cmd.select_run(
            root, args.run_id, repo=args.repo, sha=args.sha, cwd=_scoping_cwd(args), note=note, following=following
        )

    deadline = None if args.wait is None else time.monotonic() + args.wait
    try:
        if deadline is not None and args.run_id == LATEST and args.sha is None:
            # Settled once: from here the run is followed by its id, whatever starts later.
            args.run_id = select(note, following=True).run_id
            print(f"{_PROG}: waiting for run {args.run_id}", file=sys.stderr, flush=True)
        run = select(note)
        while deadline is not None and not report_cmd.is_terminal(run):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_WAIT_POLL_SECONDS, remaining))
            run = select(None)
        if args.diff is not None:
            base = report_cmd.load_base_run(root, args.diff, note=note)
            _print_json(
                report_cmd.collected_diff_of(root, run, base) if args.collected else report_cmd.diff_of(run, base)
            )
        elif args.collected_ids:
            # Resolved before the first print so a refusal leaves stdout empty.
            for test_id in report_cmd.collected_ids_of(root, run):
                print(test_id)
        elif args.failures:
            _print_json(report_cmd.failures_of(root, run))
        elif args.failing_ids:
            for test_id in report_cmd.failing_ids_of(run):
                print(test_id)
        else:
            _print_json(report_cmd.summary_of(run))
            progress = report_cmd.describe_progress(run)
            if progress is not None:
                print(f"{_PROG}: {progress}", file=sys.stderr)
    except ReportRefused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return exc.code
    if args.wait is not None and not report_cmd.is_terminal(run):
        return exits.EXIT_STILL_RUNNING
    return exits.EXIT_OK


def _list(args: argparse.Namespace) -> int:
    def note(text: str) -> None:
        print(f"{_PROG}: {text}", file=sys.stderr)

    cwd: Path | None = None
    if args.repo is None:
        try:
            cwd = Path.cwd()
        except OSError:
            cwd = None
    try:
        rows = report_cmd.list_of(store.reports_root(), repo=args.repo, limit=args.limit, cwd=cwd, note=note)
    except ReportRefused as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return exc.code
    for row in rows:
        print(json.dumps(row, sort_keys=True))
    return exits.EXIT_OK


def _parse(parser: argparse.ArgumentParser, argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """Parse *argv* with options and positionals in any order. Tokens after a
    literal ``--`` are returned separately, untouched, as positionals."""
    if "--" in argv:
        split = argv.index("--")
        argv, after = argv[:split], argv[split + 1 :]
    else:
        after = []
    return parser.parse_intermixed_args(argv), after


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns the process exit code."""
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(_TOP_HELP)
        return exits.EXIT_OK
    if argv[0] == "--version":
        print(f"{_PROG} {get_version()}")
        return exits.EXIT_OK
    command, rest = argv[0], argv[1:]
    builders = {"run": _run_parser, "report": _report_parser, "list": _list_parser, "stop": _stop_parser}
    if command not in builders:
        print(
            f"{_PROG}: unknown command {command!r}. Known commands: {', '.join(builders)}. "
            f"Run `{_PROG} --help` for details.",
            file=sys.stderr,
        )
        return exits.EXIT_USAGE
    parser = builders[command]()
    try:
        args, after = _parse(parser, rest)
        if command == "run":
            args.paths = [*args.paths, *after]
        elif command == "report":
            if after and (len(after) > 1 or args.run_id is not None):
                parser.error(f"unexpected arguments after '--': {' '.join(after)}")
            args.run_id = after[0] if after else (args.run_id or LATEST)
            if args.collected and args.diff is None:
                parser.error("--collected compares two runs, so it needs --diff BASE_RUN_ID")
        elif after:
            parser.error(f"unexpected arguments after '--': {' '.join(after)}")
    except SystemExit as exc:
        return exits.EXIT_OK if exc.code in (0, None) else exits.EXIT_USAGE
    if command == "run":
        return _run(args)
    if command == "list":
        return _list(args)
    if command == "stop":
        return _stop(args)
    return _report(args)


if __name__ == "__main__":
    sys.exit(main())
