"""verb.py -- `clagentic-loadout update`.

Installs the release built from a source (a checkout) into the self-managed
per-release venv layout, verifies every console script on --help, atomically
repoints the live venv symlink and keeps the previous release as the rollback
target.

For an install, this verb does NOT reimplement the switch. It
drives the installer script shipped in the source checkout
(scripts/install.sh, venv tier), so the release id, build, verification,
switch and pruning rules live in exactly one place. The verb adds source
resolution, a dry-run plan, a nothing-to-switch short circuit and a JSON
result. Data dir and bin dir are resolved by the installer itself
(CLAGENTIC_LOADOUT_HOME / CLAGENTIC_LOADOUT_BIN_DIR, HOME-derived defaults,
the empty-HOME fail-fast) and read back from its --print-plan output.

`--previous --replacing RELEASE` is the one switch made here (update.restore):
it returns live to the previous release without a source checkout, which the
installer script needs.

Reserved exit codes (the installer's own codes are never passed through):

    0   EXIT_OK              switched, or nothing to switch, or --dry-run.
    1   EXIT_USAGE           bad CLI usage (argparse-level).
    2   EXIT_NO_SOURCE       no usable source: none given or configured, the
                             path is missing, or it carries no installer.
    3   EXIT_INSTALL_FAILED  the build or verification failed, or the switch
                             failed; the live release is untouched.
    4   EXIT_INSTALLER_ERROR the installer refused or died for another reason
                             (unresolvable HOME, no interpreter, killed).
    5   EXIT_NOT_LIVE        --previous: the live release is not the one
                             --replacing names; nothing changed.
    6   EXIT_NO_PREVIOUS     --previous: no live link, or no recorded previous
                             release that is on disk and usable; nothing changed.

Channels (venv tier): the release goes to the channel named by --channel, else
CLAGENTIC_LOADOUT_INSTALL_CHANNEL, else the update.channel user-config key, else
`live` (see update.channel). Any channel other than `live` is installed beside
the live release and leaves it, and the default bin dir, untouched.
`--promote NAME --build TEXT` repoints the live release at channel NAME's current
release and records TEXT as the build that was named for it; nothing is built,
run or checked here, and a promotion is never refused.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from clagentic_loadout._version import get_version
from clagentic_loadout.update.channel import (
    ChannelError,
    ENV_INSTALL_CHANNEL,
    LIVE_CHANNEL,
    ResolvedChannel,
    resolve_channel,
)
from clagentic_loadout.update.data_dir import DataDirError, resolve_data_dir
from clagentic_loadout.update.exits import (
    EXIT_INSTALL_FAILED,
    EXIT_INSTALLER_ERROR,
    EXIT_NO_PREVIOUS,
    EXIT_NO_SOURCE,
    EXIT_NOT_LIVE,
    EXIT_OK,
    EXIT_USAGE,
    UpdateError,
)
from clagentic_loadout.update.restore import (
    live_release as _live_release,
    release_commit as _release_commit,
    restore_command_fields,
    restore_previous,
)
from clagentic_loadout.transport.provider_config import (
    DEFAULT_USER_CONFIG_ROOT,
    USER_CONFIG_FILENAME,
    load_user_config_section,
)

CONFIG_SECTION = "update"
CONFIG_KEY_SOURCE = "source"

#: The installer script's own exit code for a failed build/verify/switch.
_INSTALLER_EXIT_INSTALL_FAILED = 3

_INSTALLER_RELATIVE = Path("scripts") / "install.sh"
_PLAN_KEYS = ("data_dir", "bin_dir", "release_id", "current_release")
_PREVIOUS_RE = re.compile(r"\(previous: ([^)]*)\)")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="update",
        description=(
            "Install the release built from a source checkout through the "
            "verified per-release venv switch: build into venvs/<release id>, "
            "run every console script with --help, repoint the live venv "
            "symlink, keep the previous release as the rollback target. A "
            "failed build or verification leaves the live release untouched. "
            "The source is --source, else the update.source key of the user "
            "config file. Data and bin dirs resolve as scripts/install.sh "
            "resolves them (--data-dir/--bin-dir, CLAGENTIC_LOADOUT_HOME/"
            "CLAGENTIC_LOADOUT_BIN_DIR, then HOME-derived defaults). The "
            "release goes to --channel, else CLAGENTIC_LOADOUT_INSTALL_CHANNEL, "
            f"else the {CONFIG_SECTION}.channel key of the user config file, "
            f"else {LIVE_CHANNEL}; a channel other than {LIVE_CHANNEL} leaves the "
            f"live release alone, and --channel {LIVE_CHANNEL} installs straight "
            "to it. --promote NAME --build TEXT switches the live release to "
            "channel NAME's current release and records the build; it builds "
            "nothing. --previous --replacing RELEASE returns live to the previous "
            "release recorded in the data dir, with no source and nothing built "
            f"(exits {EXIT_NOT_LIVE} when live is not RELEASE, {EXIT_NO_PREVIOUS} "
            "when there is no usable previous release). The result of a live "
            "install or promotion holds the command that does it. Prints a JSON "
            "result on stdout. Exits "
            f"{EXIT_NO_SOURCE} when no usable source resolves, "
            f"{EXIT_INSTALL_FAILED} when the build or verification fails, "
            f"{EXIT_INSTALLER_ERROR} when the installer errors for another reason."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"update {get_version()}",
        help="Show the clagentic-loadout package version and exit.",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Checkout to build the release from (must contain scripts/install.sh). "
        f"Default: the {CONFIG_SECTION}.{CONFIG_KEY_SOURCE} key of the user config file.",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        dest="data_dir",
        help="Base dir holding venvs/ and the live venv symlink "
        "(default: CLAGENTIC_LOADOUT_HOME, else the HOME-derived default).",
    )
    parser.add_argument(
        "--bin-dir",
        default=None,
        dest="bin_dir",
        help="Dir receiving the console-script symlinks "
        "(default: CLAGENTIC_LOADOUT_BIN_DIR, else the HOME-derived default).",
    )
    parser.add_argument(
        "--channel",
        default=None,
        help="Install channel for this release (default: "
        f"{ENV_INSTALL_CHANNEL}, else the {CONFIG_SECTION}.channel key of the "
        f"user config file, else {LIVE_CHANNEL}). {LIVE_CHANNEL} installs "
        "straight to the live release; any other name installs beside it.",
    )
    parser.add_argument(
        "--promote",
        default=None,
        metavar="CHANNEL",
        help="Switch the live release to this channel's current release. "
        "Builds nothing and is never refused; needs --build.",
    )
    parser.add_argument(
        "--build",
        default=None,
        metavar="TEXT",
        help="With --promote: the build that was run on the channel's release "
        "before promoting. Recorded in the result and not run or checked.",
    )
    parser.add_argument(
        "--previous",
        action="store_true",
        help="Switch the live release back to the previous one; needs --replacing. "
        "Builds nothing and reads no source.",
    )
    parser.add_argument(
        "--replacing",
        default=None,
        metavar="RELEASE",
        help="With --previous: the release to take away from live, as a release id "
        "or a full commit. Nothing changes when it is not the live release.",
    )
    parser.add_argument(
        "--config-root",
        default=None,
        dest="config_root",
        help="Override the user-level loadout config root "
        f"(default: {DEFAULT_USER_CONFIG_ROOT}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Print the resolved plan (source, release id, data dir, bin dir, "
        "current and target release) and change nothing.",
    )
    return parser


def resolve_source(cli_source: str | None, config_root: str | Path | None) -> Path:
    """The source path: --source, else update.source from the user config.
    Raises UpdateError naming both places when neither yields a value."""
    if cli_source and cli_source.strip():
        source = cli_source.strip()
        origin = "--source"
    else:
        section = load_user_config_section(CONFIG_SECTION, config_root=config_root)
        configured = section.get(CONFIG_KEY_SOURCE)
        root = Path(config_root) if config_root is not None else DEFAULT_USER_CONFIG_ROOT
        if not isinstance(configured, str) or not configured.strip():
            raise UpdateError(
                "no release source: --source was not given and "
                f"{CONFIG_SECTION}.{CONFIG_KEY_SOURCE} is not set in "
                f"{root / USER_CONFIG_FILENAME}",
                EXIT_NO_SOURCE,
            )
        source = configured.strip()
        origin = f"{CONFIG_SECTION}.{CONFIG_KEY_SOURCE} in {root / USER_CONFIG_FILENAME}"
    path = Path(source).expanduser()
    if not path.exists():
        raise UpdateError(f"source from {origin} does not exist: {path}", EXIT_NO_SOURCE)
    return path.resolve()


def _installer_for(source: Path) -> Path:
    script = source / _INSTALLER_RELATIVE
    if not source.is_dir() or not script.is_file():
        raise UpdateError(
            f"source {source} is not a checkout carrying {_INSTALLER_RELATIVE}; "
            "update drives that installer and cannot build from a bare "
            "sdist or wheel path",
            EXIT_NO_SOURCE,
        )
    return script


def _installer_argv(
    script: Path, source: Path, args: argparse.Namespace, channel: ResolvedChannel | None
) -> list[str]:
    """The installer command. The channel is always passed explicitly, so an
    ambient CLAGENTIC_LOADOUT_INSTALL_CHANNEL can never disagree with the one
    this verb resolved; a promotion passes the channel to promote instead."""
    argv = ["/bin/sh", str(script), "--installer", "venv", "--source", str(source),
            "--no-seed-config"]
    if args.promote:
        argv += ["--promote", args.promote]
    elif channel is not None:
        argv += ["--channel", channel.name]
    if args.data_dir:
        argv += ["--data-dir", args.data_dir]
    if args.bin_dir:
        argv += ["--bin-dir", args.bin_dir]
    return argv


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def _installer_error(proc: subprocess.CompletedProcess[str], what: str) -> UpdateError:
    tail = (proc.stderr or "").strip().splitlines()
    detail = tail[-1] if tail else "no output"
    return UpdateError(
        f"installer {what} (exit {proc.returncode}): {detail}", EXIT_INSTALLER_ERROR
    )


def read_plan(argv: list[str]) -> dict[str, str]:
    """Run the installer's --print-plan and parse its key=value lines."""
    proc = _run([*argv, "--print-plan"])
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise _installer_error(proc, "could not resolve the plan")
    plan: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _PLAN_KEYS:
            plan[key] = value
    missing = [k for k in _PLAN_KEYS if k not in plan]
    if missing:
        raise UpdateError(
            f"installer plan output lacked {missing}; got {proc.stdout!r}",
            EXIT_INSTALLER_ERROR,
        )
    return plan


