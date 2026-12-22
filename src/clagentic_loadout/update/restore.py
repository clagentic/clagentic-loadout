"""restore.py -- return the live release to the previous one, from disk alone.

Reads the layout scripts/install.sh writes (``<data dir>/venv`` linking
``venvs/<release id>``, the previous live release id in ``<data dir>/previous-live``)
and repoints the live link with one rename. It is Python, not the installer script,
because that script needs a source checkout and this must work without one. Nothing
is built, downloaded or removed.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

from clagentic_loadout.update.exits import (
    EXIT_INSTALL_FAILED,
    EXIT_NO_PREVIOUS,
    EXIT_NOT_LIVE,
    UpdateError,
)

_LIVE_LINK = "venv"
_RELEASES = "venvs"
_PREVIOUS_RECORD = "previous-live"
#: File at the root of each venv-tier release holding `commit=<sha>`.
_SOURCE_COMMIT_FILE = "clagentic-loadout-source-commit"
_UMBRELLA_SCRIPT = "clagentic-loadout"
_SCRIPT_PREFIX = "loadout-"
_PROBE_TIMEOUT_SECONDS = 60


def live_release(data_dir: str | Path) -> str | None:
    """The release id the live link points at, None when there is no live link."""
    live = Path(data_dir) / _LIVE_LINK
    if not live.is_symlink():
        return None
    target = os.readlink(live)
    prefix = _RELEASES + "/"
    return target[len(prefix):] if target.startswith(prefix) else None


def release_commit(data_dir: str | Path, release: str | None) -> str | None:
    """The full source commit recorded in release *release*, or None when the
    release has no usable record (editable, no git metadata, missing)."""
    if not release:
        return None
    record = Path(data_dir) / _RELEASES / release / _SOURCE_COMMIT_FILE
    try:
        lines = record.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key == "commit" and value and value != "unknown":
            return value
    return None


def _recorded_previous(data_dir: Path) -> str | None:
    try:
        value = (data_dir / _PREVIOUS_RECORD).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


def _run_help(script: Path, *verb: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [str(script), *verb, "--help"], capture_output=True, text=True,
            check=False, timeout=_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _unusable_reason(release_dir: Path) -> str | None:
    """Why the console scripts of *release_dir* cannot be run, None when they can."""
    bin_dir = release_dir / "bin"
    umbrella = bin_dir / _UMBRELLA_SCRIPT
    if not umbrella.is_file():
        return f"{umbrella} is missing"
    for script in [umbrella, *sorted(bin_dir.glob(_SCRIPT_PREFIX + "*"))]:
        done = _run_help(script)
        if done is None or done.returncode != 0:
            return f"{script} --help does not run"
    return None


def _previous_release(data_dir: Path, live: str) -> str:
    """The recorded previous release, checked to be on disk and usable."""

    def refuse(detail: str) -> UpdateError:
        return UpdateError(
            f"{detail}; data dir {data_dir}; the live release is unchanged", EXIT_NO_PREVIOUS
        )

    previous = _recorded_previous(data_dir)
    if previous is None or previous == live:
        raise refuse("no previous release is recorded")
    release_dir = data_dir / _RELEASES / previous
    if Path(previous).name != previous or previous == ".." or not release_dir.is_dir():
        raise refuse(f"the folder of the previous release {previous} is gone")
    reason = _unusable_reason(release_dir)
    if reason:
        raise refuse(f"the previous release {previous} is not usable: {reason}")
    return previous


def _replace_link(data_dir: Path, release: str) -> None:
    tmp = data_dir / f".venv.restore.{os.getpid()}"
    try:
        tmp.unlink(missing_ok=True)
        os.symlink(f"{_RELEASES}/{release}", tmp)
        os.replace(tmp, data_dir / _LIVE_LINK)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise UpdateError(
            f"could not switch {data_dir / _LIVE_LINK} to release {release}: {exc}; "
            "the live release is unchanged",
            EXIT_INSTALL_FAILED,
        ) from exc


def _record_previous(data_dir: Path, release: str) -> None:
    """Mirrors the installer: a record that cannot be written is a warning, since
    the switch has already happened."""
    tmp = data_dir / f".{_PREVIOUS_RECORD}.{os.getpid()}"
    try:
        tmp.write_text(release + "\n")
        os.replace(tmp, data_dir / _PREVIOUS_RECORD)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        print(
            f"update: warning: could not record the replaced release {release} in "
            f"{data_dir / _PREVIOUS_RECORD}: {exc}",
            file=sys.stderr,
        )


def restore_previous(data_dir: Path, replacing: str, *, dry_run: bool) -> dict:
    """Switch live from the release *replacing* names (release id or full commit)
    to the recorded previous one. Raises UpdateError when live is left unchanged."""
    live = live_release(data_dir)
    if live is None:
        raise UpdateError(
            f"there is no live link at {data_dir / _LIVE_LINK} (data dir {data_dir}); "
            "nothing was changed. The pipx, uv and pip install tiers keep no "
            "previous release",
            EXIT_NO_PREVIOUS,
        )
    if replacing not in (live, release_commit(data_dir, live)):
        raise UpdateError(
            f"the live release is {live}, not the named {replacing}; nothing was "
            f"changed (data dir {data_dir})",
            EXIT_NOT_LIVE,
        )
    previous = _previous_release(data_dir, live)
    result = {
        "previous_release": live,
        "live_release": live,
        "target_release": previous,
        "data_dir": str(data_dir),
        "switched": False,
        "dry_run": dry_run,
    }
    if dry_run:
        return result
    _replace_link(data_dir, previous)
    now_live = live_release(data_dir)
    if now_live != previous:
        raise UpdateError(
            f"read back of {data_dir / _LIVE_LINK} names {now_live or 'no release'}, "
            f"not the restored release {previous}",
            EXIT_INSTALL_FAILED,
        )
    _record_previous(data_dir, live)
    result.update(live_release=now_live, switched=True)
    return result


def restore_command_fields(data_dir: str | Path) -> dict:
    """``restore_command``: the command that returns to the kept release, as a full
    path into that release's folder; else null with ``restore_command_reason``."""
    data = Path(data_dir).absolute()

    def none(reason: str) -> dict:
        return {"restore_command": None, "restore_command_reason": reason}

    live = live_release(data)
    previous = _recorded_previous(data)
    if live is None or previous is None or previous == live:
        return none("no previous release is kept")
    script = data / _RELEASES / previous / "bin" / _UMBRELLA_SCRIPT
    if not script.is_file():
        return none(f"the kept release {previous} has no {_UMBRELLA_SCRIPT} script")
    done = _run_help(script, "update")
    if done is None or done.returncode != 0 or "--previous" not in done.stdout:
        return none(f"the kept release {previous} does not have the restore command")
    return {
        "restore_command": shlex.join(
            [str(script), "update", "--previous", "--replacing", live, "--data-dir", str(data)]
        )
    }
