"""workfile.sweep -- clear ended working files on the way through another call."""

from __future__ import annotations

import contextlib
import sys

from clagentic_loadout.workfile import config
from clagentic_loadout.workfile.store import Store

_NOT_CLEARED = "workfile sweep: ended working files were not cleared"


def clear_ended() -> None:
    """Sweep the store, never failing and never changing the caller's result.
    What could not be cleared is said on one line of stderr. A host that never
    put a file has no store and nothing is created."""
    try:
        failed = Store(config.load()).sweep().failed
        problem = f"{len(failed)} could not be removed, first {failed[0]}" if failed else None
    # Whatever goes wrong here must not decide a test run or a push; it is reported.
    except Exception as exc:
        problem = str(exc) or type(exc).__name__
    if problem is not None:
        # A stderr that is closed, broken or absent leaves nowhere to say it.
        with contextlib.suppress(OSError, ValueError, AttributeError):
            sys.stderr.write(f"{_NOT_CLEARED}: {' '.join(problem.split())}\n")
            sys.stderr.flush()


__all__ = ["clear_ended"]