def _result(
    *,
    previous: str | None,
    live: str | None,
    verified: bool | None,
    switched: bool,
    plan: dict[str, str],
    source: Path,
    dry_run: bool = False,
    reason: str | None = None,
    extra: dict | None = None,
) -> dict:
    out = {
        "previous_release": previous,
        "live_release": live,
        "verified": verified,
        "switched": switched,
        "target_release": plan["release_id"],
        "source": str(source),
        "data_dir": plan["data_dir"],
        "bin_dir": plan["bin_dir"],
        "dry_run": dry_run,
    }
    if reason:
        out["reason"] = reason
    out.update(extra or {})
    return out


def _is_older_commit(source: Path, promoted: str | None, replaced: str | None) -> bool | None:
    """True when *promoted* is a strict ancestor of *replaced* in *source*'s
    history; False when it is not; None when that cannot be told (a commit is
    unrecorded or unknown to the checkout). Only informs the result."""
    if not promoted or not replaced:
        return None
    if promoted == replaced:
        return False
    try:
        proc = _run(["git", "-C", str(source), "merge-base", "--is-ancestor", promoted, replaced])
    except OSError:
        return None
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    return None


def _check_promote_usage(args: argparse.Namespace) -> None:
    if args.promote is not None and not args.promote.strip():
        raise UpdateError("--promote was given an empty value; name the channel to promote", EXIT_USAGE)
    if args.promote:
        if not (args.build and args.build.strip()):
            raise UpdateError(
                "--promote needs --build TEXT naming the build that was run on "
                f"channel {args.promote!r}'s release",
                EXIT_USAGE,
            )
        if args.channel is not None:
            raise UpdateError(
                "--promote and --channel cannot be combined: a promotion switches "
                "the live release and installs nothing to a channel",
                EXIT_USAGE,
            )
    elif args.build:
        raise UpdateError("--build is only meaningful with --promote", EXIT_USAGE)


