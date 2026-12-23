"""proc_files -- read the ``stat`` and ``status`` files of one process.

Both hold the process's name, which may be any bytes, and every process on the
host can be asked for them. They are read as bytes, so no name makes a reader
fail. The caller passes the folder that stands for ``/proc``.
"""

from __future__ import annotations

from pathlib import Path


def stat_fields(proc_root: Path, pid: int) -> list[str]:
    """The fields of *pid*'s ``stat`` that follow the command name, the state first;
    empty when the file cannot be read."""
    try:
        stat = (proc_root / str(pid) / "stat").read_bytes()
    except OSError:
        return []
    # The command name may contain spaces and parentheses; the rest starts after
    # the last closing parenthesis.
    return stat.rpartition(b")")[2].decode("ascii", "replace").split()


def status_lines(proc_root: Path, pid: int) -> list[bytes]:
    """The lines of *pid*'s ``status``; empty when the file cannot be read."""
    try:
        status = (proc_root / str(pid) / "status").read_bytes()
    except OSError:
        return []
    # Only a newline ends a line: the name may hold other characters that text
    # splitting treats as line ends.
    return status.split(b"\n")


__all__ = ["stat_fields", "status_lines"]
