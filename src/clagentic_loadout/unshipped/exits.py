"""Exit codes of `clagentic-loadout unshipped`. It exits 0 whenever it could
answer, unknown parts included, and never signals by exit code that something is
old."""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_CONFIG = 3
