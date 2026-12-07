"""config_show.masking -- mask the secret-bearing values of one config section.

A section whose owner recorded a disposition (config_secrets.SecretKeys) is
masked by its declared key paths and key-name rule, and every remaining string
then goes through the shared push redaction. A section nobody owns is masked in
every leaf: loadout cannot know what it carries. Key structure and key order are
always kept. Every masked value's key path is returned, so a reader knows which
values to take from another source.
"""

from __future__ import annotations

import shlex
from typing import Any

from clagentic_loadout.config_secrets import KeyPath, SecretKeys
from clagentic_loadout.push.push_redaction import redact_push_secrets

MASK = "[MASKED]"


class _Walk:
    def __init__(self, section: str, keys: SecretKeys | None) -> None:
        self.section = section
        self.keys = keys
        self.masked: list[str] = []

    def _record(self, path: KeyPath) -> None:
        self.masked.append(".".join((self.section, *path)))

    def mask_all(self, value: Any, path: KeyPath) -> Any:
        if isinstance(value, dict):
            return {str(k): self.mask_all(v, (*path, str(k))) for k, v in value.items()}
        if isinstance(value, list):
            return [self.mask_all(v, (*path, str(i))) for i, v in enumerate(value)]
        self._record(path)
        return MASK

    def _redact(self, text: str, path: KeyPath) -> str:
        redacted = redact_push_secrets(text)
        if redacted != text:
            self._record(path)
        return redacted

    def _mask_command(self, value: Any, path: KeyPath) -> Any:
        """Keep the executable of a command, mask every argument after it."""
        if isinstance(value, str):
            try:
                tokens = shlex.split(value)
            except ValueError:
                return self.mask_all(value, path)
            # A leading NAME=value word is an assignment, not an executable.
            if tokens and "=" in tokens[0]:
                return self.mask_all(value, path)
            if len(tokens) <= 1:
                return self._redact(value, path)
            self._record(path)
            return f"{self._redact(tokens[0], path)} {MASK}"
        if isinstance(value, list) and value and isinstance(value[0], str):
            head = self._redact(value[0], (*path, "0"))
            return [head, *(self.mask_all(v, (*path, str(i))) for i, v in enumerate(value[1:], 1))]
        return self.mask_all(value, path)

    def walk(self, value: Any, path: KeyPath = ()) -> Any:
        if self.keys is None or self.keys.masks_whole(path):
            return self.mask_all(value, path)
        if self.keys.is_argv(path):
            return self._mask_command(value, path)
        if isinstance(value, dict):
            return {str(k): self.walk(v, (*path, str(k))) for k, v in value.items()}
        if isinstance(value, list):
            return [self.walk(v, (*path, str(i))) for i, v in enumerate(value)]
        if self.keys.masks_by_name(path):
            return self.mask_all(value, path)
        if isinstance(value, str):
            return self._redact(value, path)
        return value


def mask_section(name: str, value: Any, keys: SecretKeys | None) -> tuple[Any, list[str]]:
    """The masked copy of section *name*'s *value* and the masked key paths.

    *keys* is the owner's recorded disposition, or None for a section loadout
    does not own.
    """
    walker = _Walk(name, keys)
    return walker.walk(value), walker.masked
