"""review.carrier — run one configured review command against one prompt.

A carrier is an argv (see review.profile_config) executed directly with the
prompt on stdin. This module classifies the outcome without interpreting the
reply: ok (exit 0), unavailable (the executable is absent, or exit 127),
timeout, or failed (any other non-zero exit). stderr and a bounded excerpt of
stdout are always kept, including on a timeout, so a stall can be diagnosed
from the per-chunk record instead of being a bare "timed out".
"""

from __future__ import annotations

import contextlib
import re
import subprocess
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.bounded_capture import join_capture, start_stdin_feed, start_tail_capture
from clagentic_loadout.process_tree import end_process_tree
from clagentic_loadout.review.atomic_io import (
    PRIVATE_FILE_MODE,
    ensure_private_dir,
    write_bytes_atomic,
)

EXIT_COMMAND_NOT_FOUND = 127
EXCERPT_LIMIT = 2000
#: Head kept ahead of the elision marker in a tail excerpt.
HEAD_PREFIX = 300
LAST_LINE_LIMIT = 300
#: Upper bound on the full-stderr file kept per failed call.
STDERR_FILE_LIMIT = 256 * 1024
#: Bytes of an engine's stdout kept. The reply is a findings array of a few KB;
#: a reply past this bound has lost its opening and is read as an invalid one.
STDOUT_CAPTURE_LIMIT = 8 * 1024 * 1024
_CLASSIFY_WINDOW = 4096
#: How many trailing non-empty stderr lines are searched for an engine error.
_CLASSIFY_LINES = 3

UNAVAILABLE_REASON_USAGE_LIMIT = "usage_limit"
#: Lowercase phrases an engine prints when its account quota is spent.
_USAGE_LIMIT_MARKERS = ("usage_limit_exceeded", "hit your usage limit")
#: How long to wait for pipes to close after the process group is killed.
_DRAIN_SECONDS = 5

KIND_OK = "ok"
KIND_UNAVAILABLE = "unavailable"
KIND_TIMEOUT = "timeout"
KIND_FAILED = "failed"

#: A call is repeated once when it times out or exits non-zero.
_TRANSIENT_KINDS = (KIND_TIMEOUT, KIND_FAILED)

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


@dataclass(frozen=True)
class EngineResult:
    kind: str
    text: str = ""
    exit_code: int | None = None
    stderr_excerpt: str = ""
    stdout_excerpt: str = ""
    detail: str = ""
    #: True when the failure comes from the local setup (bad working
    #: directory, unexecutable file), so repeating the call cannot change it.
    deterministic: bool = False
    #: Why an engine that ran is nevertheless unavailable (see
    #: UNAVAILABLE_REASON_USAGE_LIMIT); empty for an ordinary absence.
    unavailable_reason: str = ""
    #: Last non-empty stderr line: where an engine reports why it failed.
    stderr_last_line: str = ""
    #: Path of the bounded full-stderr file kept in the run directory, if any.
    stderr_file: str = ""
    #: REFUSAL_PATH or REFUSAL_HOST when the engine's stderr reports the sandbox
    #: refusing a write or an outbound connection; empty otherwise.
    refusal_kind: str = ""
    #: The refused path or host; empty when the refusal named none.
    refusal_target: str = ""


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


def excerpt(data: bytes | str | None, limit: int = EXCERPT_LIMIT) -> str:
    """Bounded, decoded head excerpt of captured output (None-safe). Right for
    a model reply; for diagnostics use tail_excerpt."""
    text = _decode(data)
    if len(text) > limit:
        return text[:limit] + f"... [{len(text) - limit} more characters]"
    return text


