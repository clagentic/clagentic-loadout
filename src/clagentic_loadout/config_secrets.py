"""config_secrets.py -- which keys of a user-config section can carry a secret.

Each module that owns a section of the user-level config file declares, next to
the section's name constant, a module-level ``CONFIG_SECRET_KEYS``: a tuple of
mappings (plain data, so the owner imports nothing from here). One mapping per
section the module owns:

    section     the section name (required)
    reason      one line saying why those keys are, or no key is, secret-bearing
                (required: a section with nothing secret says so here)
    paths       key paths whose whole value is masked
    argv_paths  key paths holding a command: a string (split like a shell line) or
                a list. The executable is kept, every argument after it is masked
    plain       key paths exempt from the key-name rule below

A key path is the section-relative keys joined by ``.`` (a list index is its
number). A segment is an fnmatch pattern; ``**`` stands for any number of
segments, so ``**`` alone is every value of the section.

Beside the declared paths, a scalar whose key name says it is a secret (token,
password, secret, private key, api key) is masked in every owned section unless
the owner lists the path as plain. That keeps a deployment that puts a secret in
an undeclared key covered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Mapping

#: One word of a key name: a lower-case run, an upper-case run (an acronym, or the
#: initial of a camelCase word), or digits. Separators (_ - . space) fall between.
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")

SECRET_WORDS = frozenset({"password", "passwd", "secret", "token", "privatekey", "apikey"})
#: Secret terms written as two words (private_key, privateKey, API-Key).
SECRET_WORD_PAIRS = frozenset({("private", "key"), ("api", "key")})


def key_name_is_secret(name: str) -> bool:
    """True when a key name carries a secret term as a whole word.

    The name is split at separators, camelCase transitions and digits, so
    ``accessToken``, ``db_password`` and ``API-KEY`` match while ``tokenizer`` and
    ``channelName`` do not.
    """
    words = [w.lower() for w in _WORD_RE.findall(name)]
    if any(w in SECRET_WORDS for w in words):
        return True
    return any(pair in SECRET_WORD_PAIRS for pair in zip(words, words[1:]))

KeyPath = tuple[str, ...]


def _split(pattern: str) -> KeyPath:
    return tuple(pattern.split("."))


def path_matches(pattern: KeyPath, path: KeyPath) -> bool:
    """True when *path* is covered by *pattern* (see the module docstring)."""
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(path_matches(rest, path[i:]) for i in range(len(path) + 1))
    return bool(path) and fnmatchcase(path[0], head) and path_matches(rest, path[1:])


@dataclass(frozen=True)
class SecretKeys:
    """The recorded secret-key disposition of one config section."""

    section: str
    reason: str
    paths: tuple[KeyPath, ...] = ()
    argv_paths: tuple[KeyPath, ...] = ()
    plain: tuple[KeyPath, ...] = ()

    @classmethod
    def from_declaration(cls, declaration: Mapping[str, object]) -> "SecretKeys":
        """Build one from an owner's mapping; raises ValueError when it is malformed."""
        unknown = set(declaration) - {"section", "reason", "paths", "argv_paths", "plain"}
        if unknown:
            raise ValueError(f"secret-key declaration has unknown keys {sorted(unknown)}")
        section, reason = declaration.get("section"), declaration.get("reason")
        if not isinstance(section, str) or not section:
            raise ValueError(f"secret-key declaration has no section name: {dict(declaration)!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"secret-key declaration for section {section!r} has no reason")

        def patterns(key: str) -> tuple[KeyPath, ...]:
            value = declaration.get(key, ())
            if not isinstance(value, (tuple, list)) or not all(isinstance(p, str) for p in value):
                raise ValueError(f"secret-key declaration for section {section!r}: {key} must be a list of strings")
            return tuple(_split(p) for p in value)

        return cls(
            section=section,
            reason=reason,
            paths=patterns("paths"),
            argv_paths=patterns("argv_paths"),
            plain=patterns("plain"),
        )

    def masks_whole(self, path: KeyPath) -> bool:
        return any(path_matches(p, path) for p in self.paths)

    def is_argv(self, path: KeyPath) -> bool:
        return any(path_matches(p, path) for p in self.argv_paths)

    def masks_by_name(self, path: KeyPath) -> bool:
        if not path or any(path_matches(p, path) for p in self.plain):
            return False
        return key_name_is_secret(path[-1])
