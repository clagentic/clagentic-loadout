"""installed -- the commits on the default branch that the installed version does
not have.

The installed version is the first full commit id the user's version command
prints. The command runs without a shell, outside any checkout.
"""

from __future__ import annotations

import re
import subprocess
import tempfile

from clagentic_loadout.process_tree import run_to_tail
from clagentic_loadout.unshipped.git_read import Checkout
from clagentic_loadout.unshipped.origin import RemoteRefs
from clagentic_loadout.unshipped.report import Part, Reason, reason_for

VERSION_TIMEOUT_SECONDS = 20
_OUTPUT_LIMIT = 1024 * 1024
_COMMIT_ID_RE = re.compile(rb"(?<![0-9A-Za-z])[0-9a-fA-F]{40}(?![0-9A-Za-z])")


def installed_commit(command: tuple[str, ...]) -> str:
    """Raises Reason, which names the command's executable only: an argument can
    carry a secret."""
    if not command:
        raise Reason("no version_command is configured for this repository")
    name = command[0]
    with tempfile.TemporaryDirectory(prefix="loadout-unshipped-") as neutral:
        try:
            code, out = run_to_tail(
                list(command), timeout=VERSION_TIMEOUT_SECONDS, limit=_OUTPUT_LIMIT, cwd=neutral
            )
        except OSError as exc:
            raise Reason(reason_for(f"starting the version command {name!r}", exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise Reason(
                f"the version command {name!r} did not finish in {VERSION_TIMEOUT_SECONDS} seconds"
            ) from exc
    if code != 0:
        raise Reason(f"the version command {name!r} exited {code}")
    found = _COMMIT_ID_RE.search(out.value())
    if found is None:
        raise Reason(f"the version command {name!r} printed no full commit id")
    return found.group().decode("ascii").lower()


def not_installed(checkout: Checkout, refs: RemoteRefs, command: tuple[str, ...], *, now: float) -> Part:
    installed = installed_commit(command)
    if not refs.default_tip:
        return Part.unknown("the origin names no default branch")
    present = checkout.present_commits([installed, refs.default_tip])
    if refs.default_tip not in present:
        return Part.unknown(
            f"the default branch tip {refs.default_tip} is not in the checkout; no fetch is made"
        )
    if installed not in present:
        return Part.unknown(f"the installed commit {installed} is not in the checkout")
    default = present[refs.default_tip]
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
