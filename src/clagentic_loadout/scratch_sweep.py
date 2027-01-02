"""scratch_sweep -- remove the writable directories that ended runs left behind."""

from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from clagentic_loadout import child_sandbox, proc_files

MIN_AGE_SECONDS = 24 * 60 * 60
SWEEP_SECONDS = 10.0
#: Suffix of a directory whose deletion has begun: deleting renews its age.
MARK = ".sweep"
_PROC = Path("/proc")

#: Run in a child process, which can be ended at the bound inside a directory too.
_DELETE = """
import os, shutil, signal, stat, sys
prefix, mark, seconds, *paths = sys.argv[1:]
signal.signal(signal.SIGALRM, signal.SIG_DFL)  # ends this process if its parent is killed outright
signal.setitimer(signal.ITIMER_REAL, float(seconds))
for path in paths:
    try:
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and os.path.basename(path).startswith(prefix):
            marked = path if path.endswith(mark) else path + mark
            os.rename(path, marked)
            shutil.rmtree(marked, ignore_errors=True)
    except (OSError, RecursionError):
        pass
"""


def _held(pid: str) -> bytes:
    """The paths one process holds or names, as far as it can be read."""
    root = _PROC / pid
    links, texts = ["cwd", "root"], []
    with contextlib.suppress(OSError):
        links += [f"fd/{fd}" for fd in os.listdir(root / "fd")]
    for name in links:
        with contextlib.suppress(OSError):
            texts.append(os.fsencode(os.readlink(root / name)))
    for name in ("environ", "mountinfo"):
        with contextlib.suppress(OSError):
            texts.append((root / name).read_bytes())
    return b"\0".join(texts)


def _in_use(names: list[str], deadline: float) -> set[str]:
    """Those of *names* that a live process uses."""
    pids = [pid for pid in os.listdir(_PROC) if pid.isdigit()]
    if str(os.getpid()) not in pids:
        raise OSError("the process table does not list this process")
    used: set[str] = set()
    for pid in pids:
        if time.monotonic() >= deadline:
            raise TimeoutError
        if proc_files.stat_fields(_PROC, int(pid))[:1] not in ([], ["Z"], ["X"]):
            held = _held(pid)
            used.update(name for name in names if os.fsencode(name) in held)
    return used


def _old(base: Path) -> list[str]:
    """The caller's own directories that are marked or old enough, marked ones first."""
    found = []
    for name in os.listdir(base):
        with contextlib.suppress(FileNotFoundError):
            if name.startswith(child_sandbox.WORK_DIR_PREFIX):
                info = os.lstat(base / name)
                aged = time.time() - max(info.st_mtime, info.st_ctime) >= MIN_AGE_SECONDS
                if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and (aged or name.endswith(MARK)):
                    found.append(name)
    return sorted(found, key=lambda name: not name.endswith(MARK))


def _delete(chosen: list[Path], deadline: float) -> bool:
    """Delete *chosen* in a child process. True when the bound stopped it."""
    remaining = deadline - time.monotonic()
    if not chosen or remaining <= 0:
        return bool(chosen)
    argv = [sys.executable, "-I", "-S", "-c", _DELETE, child_sandbox.WORK_DIR_PREFIX, MARK, str(remaining), *map(str, chosen)]
    quiet = subprocess.DEVNULL
    # run() kills the child and waits for it when the time is up.
    try:
        done = subprocess.run(argv, timeout=remaining, stdin=quiet, stdout=quiet, stderr=quiet, check=False)
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False  # no child: what is left is counted by the caller
    # The child's own alarm is set to the same bound and can end it before a late parent looks.
    return done.returncode == -signal.SIGALRM


def sweep() -> str | None:
    """Sweep the temp location within ``SWEEP_SECONDS``. Returns the line saying what
    happened, or None when nothing there was old or marked."""
    deadline = time.monotonic() + SWEEP_SECONDS
    try:
        base = child_sandbox.scratch_base()
        old = _old(base)
    except OSError:
        return None
    if not old:
        return None
    kept: Counter[str] = Counter()
    chosen: list[Path] = []
    try:
        used = _in_use([name.removesuffix(MARK) for name in old], deadline)
    except TimeoutError:
        kept["time bound"] = len(old)
    except OSError:
        kept["processes cannot be listed"] = len(old)
    else:
        chosen = [base / name for name in old if name.removesuffix(MARK) not in used]
        kept["in use"] = len(old) - len(chosen)
    stopped = _delete(chosen, deadline)
    left = sum(os.path.lexists(path) or os.path.lexists(f"{path}{MARK}") for path in chosen)
    kept["time bound" if stopped else "could not be removed"] += left
    why = ", ".join(f"{reason} {count}" for reason, count in kept.items() if count)
    return f"scratch sweep: removed {len(chosen) - left}, kept {sum(kept.values())}" + (f" ({why})" if why else "")


__all__ = ["MARK", "MIN_AGE_SECONDS", "SWEEP_SECONDS", "sweep"]
