"""data_dir.py -- where an install keeps its venvs and channel bin dirs.

Mirrors how scripts/install.sh resolves DATA_DIR: the flag, else
CLAGENTIC_LOADOUT_HOME, else ``$HOME/.local/share/clagentic/loadout``; each value
is trimmed first and a blank one counts as not set. A channel other than `live`
links its console scripts into ``<data dir>/channels/<name>/bin``. A consumer that
needs those paths (the session launcher) calls this module rather than rebuilding
the rule.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

ENV_DATA_DIR = "CLAGENTIC_LOADOUT_HOME"
_DEFAULT_PARTS = (".local", "share", "clagentic", "loadout")
CHANNELS_SUBDIR = "channels"
BIN_SUBDIR = "bin"


class DataDirError(ValueError):
    """No data dir can be resolved; the message says what was missing."""


def resolve_data_dir(flag: str | None, *, env: Mapping[str, str]) -> Path:
    """*flag*, else ``env[CLAGENTIC_LOADOUT_HOME]``, else the HOME default. The
    result is absolute: a relative value is anchored at the current directory
    once, so a consumer that exports it (PATH) survives a later chdir."""
    for value in (flag, env.get(ENV_DATA_DIR)):
        if value is not None and value.strip():
            return Path(value.strip()).absolute()
    home = env.get("HOME", "").strip()
    if not home:
        raise DataDirError(
            f"no data dir: pass --data-dir, or set {ENV_DATA_DIR} or HOME"
        )
    return Path(home).joinpath(*_DEFAULT_PARTS).absolute()


def channel_bin_dir(data_dir: Path, channel: str) -> Path:
    """The bin dir install.sh links *channel*'s console scripts into. *channel*
    must already have passed channel.py's name check."""
    return data_dir / CHANNELS_SUBDIR / channel / BIN_SUBDIR
