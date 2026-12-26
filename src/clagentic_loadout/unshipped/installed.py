"""installed -- the commits on the default branch that the installed version does
not have.

The installed version is the first full commit id the user's version command
prints. The command runs without a shell, outside any checkout.
"""

from __future__ import annotations

import re
import subprocess
import tempfile

from clagentic_loadout.bounded_capture import join_capture, start_tail_capture
from clagentic_loadout.process_tree import end_process_tree
from clagentic_loadout.unshipped.git_read import Checkout
from clagentic_loadout.unshipped.origin import RemoteRefs
from clagentic_loadout.unshipped.report import Part

VERSION_TIMEOUT_SECONDS = 20
_OUTPUT_LIMIT = 1024 * 1024
_COMMIT_ID_RE = re.compile(rb"(?<![0-9A-Za-z])[0-9a-fA-F]{40}(?![0-9A-Za-z])")


class VersionUnknown(Exception):
    """The installed version cannot be had. The message names the command's
    executable only: an argument can carry a secret."""


def installed_commit(command: tuple[str, ...]) -> str:
    if not command:
        raise VersionUnknown("no version_command is configured for this repository")
    name = command[0]
    with tempfile.TemporaryDirectory(prefix="loadout-unshipped-") as neutral:
        try:
            proc = subprocess.Popen(
                list(command),
                cwd=neutral,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise VersionUnknown(f"the version command {name!r} could not start: {exc.strerror}") from exc
        with proc:
            out, _err, readers = start_tail_capture(proc, _OUTPUT_LIMIT)
            try:
                code = proc.wait(VERSION_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as exc:
                end_process_tree(proc.pid)
                raise VersionUnknown(
                    f"the version command {name!r} did not finish in {VERSION_TIMEOUT_SECONDS} seconds"
                ) from exc
            join_capture(readers, 5)
    if code != 0:
        raise VersionUnknown(f"the version command {name!r} exited {code}")
    found = _COMMIT_ID_RE.search(out.value())
    if found is None:
        raise VersionUnknown(f"the version command {name!r} printed no full commit id")
    return found.group().decode("ascii").lower()


def not_installed(checkout: Checkout, remote: RemoteRefs, command: tuple[str, ...], *, now: float) -> Part:
    try:
        installed = installed_commit(command)
    except VersionUnknown as exc:
        return Part.unknown(str(exc))
    if not remote.default_tip:
        return Part.unknown("the origin names no default branch")
    present = checkout.present_commits([installed, remote.default_tip])
    if remote.default_tip not in present:
        return Part.unknown(
            f"the default branch tip {remote.default_tip} is not in the checkout; no fetch is made"
        )
    if installed not in present:
        return Part.unknown(f"the installed commit {installed} is not in the checkout")
    default = present[remote.default_tip]
    part = Part()
    if checkout.status("merge-base", "--is-ancestor", installed, default) != 0:
        part.notes.append(f"the installed commit {installed} is not an ancestor of the default branch")
    out = checkout.read(
        "rev-list", "--first-parent", "--reverse", "--format=%ct%x09%s", f"{installed}..{default}"
    )
    commit = ""
    for line in out.splitlines():
        if line.startswith("commit "):
            commit = line.removeprefix("commit ")
            continue
        landed, _, subject = line.partition("\t")
        part.entries.append(
            {"commit": commit, "subject": subject, "age_seconds": max(0, int(now) - int(landed))}
        )
    return part
