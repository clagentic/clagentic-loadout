"""transport.read_retry — one bounded retry for git-host REST reads.

Both request paths (transport.github_client.request_json_with_headers and
transport.git_host_api.request) send their request through `run_with_retry`,
so a transient server failure on a read is retried the same way everywhere.

WHAT RETRIES: only an idempotent GET or HEAD, and only on HTTP 500, 502, 503
or 504, on a connection reset, or on a timeout that produced no response. A
write method (POST, PATCH, PUT, DELETE) is sent exactly once, so a merge call is
never repeated. A 3xx is never retried: the redirect guard is untouched.

HOW MUCH: up to `DEFAULT_RETRIES` retries (3) after the first attempt, waiting
1, 2 and 4 seconds. A bound above three reuses the last wait. After the bound
the caller gets exactly what a single attempt would have given it: the same
status and raw body, or the same exception.

SETTING: the bound comes from the `CLAGENTIC_LOADOUT_HTTP_READ_RETRIES`
environment variable, else the `http_read_retries` key of the `read_host_guard`
section of the user-level config file, else 3. `0` disables the retry. A
blank or whitespace-only environment value counts as not set, as elsewhere
in the package; any other value that is not a non-negative integer is an
`InvalidReadRetriesError` naming the value and where it came from.

Each retry prints one stderr line naming the method, the path without its
query string, the failure and the attempt.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Callable, Mapping, TypeVar

from clagentic_loadout.transport.provider_config import load_user_config_section

#: Env var carrying the retry bound; wins over the config file.
RETRIES_ENV_VAR = "CLAGENTIC_LOADOUT_HTTP_READ_RETRIES"

#: User-level config section and key carrying the bound. The section is the
#: read-side one the git-host-api verb already has, so no new section appears.
RETRIES_CONFIG_SECTION = "read_host_guard"
RETRIES_CONFIG_KEY = "http_read_retries"

DEFAULT_RETRIES = 3

#: Seconds waited before retry 1, 2, 3; a later retry reuses the last entry.
BACKOFF_SECONDS = (1.0, 2.0, 4.0)

RETRY_STATUSES = frozenset({500, 502, 503, 504})
RETRY_METHODS = frozenset({"GET", "HEAD"})

T = TypeVar("T")


class InvalidReadRetriesError(ValueError):
    """The configured retry bound is not a non-negative integer. The message
    names the offending value and the source it came from."""


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _parse_bound(value: object, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise InvalidReadRetriesError(
            f"{source}: {value!r} is not a valid read-retry count; "
            "use a non-negative integer (0 disables the retry)"
        )
    text = str(value).strip()
    if not text.isascii() or not text.isdigit():
        raise InvalidReadRetriesError(
            f"{source}: {value!r} is not a valid read-retry count; "
            "use a non-negative integer (0 disables the retry)"
        )
    return int(text)


def resolve_retries(
    *,
    env: Mapping[str, str] | None = None,
    config_root: str | Path | None = None,
) -> int:
    """Resolve the retry bound: env var, else user config key, else the default."""
    active_env = env if env is not None else os.environ
    from_env = active_env.get(RETRIES_ENV_VAR)
    if from_env is not None and from_env.strip() != "":
        return _parse_bound(from_env, f"environment variable {RETRIES_ENV_VAR}")
    section = load_user_config_section(RETRIES_CONFIG_SECTION, config_root=config_root)
    if RETRIES_CONFIG_KEY in section:
        return _parse_bound(
            section[RETRIES_CONFIG_KEY],
            f"user config [{RETRIES_CONFIG_SECTION}].{RETRIES_CONFIG_KEY}",
        )
    return DEFAULT_RETRIES


def is_transient_exception(exc: BaseException) -> bool:
    """True for a connection reset or a timeout with no response, bare or
    wrapped in a URLError. A refused connection or a DNS failure is not
    transient here."""
    cause: object = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(cause, (ConnectionResetError, TimeoutError))


def run_with_retry(
    attempt: Callable[[], T],
    *,
    method: str,
    path: str,
    status_of: Callable[[T], int | None],
    sleep: Callable[[float], None] | None = None,
    env: Mapping[str, str] | None = None,
    config_root: str | Path | None = None,
) -> T:
    """Run `attempt` once, and again after a transient read failure.

    `status_of` maps an attempt's result to its HTTP status, or None for a
    result that must not be retried. A transient exception is re-raised once
    the bound is spent, so the caller sees the same failure as today.
    """
    if method.upper() not in RETRY_METHODS:
        return attempt()
    bound = resolve_retries(env=env, config_root=config_root)
    pause = sleep if sleep is not None else _sleep
    shown_path = urllib.parse.urlsplit(path).path or path
    retries_done = 0
    while True:
        try:
            result = attempt()
        except OSError as exc:  # URLError and TimeoutError are OSErrors
            if retries_done >= bound or not is_transient_exception(exc):
                raise
            failure = type(exc.reason if isinstance(exc, urllib.error.URLError) else exc).__name__
        else:
            status = status_of(result)
            if status not in RETRY_STATUSES or retries_done >= bound:
                return result
            failure = f"HTTP {status}"
        delay = BACKOFF_SECONDS[min(retries_done, len(BACKOFF_SECONDS) - 1)]
        retries_done += 1
        print(
            f"retrying {method.upper()} {shown_path} after {failure} "
            f"(attempt {retries_done + 1}, retry {retries_done} of {bound}, "
            f"waiting {delay:g}s)",
            file=sys.stderr,
        )
        pause(delay)


__all__ = [
    "BACKOFF_SECONDS",
    "DEFAULT_RETRIES",
    "InvalidReadRetriesError",
    "RETRIES_CONFIG_KEY",
    "RETRIES_CONFIG_SECTION",
    "RETRIES_ENV_VAR",
    "RETRY_METHODS",
    "RETRY_STATUSES",
    "is_transient_exception",
    "resolve_retries",
    "run_with_retry",
]
