"""push.verify_run -- execute a repo's declared verification commands and
render the outcome for a PR body.

Pure mechanism: takes already-loaded `VerifyEntry` values (see
`push.verify_config`) and a working directory, returns `VerifyResult`s. It
knows nothing about PRs, platforms, or the push verb's exit codes.

Every command runs as an argument list with no shell and stdin closed, in a
session of its own. A timeout (or an interrupt of the push) ends the whole tree
it started, including a command that moved into a session of its own, through
`process_tree.end_process_tree`, rather than orphaning it. Captured output is
reduced to a bounded tail and passed through the push redaction choke point
before it can reach a PR body or an error message; the test verb's line naming
its run is also passed on to the push's stderr as it arrives.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout import scratch_sweep
from clagentic_loadout.bounded_capture import (
    TailBuffer,
    join_capture,
    start_tail_capture,
)
from clagentic_loadout.child_sandbox import (
    OutputDir,
    SandboxUnavailable,
    build_child_env,
    close_args,
    launcher_env,
    sandboxed_argv,
    spawn_fds,
)
from clagentic_loadout.gate_verbs import is_gate_verb
from clagentic_loadout.process_tree import end_process_tree, raise_on_termination
from clagentic_loadout.push.push_redaction import redact_then_bound
from clagentic_loadout.push.verify_config import VerifyEntry
from clagentic_loadout.repo_test.exits import EXIT_UNRUNNABLE
from clagentic_loadout.verdict_record.record import VerdictRecord, utc_timestamp
from clagentic_loadout.workfile.sweep import clear_ended

#: Characters of each captured stream kept in a result. The TAIL is kept:
#: the failing assertion or compiler error is at the end, not the start.
OUTPUT_TAIL_CHARS = 2000

#: Bytes retained per stream while the command runs: enough for
#: OUTPUT_TAIL_CHARS characters at the widest UTF-8 encoding.
_CAPTURE_BYTES = OUTPUT_TAIL_CHARS * 4

#: Seconds to wait for the pipe readers after the command's process tree is killed.
_DRAIN_SECONDS = 5

#: The line the test verb prints to stderr when a run starts; the run id in it
#: is what finds that run later. A text contract with the verb's own output,
#: held by a test that matches the verb's real line against this pattern.
FORWARDED_LINE_RE = re.compile(rb"^clagentic-loadout test: run \S+ started\b")

#: Added to a timed-out result's stderr tail when part of the check's process
#: tree could not be ended.
TREE_NOT_ENDED_LINE = "part of the check's process tree could not be ended"

#: Longest forwarded line; a longer one is cut.
_FORWARD_LINE_BYTES = 4096

#: Heading of the PR-body section; one constant so the writer and any reader
#: agree on the exact text.
VERIFICATION_SECTION_HEADING = "## Verification"

#: Delimiters of the stable block that holds the section, so a later update
#: finds and replaces it instead of stacking a second one.
SECTION_BEGIN_MARKER = "<!-- clagentic-loadout:verification:begin -->"
SECTION_END_MARKER = "<!-- clagentic-loadout:verification:end -->"

_SECTION_BLOCK_RE = re.compile(
    rf"^{re.escape(VERIFICATION_SECTION_HEADING)}\n{re.escape(SECTION_BEGIN_MARKER)}\n"
    rf".*?{re.escape(SECTION_END_MARKER)}\n?",
    re.DOTALL | re.MULTILINE,
)

#: The test verb as a verify entry starts it, and the exit it returns when a run
#: has no results (documented in repo_test.exits).
_TEST_RUN_PREFIX = ("clagentic-loadout", "test", "run")
TEST_EXIT_NO_RESULT = EXIT_UNRUNNABLE


@dataclass(frozen=True)
class VerifyResult:
    name: str
    argv: tuple[str, ...]
    exit_code: int | None  # None: never produced one (timeout or failed to start)
    timed_out: bool
    timeout_seconds: float
    stdout_tail: str
    stderr_tail: str
    start_error: str | None = None
    #: UTC record timestamps of the run (verdict_record.record.utc_timestamp);
    #: None on a result built without running the command.
    started: str | None = None
    finished: str | None = None
    #: True when the command ran with the network on because its entry declared it.
    network: bool = False

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.start_error is None

    @property
    def no_result(self) -> bool:
        """True when the command was ended before it produced a test result: a
        signal ended it (a negative exit), or it is the test verb and exited with
        the code it uses for a run that has no results (its lock wait ran out,
        it passed its own timeout, or it left no readable report). Such a run
        measured nothing, so it is neither a pass nor a failure of the commit."""
        if self.exit_code is None or self.timed_out:
            return False
        if self.exit_code < 0:
            return True
        return self.argv[:3] == _TEST_RUN_PREFIX and self.exit_code == TEST_EXIT_NO_RESULT

    @property
    def status_label(self) -> str:
        if self.no_result and self.exit_code is not None and self.exit_code < 0:
            return f"ended by signal {-self.exit_code}, no result"
        if self.no_result:
            return f"exit {self.exit_code}, no result"
        if self.timed_out:
            return f"TIMEOUT after {self.timeout_seconds:g}s"
        if self.start_error is not None:
            return f"COULD NOT START ({self.start_error})"
        return f"exit {self.exit_code}"


class VerificationFailedError(Exception):
    """A declared verification command did not pass. Carries the failing
    result (and every result gathered up to and including it)."""

    def __init__(self, failed: VerifyResult, results: tuple[VerifyResult, ...]) -> None:
        self.failed = failed
        self.results = results
        super().__init__(
            f"verification check {failed.name!r} failed ({failed.status_label}); "
            f"the push was refused. Command: {describe_command(failed.argv)}.\n"
            f"{format_output_tails(failed)}"
        )


def describe_command(argv: tuple[str, ...]) -> str:
    """User-facing description of a command: the executable and an argument
    count, never the arguments themselves, which may carry tokens or paths."""
    hidden = len(argv) - 1
    shown = repr(argv[0]) if argv else "''"
    return shown if hidden <= 0 else f"{shown} (+{hidden} argument(s) not shown)"


class _StderrTee(TailBuffer):
    """The stderr tail buffer, which also passes each line of the test verb that
    names a run on to this process's stderr as it arrives. A check that outlives
    its timeout is ended, and the run id is then the only way to find what it
    recorded; waiting for the check to finish would never show it. Only lines
    matching FORWARDED_LINE_RE are forwarded, redacted, so the rest of a check's
    output reaches nothing but the bounded tail."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self._partial = bytearray()

    def append(self, chunk: bytes) -> None:
        super().append(chunk)
        *lines, rest = (self._partial + chunk).split(b"\n")
        self._partial = bytearray(rest[:_FORWARD_LINE_BYTES])
        for line in lines:
            if FORWARDED_LINE_RE.match(line):
                text = redact_then_bound(line.decode("utf-8", errors="replace"), max_chars=_FORWARD_LINE_BYTES)
                with contextlib.suppress(OSError, ValueError):
                    print(text, file=sys.stderr, flush=True)