def tail_excerpt(
    data: bytes | str | None, limit: int = EXCERPT_LIMIT, head: int = HEAD_PREFIX
) -> str:
    """Bounded excerpt that keeps the END of the output, with a short head
    prefix and an explicit elision marker between. An engine that echoes its
    prompt to stderr puts the actual failure last, so a head-only excerpt would
    be all prompt."""
    text = _decode(data)
    if len(text) <= limit:
        return text
    head = min(head, limit // 2)
    elided = len(text) - limit
    return text[:head] + f"\n... [{elided} characters elided] ...\n" + text[len(text) - (limit - head):]


def last_line(data: bytes | str | None) -> str:
    """Last non-empty line of *data*, bounded; empty when there is none."""
    for line in reversed(_decode(data).splitlines()):
        if line.strip():
            return line.strip()[:LAST_LINE_LIMIT]
    return ""


def classify_unavailable(stderr: bytes | str | None) -> str:
    """Reason an engine that ran is out of service, read from the last few
    non-empty stderr lines only: the engine echoes the prompt first and its own
    error comes after, and a reviewed diff may legitimately contain these
    phrases. The echoed prompt ends with the output contract, so a phrase from
    the diff never sits in the final lines."""
    lines = [line for line in _decode(stderr)[-_CLASSIFY_WINDOW:].splitlines() if line.strip()]
    window = "\n".join(lines[-_CLASSIFY_LINES:]).lower()
    if any(marker in window for marker in _USAGE_LIMIT_MARKERS):
        return UNAVAILABLE_REASON_USAGE_LIMIT
    return ""


REFUSAL_PATH = "path"
REFUSAL_HOST = "host"
#: What a stage line says when a refusal was reported but named nothing.
REFUSAL_NOT_NAMED = "none named"
#: How many trailing non-empty stderr lines are searched for a sandbox refusal.
_REFUSAL_LINES = 20
_READ_ONLY_MARKER = "read-only file system"
_DENIAL_MARKERS = ("denied", "blocked", "not allowed", "not in the allow", "forbidden")
_CONNECTION_WORDS = ("connect", "network", "outbound", "proxy", "egress")
_PATH_RE = re.compile(r"(?<![\w./-])/[^\s'\"`:,;()<>]+")
_HOST_RE = re.compile(
    r"(?:(?<![\w./-])|(?<=://))(?:(?:[a-z0-9-]+\.)+[a-z]{2,}|\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?(?![\w.-])",
    re.IGNORECASE,
)
#: A single-label host names itself only with an explicit port (localhost:443);
#: tried after _HOST_RE so a dotted host anywhere on the line wins.
_BARE_HOST_RE = re.compile(
    r"(?:(?<![\w./-])|(?<=://))[a-z0-9][a-z0-9-]*:\d{1,5}(?![\w.-])", re.IGNORECASE
)


def classify_sandbox_refusal(stderr: bytes | str | None) -> tuple[str, str]:
    """(kind, target) of a sandbox refusal an engine reported on stderr, or
    ("", "") when it reported none. A write refused with "Read-only file system"
    names the path; a denied outbound connection names the host. A refusal that
    names nothing returns its kind with an empty target, never a guess. Only the
    last lines are read, for the reason classify_unavailable gives."""
    lines = [line for line in _decode(stderr).splitlines() if line.strip()][-_REFUSAL_LINES:]
    for line in reversed(lines):
        lowered = line.lower()
        marker = lowered.find(_READ_ONLY_MARKER)
        if marker >= 0:
            before = _PATH_RE.findall(line[:marker])
            after = _PATH_RE.findall(line[marker:])
            return REFUSAL_PATH, (before[-1] if before else after[0] if after else "")
        if any(m in lowered for m in _DENIAL_MARKERS) and any(
            word in lowered for word in _CONNECTION_WORDS
        ):
            match = _HOST_RE.search(line) or _BARE_HOST_RE.search(line)
            return REFUSAL_HOST, match.group(0) if match else ""
    return "", ""


REFUSAL_KEYS = (f"refused_{REFUSAL_PATH}", f"refused_{REFUSAL_HOST}")


def refusal_fields(result: "EngineResult") -> dict[str, str]:
    """The record/stage fields for *result*'s sandbox refusal: refused_path or
    refused_host, valued REFUSAL_NOT_NAMED when none was named; empty when the
    engine reported no refusal."""
    if not result.refusal_kind:
        return {}
    return {f"refused_{result.refusal_kind}": result.refusal_target or REFUSAL_NOT_NAMED}


def _refusal_kwargs(stderr: bytes | str | None) -> dict[str, str]:
    kind, target = classify_sandbox_refusal(stderr)
    return {"refusal_kind": kind, "refusal_target": target}


def _save_stderr(stderr: bytes | str | None, log_dir: Path | None, label: str) -> str:
    """Keep the tail of the full stderr in *log_dir* (the run directory) and
    return its path; empty when nothing was kept. Never raises: losing the
    file must not turn a diagnosable failure into a crash."""
    data = stderr.encode("utf-8") if isinstance(stderr, str) else stderr
    if log_dir is None or not data:
        return ""
    path = log_dir / f"{label}-{uuid.uuid4().hex[:12]}.stderr"
    try:
        # An engine's stderr echoes the prompt, so it holds the reviewed diff:
        # owner-only from the moment it exists, directory and file both.
        ensure_private_dir(log_dir)
        write_bytes_atomic(path, data[-STDERR_FILE_LIMIT:], mode=PRIVATE_FILE_MODE)
    except OSError:
        return ""
    return str(path)


def _kill_group(proc: "subprocess.Popen[bytes]") -> bool:
    # The engine may start helpers in sessions of their own, which a group kill
    # does not reach; the shared primitive ends those too, and itself falls back
    # to the leader's group when it cannot finish. False: part of the tree is left.
    return end_process_tree(proc.pid)


def run_in_process_group(
    argv: Sequence[str],
    *,
    input: bytes,
    capture_output: bool,
    timeout: float,
    cwd: str,
) -> "subprocess.CompletedProcess[bytes]":
    """subprocess.run semantics, except the child leads its own process group
    and a timeout kills the whole group. subprocess.run kills only the direct
    child and then waits for pipe EOF, so a carrier whose grandchildren inherit
    stdout would hang past the timeout. Output is captured through
    bounded_capture, so memory stays flat: only the last STDOUT_CAPTURE_LIMIT
    bytes of stdout and STDERR_FILE_LIMIT bytes of stderr are returned."""
    if not capture_output:
        raise ValueError("run_in_process_group always captures output")
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        start_new_session=True,
    )
    # communicate() would hold each stream whole; an engine that echoes the
    # whole prompt to stderr makes that tens of KB per chunk, times the run's
    # parallelism, and unbounded for a pathological engine. The tails below
    # are all the classification and the saved stderr file ever use.
    start_stdin_feed(proc, input)
    out_buf, err_buf, readers = start_tail_capture(
        proc, STDOUT_CAPTURE_LIMIT, stderr_limit=STDERR_FILE_LIMIT
    )
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        ended = _kill_group(proc)
        # A descendant that left the group can still hold a pipe open; report
        # what was captured rather than waiting on it. The wait also reaps the
        # direct child, which would otherwise stay a zombie for the life of
        # this process.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_DRAIN_SECONDS)
        join_capture(readers, _DRAIN_SECONDS)
        expired = subprocess.TimeoutExpired(
            list(argv), timeout, output=out_buf.value(), stderr=err_buf.value()
        )
        # Read back by run_engine; not a field of the exception type.
        expired.tree_not_ended = not ended  # type: ignore[attr-defined]
        raise expired from None
    except BaseException:
        _kill_group(proc)
        proc.wait()
        raise
    join_capture(readers, _DRAIN_SECONDS)
    return subprocess.CompletedProcess(
        list(argv), proc.returncode, out_buf.value(), err_buf.value()
    )


