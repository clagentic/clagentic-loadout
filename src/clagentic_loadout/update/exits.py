"""exits.py -- `clagentic-loadout update`'s reserved exit codes and its refusal type."""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NO_SOURCE = 2
EXIT_INSTALL_FAILED = 3
EXIT_INSTALLER_ERROR = 4
EXIT_NOT_LIVE = 5
EXIT_NO_PREVIOUS = 6


class UpdateError(Exception):
    """A refusal carrying the exit code the verb returns for it."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code