def _tail(buffer: TailBuffer) -> str:
    return redact_then_bound(
        buffer.value().decode("utf-8", errors="replace"),
        max_chars=OUTPUT_TAIL_CHARS,
        start_cut=buffer.dropped,
    )


def run_verify_entry(
    entry: VerifyEntry, cwd: Path, *, config_root: str | Path | None = None
) -> VerifyResult:
    """Run one entry in *cwd* and return its result. Never raises for a
    command-level failure; those are reported in the result.

    The command runs inside the sandbox of ``child_sandbox``: filesystem
    read-only, one fresh output directory, no network unless the entry declares
    it. A host that cannot build the sandbox gives a result that never started,
    with the reason. An entry that is itself a gate verb (``gate_verbs``) sandboxes
    its own child and runs as written."""
    started = utc_timestamp()
    if is_gate_verb(entry.argv):
        return _run_argv(entry, cwd, list(entry.argv), started, network=False)
    out: OutputDir | None = None
    try:
        out = OutputDir.create(config_root)
        argv = sandboxed_argv(
            entry.argv,
            cwd=cwd,
            out=out,
            network=entry.network,
            config_root=config_root,
            child_env=build_child_env(os.environ, entry.env_passthrough),
            cache_env=entry.cache_env,
        )
    except SandboxUnavailable as exc:
        if out is not None:
            out.remove()
        return VerifyResult(
            name=entry.name, argv=entry.argv, exit_code=None, timed_out=False,
            timeout_seconds=entry.timeout_seconds, stdout_tail="", stderr_tail="",
            start_error=f"sandbox unavailable: {exc}",
            started=started, finished=utc_timestamp(),
        )
    try:
        return _run_argv(entry, cwd, argv, started, network=entry.network)
    finally:
        close_args(argv)
        out.remove()


