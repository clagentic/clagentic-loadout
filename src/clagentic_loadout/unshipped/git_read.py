"""git_read -- the git commands that read a checkout without changing it or
running anything it configures.

Only object and ref reads are made: nothing here looks at the index or the work
tree, so no clean, smudge or process filter has a reason to run. Hooks and the
fsmonitor helper are switched off, diffs are asked without external or textconv
programs, no optional lock is taken and no transport is allowed, so a partial
clone cannot fetch a missing object. `protected_reads` puts the same in force for
the git processes that code elsewhere starts on a checkout.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

from clagentic_loadout.merge.pre_check_env import without_git_location
from clagentic_loadout.push.git_hermeticity import NO_EXECUTION_CONFIG
from clagentic_loadout.unshipped.report import reason_of

_TIMEOUT_SECONDS = 120

_OPTIONS = ("--no-optional-locks", *NO_EXECUTION_CONFIG, "-c", "log.showSignature=false")


class GitReadError(Exception):
    """A checkout could not be read."""


def _read_env() -> dict[str, str]:
    env = without_git_location(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    # The same settings as NO_EXECUTION_CONFIG, in the form a child process
    # inherits; added after the entries the environment already holds.
    given = env.get("GIT_CONFIG_COUNT", "")
    count = int(given) if given.isdigit() else 0
    for setting in NO_EXECUTION_CONFIG[1::2]:
        env[f"GIT_CONFIG_KEY_{count}"], env[f"GIT_CONFIG_VALUE_{count}"] = setting.split("=", 1)
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


@contextlib.contextmanager
def protected_reads() -> Iterator[None]:
    """Put the protections of this module in this process's environment, so a git
    process started by code that knows nothing of them inherits them; what was
    there is put back. Not for use while another thread reads the environment."""
    before = dict(os.environ)
    protected = _read_env()
    os.environ.clear()
    os.environ.update(protected)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


class Checkout:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.is_dir():
            raise GitReadError(f"the checkout {str(self.path)!r} is missing")
        if self.status("rev-parse", "--git-dir") != 0:
            raise GitReadError(
                f"{str(self.path)!r} is not a git checkout git will read: "
                f"{self._complaint('rev-parse', '--git-dir')}"
            )

    def _run(self, args: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                ["git", *_OPTIONS, "-C", str(self.path), *args],
                input=stdin,
                stdin=subprocess.DEVNULL if stdin is None else None,
                capture_output=True,
                text=True,
                errors="surrogateescape",
                timeout=_TIMEOUT_SECONDS,
                env=_read_env(),
            )
        except subprocess.TimeoutExpired as exc:
            # Its own text is the whole command line.
            raise GitReadError(f"git {args[0]} did not finish in {_TIMEOUT_SECONDS} seconds") from exc
        except OSError as exc:
            raise GitReadError(f"git {args[0]} could not run: {reason_of(exc)}") from exc

    def _complaint(self, *args: str) -> str:
        lines = self._run(args, None).stderr.strip().splitlines()
        return lines[0] if lines else "no message"

    def status(self, *args: str) -> int:
        return self._run(args, None).returncode

    def read(self, *args: str, stdin: str | None = None) -> str:
        """The command's stdout; GitReadError when it exits non-zero."""
        done = self._run(args, stdin)
        if done.returncode != 0:
            lines = done.stderr.strip().splitlines()
            raise GitReadError(
                f"git {args[0]} failed with exit {done.returncode}: "
                f"{lines[0] if lines else 'no message'}"
            )
        return done.stdout

    def present_commits(self, ids: list[str]) -> dict[str, str]:
        """``{id: the commit it names}`` for the ids whose objects are here."""
        if not ids:
            return {}
        out = self.read("cat-file", "--batch-check", stdin="".join(f"{i}^{{commit}}\n" for i in ids))
        found: dict[str, str] = {}
        for asked, line in zip(ids, out.splitlines()):
            fields = line.split()
            if len(fields) == 3 and fields[1] == "commit":
                found[asked] = fields[0]
        return found
