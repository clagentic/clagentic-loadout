"""repo_test.runner — run one declared test command and capture its output.

The command is run without a shell, with no stdin, in its own session so a
timeout can end the whole process tree it started. Its combined output goes to a
log file; its own exit code is reported as data and is never this process's exit
code.
"""

from __future__ import annotations

import math
import os
import select
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.process_tree import end_process_tree
from clagentic_loadout.push.push_redaction import TRUNCATION_MARKER, redact_then_bound
from clagentic_loadout.repo_test.process_uids import UidWatcher


@dataclass(frozen=True)
class CommandOutcome:
    """How the command ended. ``exit_code`` is None when it never produced one;
    ``problem`` then says why."""

    exit_code: int | None
    problem: str | None
    # User ids the command's session was seen running as.
    process_uids: frozenset[int] = frozenset()
    # True when the command was ended for passing its timeout.
    timed_out: bool = False


# How often the exit is polled for where it cannot be waited on through a pidfd.
_EXIT_POLL = 0.002
# The longest single block on a pidfd, so a signal handler that did not interrupt
# it still runs soon.
_EXIT_BLOCK_MAX = 0.5


def _plain_wait(proc: subprocess.Popen[bytes], timeout_seconds: float | None) -> tuple[bool, bool, int | None]:
    try:
        return True, False, proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return False, False, None


def _exit_poller(pid: int) -> tuple[int, select.poll] | None:
    """A pidfd of *pid* and a poll object that wakes when it exits, or None where
    the platform or this process cannot have one."""
    if not (hasattr(os, "pidfd_open") and hasattr(select, "poll")):
        return None
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return None
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    return fd, poller


def _await_exit(proc: subprocess.Popen[bytes], timeout_seconds: float | None) -> tuple[bool, bool, int | None]:
    """Wait for *proc* to exit. Returns (exited, held, code): *held* is True when
    the leader has exited but is not yet reaped, so its pid cannot belong to any
    other process and its /proc entry still shows its final user ids.

    The wait blocks on a pidfd where there is one and polls otherwise. Where the
    platform lacks waitid or WNOWAIT, or the child cannot be waited on without
    reaping it, this falls back to a plain wait and *held* is False."""
    if not (hasattr(os, "waitid") and hasattr(os, "WNOWAIT") and hasattr(os, "WNOHANG")):
        return _plain_wait(proc, timeout_seconds)
    flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    exit_poller = _exit_poller(proc.pid)
    woken = False
    try:
        while True:
            try:
                if os.waitid(os.P_PID, proc.pid, flags) is not None:
                    return True, True, None
            except OSError:
                # ECHILD (child not waitable) or ENOSYS/EINVAL (WNOWAIT unsupported):
                # either way the plain wait gets only the time not already spent.
                remaining = None if deadline is None else max(deadline - time.monotonic(), 0)
                return _plain_wait(proc, remaining)
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False, False, None
            if exit_poller is None or woken:
                # A pidfd that reads as exited while the child cannot be waited on
                # yet would otherwise spin.
                time.sleep(_EXIT_POLL)
                woken = False
            else:
                block = _EXIT_BLOCK_MAX if remaining is None else min(remaining, _EXIT_BLOCK_MAX)
                woken = bool(exit_poller[1].poll(math.ceil(block * 1000)))
    finally:
        if exit_poller is not None:
            os.close(exit_poller[0])