def _run_argv(entry: VerifyEntry, cwd: Path, argv: list[str], started: str, *, network: bool) -> VerifyResult:
    """Start *argv* for *entry*, wait for it within the entry's timeout, and
    return its result."""
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            env=launcher_env(argv) or build_child_env(os.environ, entry.env_passthrough),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=spawn_fds(argv),
        )
    except OSError as exc:
        return VerifyResult(
            name=entry.name, argv=entry.argv, exit_code=None, timed_out=False,
            timeout_seconds=entry.timeout_seconds, stdout_tail="", stderr_tail="",
            start_error=f"{type(exc).__name__}: {exc}",
            started=started, finished=utc_timestamp(), network=network,
        )

    out_buf, err_buf, readers = start_tail_capture(
        proc, _CAPTURE_BYTES, stderr_buffer=_StderrTee(_CAPTURE_BYTES)
    )
    timed_out = False
    tree_ended = True
    try:
        with raise_on_termination():
            proc.wait(timeout=entry.timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        # Not a group kill: a command that starts its own session (the test verb
        # starting its test runner) would survive one.
        tree_ended = end_process_tree(proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_DRAIN_SECONDS)
    except BaseException:
        end_process_tree(proc.pid)
        proc.wait()
        raise

    # The bounded join keeps a daemonised descendant that still holds a pipe
    # from hanging the push.
    join_capture(readers, _DRAIN_SECONDS)
    stderr_tail = _tail(err_buf)
    if not tree_ended:
        stderr_tail = f"{stderr_tail}\n{TREE_NOT_ENDED_LINE}" if stderr_tail else TREE_NOT_ENDED_LINE
    return VerifyResult(
        name=entry.name, argv=entry.argv,
        exit_code=None if timed_out else proc.returncode, timed_out=timed_out,
        timeout_seconds=entry.timeout_seconds,
        stdout_tail=_tail(out_buf), stderr_tail=stderr_tail,
        started=started, finished=utc_timestamp(), network=network,
    )


def run_verifications(
    entries: tuple[VerifyEntry, ...],
    cwd: Path,
    *,
    precomputed: Mapping[str, VerifyResult] | None = None,
) -> tuple[VerifyResult, ...]:
    """Run *entries* in order, stopping at the first failure.

    An entry named in *precomputed* (a detached recorded run read back, see
    push.detached_verify) is not run: its result stands in its place.

    Raises VerificationFailedError on that failure. Stopping early is
    deliberate: later checks commonly assume earlier ones (an install before
    a build), and a refused push does not need the rest of the transcript.
    """
    results: list[VerifyResult] = []
    swept = False
    for entry in entries:
        known = precomputed.get(entry.name) if precomputed else None
        # Once, before the first entry sandboxed here, outside every entry's timeout.
        if not swept and known is None and not is_gate_verb(entry.argv):
            swept = True
            line = scratch_sweep.sweep()
            clear_ended()
            if line is not None:
                print(f"push: {line}", file=sys.stderr, flush=True)
        result = known if known is not None else run_verify_entry(entry, cwd)
        results.append(result)
        if not result.passed:
            raise VerificationFailedError(result, tuple(results))
    return tuple(results)


def format_output_tails(result: VerifyResult) -> str:
    parts = []
    if result.stdout_tail:
        parts.append(f"--- stdout (tail) ---\n{result.stdout_tail}")
    if result.stderr_tail:
        parts.append(f"--- stderr (tail) ---\n{result.stderr_tail}")
    return "\n".join(parts)


def _fence_for(text: str) -> str:
    """A backtick fence longer than any backtick run inside *text*, so
    captured output cannot close the block early and inject markdown."""
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


def _inert(text: str, *, single_line: bool = False) -> str:
    """*text* made safe to render inside the marked block.

    Every field written into the block goes through here, so none of them can
    forge or close it. Breaking the HTML-comment opener (rather than removing
    the two known markers) leaves no input that can re-assemble a marker after
    a single pass. *single_line* also flattens line breaks so a one-line field
    cannot start a heading or a list item of its own.
    """
    if single_line:
        text = " ".join(text.split())
    return text.replace("<!--", "<! --")


def render_verification_section(
    results: tuple[VerifyResult, ...],
    tested_sha: str | None = None,
) -> str:
    """Markdown `## Verification` section: one entry per check with its name,
    exit status, and bounded output tails. *tested_sha*, when given, is
    stamped as a `Tested commit:` line so a reader can tell which commit the
    recorded results describe."""
    lines = []
    if tested_sha:
        lines.extend([f"Tested commit: {_inert(tested_sha, single_line=True)}", ""])
    for result in results:
        mark = "PASS" if result.passed else "FAIL"
        name = _inert(result.name, single_line=True)
        status = _inert(result.status_label, single_line=True)
        widened = "; network on, declared by the repository" if result.network else ""
        lines.append(f"- **{name}**: {mark} ({status}{widened})")
        tails = _inert(format_output_tails(result))
        if tails:
            fence = _fence_for(tails)
            lines.extend(["", f"{fence}text", tails, fence, ""])
    return _wrap_section("\n".join(lines).rstrip())


def render_skipped_section(entries: tuple[VerifyEntry, ...]) -> str:
    """Section recording an explicit --skip-verify, so a skipped
    verification is visible to every reader of the PR, never silent."""
    names = ", ".join(_inert(e.name, single_line=True) for e in entries)
    return _wrap_section(f"- **SKIPPED** via --skip-verify; declared checks NOT run: {names}")


def render_reused_section(records: Sequence[VerdictRecord], head_sha: str) -> str:
    """Section recording that no check ran because a passed verdict record
    already exists for every declared check at *head_sha*: each line names the
    reused record, so a reader can see exactly which earlier run vouches."""
    lines = [f"Tested commit: {_inert(head_sha, single_line=True)}", ""]
    lines.append("No checks were run for this change: each was already recorded as passed at this commit.")
    lines.append("")
    for record in records:
        name = _inert(record.gate.partition(":")[2] or record.gate, single_line=True)
        lines.append(
            f"- **{name}**: PASS (reused record {_inert(record.id, single_line=True)}, "
            f"finished {_inert(record.finished, single_line=True)})"
        )
    return _wrap_section("\n".join(lines))


def _wrap_section(content: str) -> str:
    return (
        f"{VERIFICATION_SECTION_HEADING}\n{SECTION_BEGIN_MARKER}\n\n"
        f"{content}\n{SECTION_END_MARKER}\n"
    )


def append_section(body: str, section: str) -> str:
    """*body* with *section* in it exactly once: an existing verification
    block is replaced where it stands, otherwise *section* is appended."""
    existing = _SECTION_BLOCK_RE.search(body)
    if existing is not None:
        return body[: existing.start()] + section + body[existing.end():]
    separator = "\n" if body.endswith("\n") else "\n\n"
    return f"{body}{separator}{section}"


def append_to_existing(current: str, addition: str, *, separator: str) -> str:
    """Join *addition* onto an existing PR body *current* (the --append-body
    path). A verification block inside *addition* replaces the one already in
    *current* rather than stacking beside it; the rest of *addition* is
    appended as ordinary text."""
    block = _SECTION_BLOCK_RE.search(addition)
    if block is None:
        return f"{current}{separator}{addition}" if current else addition
    rest = (addition[: block.start()] + addition[block.end():]).strip()
    joined = f"{current}{separator}{rest}" if current and rest else (current or rest)
    return append_section(joined, block.group(0)) if joined else block.group(0)


__all__ = [
    "OUTPUT_TAIL_CHARS",
    "VERIFICATION_SECTION_HEADING",
    "VerificationFailedError",
    "VerifyResult",
    "append_section",
    "append_to_existing",
    "build_child_env",
    "describe_command",
    "format_output_tails",
    "render_reused_section",
    "render_skipped_section",
    "render_verification_section",
    "run_verifications",
    "run_verify_entry",
]
