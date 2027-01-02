"""process_tree -- end a process and everything it started, wherever it went.

Killing a child's process group is not enough when the child starts a command
in a session of its own (a test verb starting its test runner does exactly
that): the group kill never reaches it and it is left running. The one
primitive here, shared by every caller that has to end a command (push
verification, the test verb's foreground and detached runs, `test stop`,
review carriers), finds the processes a leader started by its parent links and
by the sessions and groups those processes lead, and kills them all, repeating
until none is left to catch a process that forked while the sweep ran.

It reads ``/proc``. Where that is unavailable only the leader's process group
is signalled. A process that daemonised (its parent exited, and it shares no
session or group with anything in the tree) cannot be found and is not reached.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout import proc_files
from clagentic_loadout.bounded_capture import TailBuffer, join_capture, start_tail_capture

#: Seconds run_to_tail waits for the rest of a command's output once the
#: command has ended.
_OUTPUT_GRACE_SECONDS = 0.5

#: Seconds the sweep keeps looking for survivors before it reports failure.
DEFAULT_SETTLE_SECONDS = 5.0

_PROC = Path("/proc")
_ROUND_PAUSE = 0.01
# Fields of /proc/<pid>/stat after the parenthesised command name.
_STATE_FIELD, _PPID_FIELD, _PGRP_FIELD, _SESSION_FIELD, _TICKS_FIELD = 0, 1, 2, 3, 19
_DEAD_STATES = frozenset("ZX")


@dataclass(frozen=True)
class _Proc:
    pid: int
    ppid: int
    pgrp: int
    session: int
    ticks: int
    state: str


def _read(pid: int) -> _Proc | None:
    fields = proc_files.stat_fields(_PROC, pid)
    try:
        return _Proc(
            pid,
            int(fields[_PPID_FIELD]),
            int(fields[_PGRP_FIELD]),
            int(fields[_SESSION_FIELD]),
            int(fields[_TICKS_FIELD]),
            fields[_STATE_FIELD],
        )
    except (IndexError, ValueError):
        return None


def _scan() -> dict[int, _Proc]:
    try:
        names = os.listdir(_PROC)
    except OSError:
        return {}
    table: dict[int, _Proc] = {}
    for name in names:
        if name.isdigit():
            proc = _read(int(name))
            if proc is not None:
                table[proc.pid] = proc
    return table


def _tree(table: dict[int, _Proc], known: dict[int, int], leader: int) -> list[_Proc]:
    """The leader's tree in *table*: the leader and the processes seen in
    earlier rounds (*known*: pid to start ticks, so a reused pid is not one),
    their descendants, and every process in a group or session one of them
    leads. The caller's own groups and pid are never part of it."""
    own = {os.getpid(), 0, 1}
    shielded = {os.getpgrp(), os.getsid(0)}
    members: dict[int, _Proc] = {}
    for pid in [leader, *known]:
        proc = table.get(pid)
        if proc is not None and known.get(pid, proc.ticks) == proc.ticks and pid not in own:
            members[pid] = proc
    changed = True
    while changed:
        changed = False
        # Only a group or session a member actually leads is followed, so a
        # leader that shares the caller's session cannot widen the sweep to it.
        led = {
            pid for pid, proc in members.items() if pid not in shielded and proc.pid in (proc.pgrp, proc.session)
        }
        for proc in table.values():
            if proc.pid in members or proc.pid in own:
                continue
            if proc.ppid in members or proc.pgrp in led or proc.session in led:
                members[proc.pid] = proc
                changed = True
    return list(members.values())