def run_command(
    argv: Sequence[str],
    cwd: Path,
    log_path: Path,
    timeout_seconds: float | None,
    stdout_path: Path | None = None,
    on_spawn: Callable[[int], None] | None = None,
    env: Mapping[str, str] | None = None,
    pass_fds: Sequence[int] = (),
    watch_uids: bool = True,
    report_path: Path | None = None,
) -> CommandOutcome:
    """Run *argv*. Its combined output goes to *log_path*; when *stdout_path* is
    given, its standard output goes there instead and only its standard error is
    left in the log. *on_spawn* is called with the command's pid (also its process
    group and session id) once it has started. *env* is the process environment
    (default: the caller's); *pass_fds* are the descriptors the command inherits.
    *watch_uids* False samples no user ids, for a command whose output has no owner
    to check; *report_path* is where the command is expected to write its report."""
    try:
        with open(log_path, "wb") as log, (
            open(stdout_path, "wb") if stdout_path is not None else nullcontext(None)
        ) as stdout_file:
            proc = subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=None if env is None else dict(env),
                stdin=subprocess.DEVNULL,
                stdout=log if stdout_file is None else stdout_file,
                stderr=subprocess.STDOUT if stdout_file is None else log,
                start_new_session=True,
                pass_fds=tuple(pass_fds),
            )
            watcher = UidWatcher(proc.pid, report_path) if watch_uids else None
            if watcher is not None:
                watcher.start()
            stopped = False
            try:
                if on_spawn is not None:
                    on_spawn(proc.pid)
                exited, held, code = _await_exit(proc, timeout_seconds)
                if not exited:
                    tree_ended = end_process_tree(proc.pid)
                    proc.wait()
                    stopped = True
                    problem = f"timed out after {timeout_seconds} seconds"
                    if not tree_ended:
                        problem += "; part of the command's process tree could not be ended"
                    seen = frozenset() if watcher is None else watcher.stop()
                    return CommandOutcome(None, problem, seen, timed_out=True)
                # The leader is still a zombie here, so this last sample reads only
                # its own pid before it can be reused.
                stopped = True
                uids = frozenset() if watcher is None else watcher.stop(sample_leader_last=held)
                code = proc.wait()
            except BaseException:
                # A termination signal, an interrupt or a failure while waiting:
                # the command is in a session of its own, so it would outlive us.
                if proc.poll() is None:
                    end_process_tree(proc.pid)
                    proc.wait()
                raise
            finally:
                if not stopped and watcher is not None:
                    watcher.stop()
    except FileNotFoundError:
        # Popen raises this for a missing working directory as well as a missing
        # executable; name the one that is actually missing.
        if not cwd.is_dir():
            return CommandOutcome(None, f"working directory not found: {str(cwd)!r} (command {argv[0]!r} was not started)")
        return CommandOutcome(None, f"command not found: {argv[0]!r} (working directory {str(cwd)!r})")
    except OSError as exc:
        return CommandOutcome(None, f"cannot run {argv[0]!r}: {exc}")
    return CommandOutcome(code, None, uids)


TAIL_MAX_CHARS = 8 * 1024

#: How much of the end of a log is read to build the tail.
_LOG_WINDOW_BYTES = 64 * 1024


def log_tail(log_path: Path, lines: int) -> str:
    """The last *lines* lines of the run's output, for a failure message, never
    longer than TAIL_MAX_CHARS characters. Only the last _LOG_WINDOW_BYTES of the
    log are read; when that cut the log, its partial first line is dropped, and
    the rest is redacted whole before it is cut to size (see
    `redact_then_bound`), so a secret straddling either cut leaves no fragment."""
    try:
        with open(log_path, "rb") as log:
            size = log.seek(0, os.SEEK_END)
            start = max(0, size - _LOG_WINDOW_BYTES)
            log.seek(start)
            text = log.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return redact_then_bound(
        text,
        max_chars=TAIL_MAX_CHARS - len(TRUNCATION_MARKER),
        max_lines=lines,
        start_cut=start > 0,
    )


def describe_exit(code: int) -> str:
    """How a command's exit reads in a problem text. A negative code is the
    signal that killed it (subprocess reports -N for signal N); the number stands
    alone when the platform has no name for it."""
    if code >= 0:
        return f"exited {code}"
    try:
        return f"was killed by signal {-code} ({signal.Signals(-code).name})"
    except ValueError:
        return f"was killed by signal {-code}"


__all__ = ["CommandOutcome", "TAIL_MAX_CHARS", "describe_exit", "log_tail", "run_command"]
