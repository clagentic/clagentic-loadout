"""gate_verbs -- the verbs that write a store a gate reads, as the argv prefixes
that start them.

Each of these verbs writes its record from fixed code (the test, lint, build and
push verbs also run the repository's own declared command through
``child_sandbox``), so the verb itself has to run outside a role's shell sandbox: the role layer lists exactly these prefixes as
``sandbox.excludedCommands`` and as exact-prefix ``Bash`` allow rules, for every
role. The list is the same for every role; it never names a caller.

``run_verify_entry`` also reads it: an entry whose argv starts with one of these
prefixes is itself a gate verb and sandboxes its own child, so it is not wrapped a
second time (a second wrap would leave it unable to write its store).

Verb to store: ``test run`` writes the test reports, ``lint run`` and ``build run``
the check reports, and ``push`` the verdict record of its verification. Of the
reviewer verbs, only the subcommands that write a store are listed:
``loadout-review post`` writes the review record and (through the review-post path)
the verdict records, ``loadout-review-post`` writes the verdict records, and
``loadout-review keep-evidence`` writes the kept review evidence (no gate reads it).
``keep-evidence`` is listed because it binds its caller and writes only for a comment
on that caller's own review records, so running it unsandboxed lets no role replace
another's evidence, and both it and ``post`` refuse a caller-named file that is a
credential path (``credential_inputs``) because they read it outside the sandbox. The rest of ``loadout-review`` (``run``, which runs the model, and
the read-only subcommands) stays inside the sandbox, and no role gains a write root on
any of these stores.
"""

from __future__ import annotations

from collections.abc import Sequence

#: argv prefixes, one per way each verb is started (the umbrella command and the
#: standalone command of push; the reviewer writers by their standalone command,
#: the form a reviewer runs, with the subcommand directly after the verb).
GATE_STORE_VERBS: tuple[tuple[str, ...], ...] = (
    ("clagentic-loadout", "test", "run"),
    ("clagentic-loadout", "lint", "run"),
    ("clagentic-loadout", "build", "run"),
    ("clagentic-loadout", "push"),
    ("loadout-push",),
    ("loadout-review", "post"),
    ("loadout-review", "keep-evidence"),
    ("loadout-review-post",),
)


def excluded_entry(prefix: str) -> str:
    """One ``sandbox.excludedCommands`` entry: the prefix followed by `` *``, the
    form the runtime matches as a command prefix (a bare prefix, without the
    wildcard, matches nothing)."""
    return f"{prefix} *"


def allow_rule(prefix: str) -> str:
    """One exact-prefix ``Bash`` rule for *prefix*."""
    return f"Bash({prefix} *)"


def excluded_commands() -> list[str]:
    """The ``sandbox.excludedCommands`` entries of the gate verbs."""
    return [excluded_entry(" ".join(prefix)) for prefix in GATE_STORE_VERBS]


def allow_rules() -> list[str]:
    """The ``permissions.allow`` rules: one exact-prefix ``Bash`` rule per verb."""
    return [allow_rule(" ".join(prefix)) for prefix in GATE_STORE_VERBS]


def is_gate_verb(argv: Sequence[str]) -> bool:
    """True when *argv* starts with a gate-store verb prefix. The first word must be
    the bare command name, never a path."""
    return any(tuple(argv[: len(prefix)]) == prefix for prefix in GATE_STORE_VERBS)


__all__ = [
    "GATE_STORE_VERBS",
    "allow_rule",
    "allow_rules",
    "excluded_commands",
    "excluded_entry",
    "is_gate_verb",
]