def _check_restore_usage(args: argparse.Namespace) -> None:
    if not args.previous:
        if args.replacing is not None:
            raise UpdateError("--replacing is only meaningful with --previous", EXIT_USAGE)
        return
    if args.replacing is None or not args.replacing.strip():
        raise UpdateError(
            "--previous needs --replacing RELEASE naming the release to take away "
            "from live (a release id or a full commit)",
            EXIT_USAGE,
        )
    for flag, value in (
        ("--source", args.source), ("--channel", args.channel), ("--promote", args.promote)
    ):
        if value is not None:
            raise UpdateError(f"--previous and {flag} cannot be combined", EXIT_USAGE)


def _run_restore(args: argparse.Namespace) -> tuple[int, dict]:
    try:
        data_dir = resolve_data_dir(args.data_dir, env=os.environ)
    except DataDirError as exc:
        raise UpdateError(str(exc), EXIT_INSTALLER_ERROR) from exc
    return EXIT_OK, restore_previous(data_dir, args.replacing.strip(), dry_run=args.dry_run)


def run_update(args: argparse.Namespace) -> tuple[int, dict | None]:
    _check_restore_usage(args)
    _check_promote_usage(args)
    if args.previous:
        return _run_restore(args)
    code, result = _run_install(args)
    went_live = result.get("promotion") or result.get("channel") == LIVE_CHANNEL
    if went_live and not result["dry_run"]:
        result.update(restore_command_fields(result["data_dir"]))
    return code, result


