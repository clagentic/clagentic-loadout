"""The temp location of a test, and of every process it starts, is its own.

A run and a push verification make their writable directory in the temp location,
and the sweep deletes there, so a test must never reach the host's. The
autouse fixture in conftest installs this in the test process; the interpreter
shim installs it in the loadout processes a test starts."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from clagentic_loadout import child_sandbox, scratch_sweep

#: The test's private temp directory, which is also the only fallback.
PRIVATE_ENV = "LOADOUT_TEST_TEMP_PRIVATE"
#: The directories a test may use as its temp location, os.pathsep separated.
ROOTS_ENV = "LOADOUT_TEST_TEMP_ROOTS"
#: Where this module is, for the shim.
TESTS_DIR_ENV = "LOADOUT_TEST_TESTS_DIR"


def require_private() -> None:
    """Fail unless the temp location loadout would use now is the test's own."""
    base = os.path.realpath(child_sandbox.scratch_base())
    roots = os.environ.get(ROOTS_ENV, "").split(os.pathsep)
    if not any(root and os.path.commonpath([base, root]) == root for root in roots):
        raise AssertionError(f"a test would reach the temp location {base}, which is not its own")


def guarded(call: Callable[..., Any]) -> Callable[..., Any]:
    """*call* behind ``require_private``."""

    def checked(*args: Any, **kwargs: Any) -> Any:
        require_private()
        return call(*args, **kwargs)

    return checked


def install(patch: Callable[[Any, str, Any], None]) -> None:
    """Apply the guard with *patch* (``setattr`` or ``monkeypatch.setattr``)."""
    patch(child_sandbox, "_FALLBACK_BASES", (os.environ[PRIVATE_ENV],))
    patch(child_sandbox.OutputDir, "create", guarded(child_sandbox.OutputDir.create))
    patch(scratch_sweep, "sweep", guarded(scratch_sweep.sweep))
