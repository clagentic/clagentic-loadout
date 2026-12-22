"""repo_test.liveness — tell a still-running detached run from one that died.

A pid alone is not enough: once a process ends its pid can be handed to an
unrelated one. The identity recorded at start is the pid plus the process start
time (clock ticks since boot, from ``/proc/<pid>/stat``) plus the boot id, so a
reused pid, or the same pid after a reboot, never reads as the run being alive.
A zombie (exited, not yet reaped) is not alive. Where ``/proc`` cannot be read the
identity carries the pid only and liveness falls back to a signal-0 probe.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_PROC = Path("/proc")
_BOOT_ID = _PROC / "sys" / "kernel" / "random" / "boot_id"
# Fields of /proc/<pid>/stat after the parenthesised command name: state is the
# first, the start time is the twentieth.
_STATE_FIELD = 0
_START_TICKS_FIELD = 19
_PPID_FIELD = 1
_UNIFIED_CGROUP_PREFIX = "0::"
_DEAD_STATES = frozenset("ZX")


def _boot_id() -> str | None:
    try:
        text = _BOOT_ID.read_text().strip()
    except OSError:
        return None
    return text or None


def _stat_fields(pid: int) -> tuple[str, int] | None:
    """(state, start ticks) of *pid*, or None when it has gone or cannot be read."""
    try:
        stat = (_PROC / str(pid) / "stat").read_text()
    except OSError:
        return None
    # The command name may contain spaces and parentheses; the rest starts after
    # the last closing parenthesis.
    fields = stat.rpartition(")")[2].split()
    try:
        return fields[_STATE_FIELD], int(fields[_START_TICKS_FIELD])
    except (IndexError, ValueError):
        return None


def capture_identity(pid: int) -> dict[str, Any]:
    """The identity of the live process *pid*, to record at start."""
    fields = _stat_fields(pid)
    return {
        "pid": pid,
        "start_ticks": fields[1] if fields is not None else None,
        "boot_id": _boot_id(),
    }


def _parent_pid(pid: int) -> int | None:
    try:
        stat = (_PROC / str(pid) / "stat").read_text()
    except OSError:
        return None
    fields = stat.rpartition(")")[2].split()
    try:
        return int(fields[_PPID_FIELD])
    except (IndexError, ValueError):
        return None


def cgroup_of(pid: int) -> tuple[str | None, str | None]:
    """(cgroup path, reason) of *pid*: the path is the unified (v2) hierarchy's when the
    host has one, else the first hierarchy listed; None with the reason when the file
    cannot be read or names no hierarchy, as on a host without /proc."""
    try:
        text = (_PROC / str(pid) / "cgroup").read_text()
    except OSError as exc:
        return None, f"cannot read /proc/{pid}/cgroup: {exc.strerror or type(exc).__name__}"
    paths = [line.split(":", 2)[2] for line in text.splitlines() if line.count(":") >= 2]
    unified = [line.split(":", 2)[2] for line in text.splitlines() if line.startswith(_UNIFIED_CGROUP_PREFIX)]
    chosen = (unified or paths or [None])[0]
    if not chosen:
        return None, f"/proc/{pid}/cgroup names no cgroup"
    return chosen, None


def capture_placement(pid: int) -> dict[str, Any]:
    """Where the live process *pid* lives, to record at start beside its identity: its
    parent pid and its cgroup path, so a process killed without a trace can be traced to
    what ended its cgroup. Read only; an unreadable value is null (the cgroup with a
    reason) and never an error."""
    cgroup, reason = cgroup_of(pid)
    return {"parent_pid": _parent_pid(pid), "cgroup": cgroup, "cgroup_unavailable": reason}


def is_alive(identity: Mapping[str, Any]) -> bool:
    """Whether the process *identity* names is still running."""
    pid = identity.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    ticks = identity.get("start_ticks")
    if isinstance(ticks, int) and not isinstance(ticks, bool):
        recorded_boot = identity.get("boot_id")
        if isinstance(recorded_boot, str) and recorded_boot != _boot_id():
            return False
        fields = _stat_fields(pid)
        return fields is not None and fields[0] not in _DEAD_STATES and fields[1] == ticks
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def group_gone(pgid: object) -> bool:
    """Whether no process remains in the process group *pgid* names. True only when
    the signal-0 probe reports no such group; a permission refusal or any other error
    is not proof the group is empty, so it reads as not gone. A zombie still counts
    as a member until it is reaped."""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


__all__ = ["capture_identity", "capture_placement", "cgroup_of", "group_gone", "is_alive"]