def _run_install(args: argparse.Namespace) -> tuple[int, dict]:
    try:
        channel = None if args.promote else resolve_channel(
            args.channel, config_root=args.config_root, env=os.environ
        )
    except ChannelError as exc:
        raise UpdateError(str(exc), EXIT_USAGE) from exc
    source = resolve_source(args.source, args.config_root)
    script = _installer_for(source)
    argv = _installer_argv(script, source, args, channel)
    plan = read_plan(argv)
    current = plan["current_release"] or None
    target = plan["release_id"]
    if channel is None:
        return _run_promote(args, argv, plan, source, current, target)
    in_channel = channel.name != LIVE_CHANNEL
    channel_fields: dict = {"channel": channel.name, "channel_source": channel.source}
    if in_channel:
        channel_fields.update(channel_release=current, channel_previous_release=current)
    live_now = _live_release(plan["data_dir"]) if in_channel else current

    if args.dry_run:
        return EXIT_OK, _result(
            previous=live_now, live=live_now, verified=None, switched=False,
            plan=plan, source=source, dry_run=True, extra=channel_fields,
        )
    if current == target:
        where = f"channel {channel.name}" if in_channel else "live release"
        print(
            f"update: {where} release {current} already equals the source's release; "
            "nothing to switch.",
            file=sys.stderr,
        )
        return EXIT_OK, _result(
            previous=live_now, live=live_now, verified=None, switched=False,
            plan=plan, source=source,
            reason=f"already in channel {channel.name}" if in_channel else "already live",
            extra=channel_fields,
        )

    proc = _run(argv)
    sys.stderr.write(proc.stderr)
    if proc.returncode == _INSTALLER_EXIT_INSTALL_FAILED:
        raise UpdateError(
            f"build or verification of release {target} from {source} failed; "
            f"{'channel ' + channel.name if in_channel else 'live'} release is still "
            f"{current or 'none'}",
            EXIT_INSTALL_FAILED,
        )
    if proc.returncode != 0:
        raise _installer_error(proc, "failed")

    previous = current
    found = _PREVIOUS_RE.search(proc.stderr)
    if found:
        previous = None if found.group(1) == "none" else found.group(1)
    if in_channel:
        live = _live_release(plan["data_dir"])
        channel_fields.update(channel_release=target, channel_previous_release=previous)
        return EXIT_OK, _result(
            previous=live, live=live, verified=True, switched=False,
            plan=plan, source=source, extra=channel_fields,
        )
    live = _live_release(plan["data_dir"])
    return EXIT_OK, _result(
        previous=previous, live=live, verified=True, switched=live != current,
        plan=plan, source=source, extra=channel_fields,
    )