def end_process_tree(leader_pid: int, *, settle_seconds: float = DEFAULT_SETTLE_SECONDS) -> bool:
    """SIGKILL the process *leader_pid* and every process it started, in whatever
    session, until none is alive. Call it while the leader is still running or
    unreaped, so its pid cannot belong to anyone else. Returns True when the tree
    is gone, False when a process was not ours to signal or was still alive after
    *settle_seconds*; before returning False it also SIGKILLs the leader's process
    group once, so no caller needs a fallback of its own."""
    if leader_pid <= 1 or leader_pid == os.getpid():
        raise ValueError(f"refusing to end the process tree of pid {leader_pid}")
    if not _PROC.is_dir():
        try:
            os.killpg(leader_pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return True
    known: dict[int, int] = {}
    deadline = time.monotonic() + settle_seconds
    refused = False
    while True:
        members = _tree(_scan(), known, leader_pid)
        known.update({proc.pid: proc.ticks for proc in members})
        alive = [proc for proc in members if proc.state not in _DEAD_STATES]
        if not alive:
            return True
        if refused or time.monotonic() >= deadline:
            # Last resort, so a caller that gets False still has the leader's
            # own group ended.
            with contextlib.suppress(OSError):
                os.killpg(leader_pid, signal.SIGKILL)
            return False
        for proc in alive:
            try:
                os.kill(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                refused = True
        time.sleep(_ROUND_PAUSE)


def run_to_completion(
    argv: list[str], *, timeout: float, env: dict[str, str] | None = None, cwd: str | None = None
) -> subprocess.CompletedProcess:
    """`subprocess.run` with captured text output whose *timeout* ends the
    command's whole tree. Killing the command alone leaves a helper holding the
    pipes, and the read then waits for it past the bound. The command gets a
    session of its own, so it has no controlling terminal to prompt on.

    Raises subprocess.TimeoutExpired."""
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
        cwd=cwd,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            end_process_tree(proc.pid)
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def run_to_tail(
    argv: list[str], *, timeout: float, limit: int, cwd: str, env: dict[str, str] | None = None
) -> tuple[int, TailBuffer]:
    """Run a command with no input, keeping at most the last *limit* bytes of
    each stream; returns its exit code and its standard output. A timeout ends
    the whole tree. A command that ends and leaves a child holding its output
    does not hold the caller: what is left of its process group is ended.

    Raises OSError when it cannot be started, subprocess.TimeoutExpired."""
    # Not a `with` block: its exit closes the pipes, and closing one waits for
    # the reader that is blocked on it.
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    out, _err, readers = start_tail_capture(proc, limit)
    try:
        code = proc.wait(timeout)
    except BaseException:
        end_process_tree(proc.pid)
        raise
    finally:
        _release(proc, readers)
    return code, out


def _release(proc: "subprocess.Popen[bytes]", readers: list) -> None:
    """Wait briefly for the readers, end the group that still holds a pipe, and
    close what can be closed. A holder that left the group keeps its pipe and
    the daemon thread reading it."""
    join_capture(readers, _OUTPUT_GRACE_SECONDS)
    if any(reader.is_alive() for reader in readers):
        # The group id stays taken while a member lives, reaped leader or not.
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        join_capture(readers, _OUTPUT_GRACE_SECONDS)
    for reader, stream in zip(readers, (proc.stdout, proc.stderr)):
        if not reader.is_alive():
            stream.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(_OUTPUT_GRACE_SECONDS)


@contextlib.contextmanager
def raise_on_termination() -> Iterator[None]:
    """For the duration of the block, a catchable termination signal (SIGTERM, SIGHUP)
    raises ``SystemExit(128 + signal)`` in the main thread instead of killing the
    process outright, so the caller's cleanup (ending its command's tree, recording
    the run) runs. Outside the main thread, where handlers cannot be set, it does
    nothing."""
    def handler(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous: dict[int, object] = {}
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            previous[number] = signal.signal(number, handler)
        except ValueError:
            break
    try:
        yield
    finally:
        for number, old in previous.items():
            # signal.signal returns None for a handler not installed from Python;
            # the default action is the closest restore.
            signal.signal(number, signal.SIG_DFL if old is None else old)  # type: ignore[arg-type]


__all__ = [
    "DEFAULT_SETTLE_SECONDS",
    "end_process_tree",
    "raise_on_termination",
    "run_to_completion",
    "run_to_tail",
]
