"""isolate -- start the gate-store verbs as isolated Python, from a cleaned environment.

The gate-store verbs run outside a role's shell sandbox, so what the caller's
environment can make a Python interpreter load must not reach them. When a verb is
started through its console script (``clagentic-loadout`` or ``loadout-push``)
and the interpreter is not already isolated, ``reexec_isolated`` replaces the
process with ``python -I`` on the same script: no user site, no ``PYTHON*``
variable honoured, no current directory on ``sys.path``; the environment of the
new process lacks the loader class (``LD_*``), ``PYTHON*``, ``GIT_*`` and the shell
startup variables (``BASH_ENV``, ``ENV``).

Limits, stated because they are real: this runs after the first interpreter has
started, so it cannot undo what that start already did (a ``sitecustomize`` found
through ``PYTHONPATH``, a loader variable such as ``LD_PRELOAD``). Those are held
back only by the runtime, which matches the excluded command by its text and so
does not exclude a command that carries a variable assignment. A console script
whose installer writes ``-I`` into its shebang closes the first gap as well.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence

#: Console-script names that start a gate-store verb; nothing else is re-executed.
ENTRY_NAMES = frozenset({"clagentic-loadout", "loadout-push"})

_DROP_PREFIXES = ("LD_", "PYTHON", "GIT_")
_DROP_NAMES = frozenset({"BASH_ENV", "ENV", "CDPATH", "IFS", "SHELLOPTS", "BASHOPTS", "PS4"})


def clean_environ(env: Mapping[str, str]) -> dict[str, str]:
    """*env* without the variables that make an interpreter, the loader, git or a
    shell run code of the caller's choosing."""
    return {
        key: value
        for key, value in env.items()
        if key not in _DROP_NAMES and not key.startswith(_DROP_PREFIXES)
    }


def reexec_isolated(argv: Sequence[str] | None = None, *, entry: str | None = None) -> None:
    """Replace this process with ``python -I`` running the same script, from the
    cleaned environment. Returns (does nothing) when the interpreter is already
    isolated or the process was not started as one of ``ENTRY_NAMES``; exits
    non-zero, naming the reason, when the re-execution itself fails."""
    if sys.flags.isolated:
        return
    script = (argv if argv is not None else sys.argv)[0]
    if (entry or os.path.basename(script)) not in ENTRY_NAMES:
        return
    command = [sys.executable, "-I", *(argv if argv is not None else sys.argv)]
    try:
        os.execve(sys.executable, command, clean_environ(os.environ))
    except OSError as exc:
        print(f"{os.path.basename(script)}: cannot restart in isolated mode: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


__all__ = ["ENTRY_NAMES", "clean_environ", "reexec_isolated"]