def _run_promote(
    args: argparse.Namespace,
    argv: list[str],
    plan: dict[str, str],
    source: Path,
    current: str | None,
    target: str,
) -> tuple[int, dict | None]:
    """Switch live to channel `args.promote`'s current release (*target*).
    Nothing is built, run or refused: the build text and both commits are
    recorded, and a promoted commit older than the live one is stated."""
    data_dir = plan["data_dir"]
    promoted_commit = _release_commit(data_dir, target)
    replaced_commit = _release_commit(data_dir, current)
    older = _is_older_commit(source, promoted_commit, replaced_commit)
    extra = {
        "channel": args.promote,
        "promotion": True,
        "build": args.build.strip(),
        "promoted_commit": promoted_commit,
        "replaced_live_commit": replaced_commit,
        "promoted_commit_older_than_live": older,
    }
    if older is None:
        extra["commit_order"] = "unknown"
    if older:
        print(
            f"update: the promoted commit {promoted_commit} is older than the live "
            f"commit {replaced_commit} it replaces; switching as asked.",
            file=sys.stderr,
        )
    if args.dry_run:
        return EXIT_OK, _result(
            previous=current, live=current, verified=None, switched=False,
            plan=plan, source=source, dry_run=True, extra=extra,
        )
    if current == target:
        print(
            f"update: live release {current} already is channel {args.promote}'s "
            "release; nothing to switch.",
            file=sys.stderr,
        )
        return EXIT_OK, _result(
            previous=current, live=current, verified=None, switched=False,
            plan=plan, source=source, reason="already live", extra=extra,
        )
    proc = _run(argv)
    sys.stderr.write(proc.stderr)
    if proc.returncode == _INSTALLER_EXIT_INSTALL_FAILED:
        raise UpdateError(
            f"switching live to channel {args.promote!r}'s release {target} failed; "
            f"live release is still {current or 'none'}",
            EXIT_INSTALL_FAILED,
        )
    if proc.returncode != 0:
        raise _installer_error(proc, "failed")
    previous = current
    found = _PREVIOUS_RE.search(proc.stderr)
    if found:
        previous = None if found.group(1) == "none" else found.group(1)
    live = _live_release(data_dir)
    return EXIT_OK, _result(
        previous=previous, live=live, verified=None, switched=live != current,
        plan=plan, source=source, extra=extra,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    if argv is None:
        argv = sys.argv[1:]
    if any(a in ("--help", "-h") for a in argv):
        parser.print_help()
        return EXIT_OK
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    try:
        code, result = run_update(args)
    except UpdateError as exc:
        print(f"update: {exc}", file=sys.stderr)
        return exc.exit_code
    print(json.dumps(result, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