def run_engine(
    argv: Sequence[str],
    prompt: str,
    timeout: float,
    *,
    cwd: Path,
    runner: Runner = run_in_process_group,
    log_dir: Path | None = None,
    label: str = "engine",
) -> EngineResult:
    """Execute *argv* once with *prompt* on stdin. With *log_dir*, a failed
    call's stderr is also kept there (bounded) and referenced by the result."""
    # subprocess raises FileNotFoundError for a missing cwd exactly as it does
    # for a missing executable; checking first keeps a bad run directory from
    # being reported as an absent engine and handed to the fallback.
    if not cwd.is_dir():
        return EngineResult(
            kind=KIND_FAILED,
            detail=f"cannot run {argv[0]!r}: working directory {str(cwd)!r} does not exist",
            deterministic=True,
        )
    try:
        proc = runner(
            list(argv),
            input=prompt.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            cwd=str(cwd),
        )
    except subprocess.TimeoutExpired as exc:
        detail = f"no reply within {timeout:g}s"
        if getattr(exc, "tree_not_ended", False):
            detail += "; part of the review process tree could not be ended"
        return EngineResult(
            kind=KIND_TIMEOUT,
            stderr_excerpt=tail_excerpt(exc.stderr),
            stdout_excerpt=tail_excerpt(exc.stdout),
            detail=detail,
            stderr_last_line=last_line(exc.stderr),
            stderr_file=_save_stderr(exc.stderr, log_dir, label),
            **_refusal_kwargs(exc.stderr),
        )
    except FileNotFoundError as exc:
        # Only a missing executable means "engine absent". PermissionError (a
        # present but non-executable file) is a misconfiguration and falls to
        # the OSError branch below, so it is not silently handed to a fallback.
        return EngineResult(
            kind=KIND_UNAVAILABLE,
            detail=f"cannot execute {argv[0]!r}: {exc}",
        )
    except OSError as exc:
        return EngineResult(
            kind=KIND_FAILED, detail=f"cannot run {argv[0]!r}: {exc}", deterministic=True
        )

    stderr = tail_excerpt(proc.stderr)
    stdout = tail_excerpt(proc.stdout)
    if proc.returncode == 0:
        return EngineResult(
            kind=KIND_OK,
            text=proc.stdout.decode("utf-8", "replace"),
            exit_code=0,
            stderr_excerpt=stderr,
            stdout_excerpt=stdout,
        )

    diagnostics = {
        "exit_code": proc.returncode,
        "stderr_excerpt": stderr,
        "stdout_excerpt": stdout,
        "stderr_last_line": last_line(proc.stderr),
        "stderr_file": _save_stderr(proc.stderr, log_dir, label),
        **_refusal_kwargs(proc.stderr),
    }
    if proc.returncode == EXIT_COMMAND_NOT_FOUND:
        return EngineResult(
            kind=KIND_UNAVAILABLE,
            detail=f"{argv[0]!r} exited {EXIT_COMMAND_NOT_FOUND} (engine absent)",
            **diagnostics,
        )
    reason = classify_unavailable(proc.stderr)
    if reason:
        # The engine is up but will refuse every call until its quota resets,
        # so it is treated like an absent one: no retry, straight to fallback.
        return EngineResult(
            kind=KIND_UNAVAILABLE,
            detail=f"{argv[0]!r} exited {proc.returncode}: engine unavailable ({reason})",
            unavailable_reason=reason,
            **diagnostics,
        )
    return EngineResult(
        kind=KIND_FAILED,
        detail=f"{argv[0]!r} exited {proc.returncode}",
        **diagnostics,
    )


def run_engine_with_retry(
    argv: Sequence[str],
    prompt: str,
    timeout: float,
    *,
    cwd: Path,
    runner: Runner = run_in_process_group,
    log_dir: Path | None = None,
    label: str = "engine",
) -> EngineResult:
    """run_engine, repeated once when the first call timed out or exited
    non-zero. An absent or quota-exhausted engine and a local-setup failure
    are never retried: nothing changes between two calls."""
    kwargs = {"cwd": cwd, "runner": runner, "log_dir": log_dir, "label": label}
    result = run_engine(argv, prompt, timeout, **kwargs)
    if result.kind in _TRANSIENT_KINDS and not result.deterministic:
        result = run_engine(argv, prompt, timeout, **kwargs)
    return result
