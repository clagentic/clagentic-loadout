"""channel.py -- which install channel a release goes to.

A channel is a name for "where an install lands". `live` is the release every
process launched from the default bin dir runs; any other name is a side channel
that `scripts/install.sh --channel NAME` builds into without touching live.
Nothing here runs or checks a build: the channel is a name that is resolved,
passed on and recorded.

One resolver for both consumers: `clagentic-loadout update` (flag, then the
environment, then user config) and the post-merge steps (flag, then user config;
the environment is what a step receives, never an input). The user config key is
`update.channel`, read through the same seam as `update.source`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.transport.provider_config import (
    DEFAULT_USER_CONFIG_ROOT,
    USER_CONFIG_FILENAME,
    load_user_config_section,
)

ENV_INSTALL_CHANNEL = "CLAGENTIC_LOADOUT_INSTALL_CHANNEL"
LIVE_CHANNEL = "live"
CONFIG_SECTION = "update"
CONFIG_KEY_CHANNEL = "channel"
#: Secret-key disposition of `update:` for `config show`: a channel name and a
#: source location. URL credentials in the source go through push redaction.
CONFIG_SECRET_KEYS = (
    {"section": CONFIG_SECTION, "reason": "a channel name and a source location only"},
)

SOURCE_FLAG = "flag"
SOURCE_ENV = "env"
SOURCE_CONFIG = "config"
SOURCE_DEFAULT = "default"

# Mirrors scripts/install.sh: a channel name is a file-name component.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class ChannelError(ValueError):
    """A channel name that is not usable; the message names the value and where
    it came from."""


@dataclass(frozen=True)
class ResolvedChannel:
    name: str
    source: str

    @property
    def forced(self) -> bool:
        """`live` given by flag: the explicit way past a configured channel."""
        return self.source == SOURCE_FLAG and self.name == LIVE_CHANNEL


def _checked(value: object, origin: str) -> str:
    # fullmatch on the value as given: a trailing newline or any other
    # surrounding whitespace is not part of a name.
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ChannelError(
            f"install channel from {origin} is {value!r}; it must be letters, digits, "
            "'_' or '-' and start with a letter or digit"
        )
    return value


def resolve_channel(
    flag: str | None,
    *,
    config_root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    flag_name: str = "--channel",
) -> ResolvedChannel:
    """The channel to use: *flag* (named *flag_name* in messages), else (when
    *env* is given) its CLAGENTIC_LOADOUT_INSTALL_CHANNEL, else `update.channel`
    of the user config, else `live`. A flag that was passed blank is an error
    naming the flag; a blank env or config value counts as not set; a value that
    is set and not a usable name raises ChannelError."""
    if flag is not None:
        if not flag.strip():
            raise ChannelError(f"{flag_name} was given an empty value; name a channel, or omit the flag")
        return ResolvedChannel(_checked(flag, flag_name), SOURCE_FLAG)
    if env is not None:
        from_env = env.get(ENV_INSTALL_CHANNEL, "")
        if from_env.strip():
            return ResolvedChannel(_checked(from_env, ENV_INSTALL_CHANNEL), SOURCE_ENV)
    section = load_user_config_section(CONFIG_SECTION, config_root=config_root)
    configured = section.get(CONFIG_KEY_CHANNEL)
    if configured is not None and not (isinstance(configured, str) and not configured.strip()):
        root = Path(config_root) if config_root is not None else DEFAULT_USER_CONFIG_ROOT
        return ResolvedChannel(
            _checked(configured, f"{CONFIG_SECTION}.{CONFIG_KEY_CHANNEL} in {root / USER_CONFIG_FILENAME}"),
            SOURCE_CONFIG,
        )
    return ResolvedChannel(LIVE_CHANNEL, SOURCE_DEFAULT)
