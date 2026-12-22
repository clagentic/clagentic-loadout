"""repo_test.process_uids — which user ids the test command's process tree ran as.

A declared command may re-execute itself as a different unprivileged user partway
through, so the runner cannot know in advance which user will own the report it
creates. Instead the runner samples the command's session while it runs and keeps
every user id it sees; the report's owner must be one of them (or the caller).

Sampling is best effort: a process that held a user id for less time than the
sampling interval is not seen. That fails closed (the report is refused with the
owner named), never open. The leader is the exception: the runner waits for it to
exit without reaping it and takes one final sample from the zombie's /proc entry,
so the user id a leader exits with is always seen. Where the platform cannot wait
without reaping, the leader is sampled on the ticks only. Under the child sandbox
the leader is the sandbox process, not the command: the final sample covers the
sandbox process only, so a command that switches user, writes the report and exits
at once can be missed, which refuses a good report.

Only the report's owner check depends on the sampling, so the closest look is
taken when the report is written. The watcher is told the report's path and makes
one lstat of it at least about every 4 ms. When the file appears, or its owner, size or
modification time changes, it takes a full sample at once, the host-wide search
included, and keeps sampling at the fast intervals until the file's owner is a
user id it has seen (or the caller's), or it is stopped. The file is never
followed or opened, and its owner is only compared: it is never added to the user
ids seen.

For the first second after the watcher starts, the start window, neither pass
backs off: processes already known are re-checked every 1 ms and the host is
searched every 4 ms. After it both passes back off while the session is stable:
every pass that finds nothing new doubles its wait up to a ceiling, and a new process, a new user id or
a change of the report file resets both. The re-check of processes already known
goes from 1 ms to 100 ms, and the host-wide search for new session members from
4 ms to 100 ms. What can still be missed is a non-leader descendant that creates
the report under another user and exits before the next tick and the sample that
follows it; a process that switches user and exits without touching the report,
on which no check depends; and a process that wrote nothing under its new user
but handed a file over by changing its owner, which is refused unless that user
was seen.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

_PROC = Path("/proc")
# The report is looked at this often: one lstat costs little enough to keep up for
# a whole run, and a writer that stays alive for tens of milliseconds is seen.
_TICK = 0.004
# Fast intervals, used while something is changing.
_INTERVAL = 0.001
_FULL_SCAN_MIN = 0.004
# How long after its start the watcher keeps both fast intervals. A short command
# switches user before anything has had time to look stable, and backing off then
# would miss it; past this the fast rate costs more over a run than it is worth.
_START_WINDOW = 1.0
# Ceilings of the backed-off intervals. A known process costs two /proc reads a
# pass and the host-wide search one system call per process on the host, so at
# these a stable session costs a few percent of a core at most.
_INTERVAL_MAX = 0.1
_FULL_SCAN_MAX = 0.1


def _uids_of(pid: int) -> set[int]:
    """Real, effective, saved and filesystem user ids of *pid*; empty when it has
    gone or /proc is unavailable."""
    try:
        text = (_PROC / str(pid) / "status").read_text()
    except OSError:
        return set()
    for line in text.splitlines():
        if line.startswith("Uid:"):
            try:
                return {int(part) for part in line.split()[1:]}
            except ValueError:
                return set()
    return set()


def _session_of(pid: int) -> int | None:
    # The system call, not /proc/<pid>/stat: the search asks this of every process
    # on the host, and reading a file for each costs about ten times as much.
    try:
        return os.getsid(pid)
    except OSError:
        return None


def _session_members(session: int) -> list[int]:
    try:
        entries = os.listdir(_PROC)
    except OSError:
        return []
    return [int(name) for name in entries if name.isdigit() and _session_of(int(name)) == session]


class UidWatcher:
    """Collects the user ids of the processes in the session led by *leader_pid*
    until stopped. *report_path*, when given, is where the command is expected to
    write its report."""

    def __init__(self, leader_pid: int, report_path: Path | None = None) -> None:
        self._leader = leader_pid
        self._uids: set[int] = set()
        self._known: set[int] = {leader_pid}
        self._report = report_path
        self._report_state: tuple[int, int, int] | None = None
        self._own_uids = frozenset({os.getuid(), os.geteuid()})
        self._known_wait = _INTERVAL
        self._next_known = 0.0
        self._scan_wait = _FULL_SCAN_MIN
        self._next_scan = 0.0
        self._window_ends = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="uid-watcher", daemon=True)

    def start(self) -> None:
        self._window_ends = time.monotonic() + _START_WINDOW
        self._sample()
        self._thread.start()

    def stop(self, sample_leader_last: bool = False) -> frozenset[int]:
        """End sampling and return the user ids seen. *sample_leader_last* takes
        one more sample of the leader after the sampler thread has ended; the
        caller must only set it while the leader is exited but not yet reaped, so
        the pid cannot have been reused."""
        self._stop.set()
        self._thread.join()
        if sample_leader_last:
            self._record(self._leader)
        return frozenset(self._uids)

    def _record(self, pid: int) -> bool:
        """Read *pid*'s user ids; True when that added a user id. A process that
        has gone is forgotten, except the leader, which may not have started yet."""
        found = _uids_of(pid)
        if not found:
            if pid != self._leader:
                self._known.discard(pid)
            return False
        new = not found <= self._uids
        self._uids |= found
        return new

    def _awaiting_owner(self) -> bool:
        """True while the report belongs to a user id that has not been seen."""
        state = self._report_state
        return state is not None and state[0] not in self._uids and state[0] not in self._own_uids

    def _stays_fast(self, changed: bool, now: float) -> bool:
        """Whether the pass that just ran keeps its fast interval."""
        return changed or now < self._window_ends or self._awaiting_owner()

    def _look_at_report(self) -> None:
        """One lstat of the report path; a report that appeared or changed makes a
        full sample due at once."""
        if self._report is None:
            return
        try:
            info = os.lstat(self._report)
        except OSError:
            self._report_state = None
            return
        state = (info.st_uid, info.st_size, info.st_mtime_ns)
        if state != self._report_state:
            self._report_state = state
            self._known_wait, self._next_known = _INTERVAL, 0.0
            self._scan_wait, self._next_scan = _FULL_SCAN_MIN, 0.0

    def _sample(self) -> None:
        """Re-check the known processes, and search the host for new ones when
        that search is due; then set when each is due next."""
        changed = False
        for pid in list(self._known):
            # A pid can be reused by an unrelated process after its child exits;
            # only a pid still in the leader's session may contribute a user id.
            if pid != self._leader and _session_of(pid) != self._leader:
                self._known.discard(pid)
                continue
            changed = self._record(pid) or changed
        now = time.monotonic()
        if changed:
            # Documented reset: a new user id means the session is no longer
            # stable, so scan for new members on this tick.
            self._scan_wait = _FULL_SCAN_MIN
            self._next_scan = now
        if now >= self._next_scan:
            for pid in _session_members(self._leader):
                if pid not in self._known:
                    self._known.add(pid)
                    self._record(pid)
                    changed = True
            fast = self._stays_fast(changed, now)
            self._scan_wait = _FULL_SCAN_MIN if fast else min(self._scan_wait * 2, _FULL_SCAN_MAX)
            self._next_scan = now + self._scan_wait
        fast = self._stays_fast(changed, now)
        self._known_wait = _INTERVAL if fast else min(self._known_wait * 2, _INTERVAL_MAX)
        self._next_known = now + self._known_wait

    def _run(self) -> None:
        while not self._stop.is_set():
            self._look_at_report()
            if time.monotonic() >= min(self._next_known, self._next_scan):
                self._sample()
            due = min(self._next_known, self._next_scan) - time.monotonic()
            time.sleep(min(max(due, _INTERVAL), _TICK))


__all__ = ["UidWatcher"]
