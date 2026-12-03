"""child_sandbox -- run the agent-editable child of a gate-store verb inside a sandbox
that loadout builds, by calling the host's sandbox primitive directly.

The verbs that write a store a gate reads (``test run``, ``lint run``, ``build run``
and the verification of ``push``) run the repository's own declared command: a test,
lint or build command, plus whatever it loads (conftest, pyproject, scripts) that the
agent may have edited. That child must never run with the caller's full reach, and
the code that writes the record must never run inside the child's reach. This module
is the one place that draws that line:

* the child gets the whole filesystem read-only, exactly one writable directory
  (the sticky, shared ``work`` subdirectory of an output directory that this
  module created fresh for the run, seen at ``/tmp`` and as TMPDIR), no network unless the
  repository declares that its command needs one, a private process namespace,
  and every credential path of the session profile masked;
* the record is written afterwards by fixed code outside the sandbox, which reads
  the output directory only through ``OutputDir`` (the directory this run created,
  checked again before it is read) and parses the report itself;
* if the primitive is absent, cannot start a sandbox on this host, or does not
  bound writes, ``SandboxUnavailable`` names the executable and the failed check.
  Nothing falls back to running the child unbounded.

The primitive is optional on a host that never runs these verbs, and pluggable: it
is resolved at run time from the user-level config key ``sandbox.executable`` (a name
or a path), else by looking up the name ``bwrap`` on PATH. Pin ``sandbox.executable``
to an absolute path where PATH is not trusted. The output root defaults to
``<user config root>/state/sandbox-runs`` and moves with ``sandbox.output_root``; no
role layer grants it.

What the child can still do: write anything it likes into its output directory (the
record step trusts nothing in it beyond what it parses), read every file the caller
can read except the masked credential paths, and use the network when declared.
Hosts need user namespaces where the primitive is not setuid.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.review.atomic_io import ensure_private_dir
from clagentic_loadout.session.config import SessionConfigError, load_session_profile
from clagentic_loadout.session.layer import credential_paths_for
from clagentic_loadout.transport.provider_config import DEFAULT_USER_CONFIG_ROOT, load_user_config_section

PRIMITIVE_NAME = "bwrap"
CONFIG_SECTION = "sandbox"
KEY_EXECUTABLE = "executable"
KEY_OUTPUT_ROOT = "output_root"

#: The shared subdirectory of an output directory, its mode (sticky, open to every
#: user) and where the child sees it. Both TMPDIR and an absolute /tmp resolve there.
WORK_DIR_NAME = "work"
WORK_DIR_MODE = 0o1777
SANDBOX_TMP = "/tmp"

_PROBE_TIMEOUT_SECONDS = 30
_PROBE_NOT_READ_ONLY = 3

# Run by the primitive in the start probe: creating a file next to the output
# directory must be refused, and creating one inside it must work.
_PROBE_SOURCE = """
import os, sys
outside, inside = sys.argv[1:3]
try:
    fd = os.open(os.path.join(outside, ".probe"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except OSError:
    pass
else:
    os.close(fd)
    os.unlink(os.path.join(outside, ".probe"))
    sys.exit(%d)
with open(os.path.join(inside, ".probe"), "w") as handle:
    handle.write("ok")
""" % _PROBE_NOT_READ_ONLY


class SandboxUnavailable(Exception):
    """The sandbox cannot be built here. The message names the executable and the
    check that failed; the caller records nothing and runs nothing."""


class OutputRejected(Exception):
    """The output directory is not the one this run created, or was altered."""


def _root(config_root: str | Path | None) -> Path:
    """The user config root every setting of this module is read from."""
    return Path(config_root) if config_root is not None else DEFAULT_USER_CONFIG_ROOT


def output_root(config_root: str | Path | None = None) -> Path:
    """Where output directories are created. Not created here."""
    root = _root(config_root)
    configured = load_user_config_section(CONFIG_SECTION, config_root=root).get(KEY_OUTPUT_ROOT)
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip()).expanduser()
    return root / "state" / "sandbox-runs"


#: Where the unsandboxed part looks for its own tools (the sandbox executable, git):
#: the standard system directories, in this order, never the caller's PATH. The
#: user-level key ``sandbox.tool_dirs`` (a list of absolute directories) replaces
#: them.
TOOL_SEARCH_DIRS = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/local/sbin", "/usr/sbin", "/sbin")
KEY_TOOL_DIRS = "tool_dirs"

#: The only caller variables the unsandboxed part's own tools receive. No LD_*
#: loader variable, no PYTHON* variable, no BASH_ENV or ENV, no caller PATH.
_TOOL_ENV_ALLOW = ("HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "TMPDIR", "USER")


def _tool_dirs(config_root: str | Path | None) -> tuple[str, ...]:
    configured = load_user_config_section(CONFIG_SECTION, config_root=_root(config_root)).get(KEY_TOOL_DIRS)
    if isinstance(configured, list) and configured and all(isinstance(d, str) and d for d in configured):
        return tuple(configured)
    return TOOL_SEARCH_DIRS


def resolve_tool(name: str, config_root: str | Path | None = None) -> str | None:
    """The executable *name* in the fixed tool search (see ``TOOL_SEARCH_DIRS``), or
    None. A name with a slash is a path and is checked as written."""
    if "/" in name:
        return name if os.path.isfile(name) and os.access(name, os.X_OK) else None
    for directory in _tool_dirs(config_root):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def tool_env(config_root: str | Path | None = None) -> dict[str, str]:
    """The environment of every subprocess the unsandboxed part starts for itself:
    the allow-listed caller variables and a PATH made of the fixed tool search."""
    env = {key: os.environ[key] for key in _TOOL_ENV_ALLOW if key in os.environ}
    env["PATH"] = os.pathsep.join(_tool_dirs(config_root))
    return env


def resolve_primitive(config_root: str | Path | None = None) -> str:
    """The sandbox executable, resolved now through the fixed tool search. Raises
    SandboxUnavailable when it is not found."""
    configured = load_user_config_section(CONFIG_SECTION, config_root=_root(config_root)).get(KEY_EXECUTABLE)
    name = configured.strip() if isinstance(configured, str) and configured.strip() else PRIMITIVE_NAME
    found = resolve_tool(name, config_root)
    if found is None:
        raise SandboxUnavailable(
            f"the sandbox executable {name!r} was not found in the tool search "
            f"({', '.join(_tool_dirs(config_root))}): install it there, or set "
            f"{CONFIG_SECTION}.{KEY_EXECUTABLE} (a path) or {CONFIG_SECTION}.{KEY_TOOL_DIRS} in the user config; "
            "nothing was run or recorded"
        )
    return found


@dataclass
class OutputDir:
    """The one writable directory of a sandboxed run, created fresh by ``create``.

    ``verify`` is the record step's gate: it refuses a path that is no longer the
    directory ``create`` made (replaced, symlinked, re-created with planted
    content) or whose owner or mode changed. The directory is held open from
    creation until ``remove``, so its inode cannot be handed to a replacement."""

    path: Path
    device: int
    inode: int
    handle: int
    closed: bool = False
    work_inode: int = 0

    @property
    def work(self) -> Path:
        """The shared subdirectory: the only part of the run directory the child
        can reach, and the only place the record step reads from."""
        return self.path / WORK_DIR_NAME

    @classmethod
    def create(cls, config_root: str | Path | None = None) -> OutputDir:
        root = output_root(config_root)
        path: Path | None = None
        try:
            ensure_private_dir(root)
            path = Path(tempfile.mkdtemp(prefix="run-", dir=root))
            handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            # The run directory stays owner-only on the host, so the path to it
            # needs no search bit for anyone else. Only this subdirectory is handed
            # to the child (bound at SANDBOX_TMP), and it is open to every user
            # with the sticky bit: a command that drops to another uid can create
            # its temp files and its report there, and cannot remove or rename
            # another user's file. Created and chmod'd by name, then checked by
            # inode at every verify().
            work = path / WORK_DIR_NAME
            work.mkdir(mode=WORK_DIR_MODE)
            os.chmod(work, WORK_DIR_MODE)
            work_inode = os.lstat(work).st_ino
        except OSError as exc:
            if path is not None:
                shutil.rmtree(path, ignore_errors=True)
            raise SandboxUnavailable(
                f"cannot create a sandbox output directory under {str(root)!r}: {exc}; "
                "nothing was run or recorded"
            ) from exc
        info = os.fstat(handle)
        return cls(path, info.st_dev, info.st_ino, handle, work_inode=work_inode)

    def verify(self) -> None:
        try:
            info = os.lstat(self.path)
        except OSError as exc:
            raise OutputRejected(f"the output directory {str(self.path)!r} is gone: {exc}") from exc
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (self.device, self.inode):
            raise OutputRejected(
                f"{str(self.path)!r} is not the output directory this run created; it was replaced "
                "or is a link, so nothing in it is read"
            )
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OutputRejected(
                f"the output directory {str(self.path)!r} changed owner or mode "
                f"(owner {info.st_uid}, mode {stat.S_IMODE(info.st_mode):04o}); nothing in it is read"
            )
        try:
            work = os.lstat(self.work)
        except OSError as exc:
            raise OutputRejected(f"the shared directory {str(self.work)!r} is gone: {exc}") from exc
        if (
            not stat.S_ISDIR(work.st_mode)
            or work.st_ino != self.work_inode
            or work.st_uid != os.geteuid()
            or stat.S_IMODE(work.st_mode) != WORK_DIR_MODE
        ):
            raise OutputRejected(
                f"the shared directory {str(self.work)!r} is not the one this run created, or its owner "
                f"or mode changed (owner {work.st_uid}, mode {stat.S_IMODE(work.st_mode):04o}); "
                "nothing in it is read"
            )

    def remove(self) -> str | None:
        """Remove the directory; returns what could not be removed, else None."""
        if not self.closed:
            self.closed = True
            os.close(self.handle)
        try:
            shutil.rmtree(self.path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return f"could not remove the sandbox output directory {str(self.path)!r}: {exc}"
        return None


def credential_masks(config_root: str | Path | None = None) -> list[str]:
    """Primitive arguments that hide every credential path of the session profile.

    The paths are the ones the role layers carry as ``sandbox.filesystem.denyRead``
    (one resolved list, ``session.layer.credential_paths_for``, role-independent
    here because a verb does not know the role of its caller). A directory gets an
    empty tmpfs, a file an empty bind. A path that does not exist is left alone:
    the read-only filesystem keeps the child from creating it. Without a session
    profile there is nothing to mask."""
    try:
        loaded = load_session_profile(config_root=_root(config_root))
    except SessionConfigError as exc:
        raise SandboxUnavailable(
            f"the session profile is unreadable, so the credential paths to mask are unknown: {exc}; "
            "nothing was run or recorded"
        ) from exc
    if loaded.profile is None:
        return []
    args: list[str] = []
    masked_dirs: list[str] = []
    for raw in sorted(credential_paths_for(loaded.profile), key=len):
        path = raw.rstrip("/") or "/"
        if any(path == d or path.startswith(d + "/") for d in masked_dirs):
            continue
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            args += ["--tmpfs", path]
            masked_dirs.append(path)
        else:
            args += ["--ro-bind", os.devnull, path]
    return args


def _base_flags(network: bool) -> list[str]:
    # No --new-session: every caller starts the sandbox in a session of its own with
    # no controlling terminal and stdin on /dev/null, so the terminal-injection
    # protection it adds is already in place, and a second session would hide the
    # child's processes from the runner's session-based user-id sampling (which is
    # how a report written by a command that dropped to another user is verified)
    # and from its process-tree teardown.
    flags = [
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-ipc",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]
    if not network:
        flags.append("--unshare-net")
    return flags


def preflight(primitive: str, out: OutputDir, *, network: bool) -> None:
    """Start a sandbox with the real flags and check it bounds writes. Raises
    SandboxUnavailable naming *primitive* and the check that failed."""
    argv = [
        primitive,
        *_base_flags(network),
        "--bind", str(out.work), SANDBOX_TMP,
        "--",
        sys.executable, "-I", "-c", _PROBE_SOURCE, str(out.path.parent), SANDBOX_TMP,
    ]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            env=tool_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxUnavailable(
            f"check start probe failed: {primitive!r} could not be run ({type(exc).__name__}: {exc}); "
            "nothing was run or recorded"
        ) from exc
    if proc.returncode == _PROBE_NOT_READ_ONLY:
        raise SandboxUnavailable(
            f"check read-only probe failed: {primitive!r} started but the child could still write "
            "outside its output directory; nothing was run or recorded"
        )
    if proc.returncode != 0:
        detail = " ".join(proc.stderr.split())[-300:] or f"exit {proc.returncode}"
        raise SandboxUnavailable(
            f"check start probe failed: {primitive!r} could not start a sandbox here "
            f"(user namespaces may be unavailable to this user, or the primitive is not permitted "
            f"to mount): {detail}; nothing was run or recorded"
        )


def require_available(config_root: str | Path | None = None, *, network: bool = False) -> None:
    """Raise SandboxUnavailable unless a sandbox can be built and bounds writes.
    Creates and removes one output directory; for a verb to refuse before it
    records anything."""
    primitive = resolve_primitive(config_root)
    out = OutputDir.create(config_root)
    try:
        preflight(primitive, out, network=network)
    finally:
        out.remove()


def sandboxed_argv(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    out: OutputDir,
    network: bool,
    config_root: str | Path | None = None,
    child_env: Mapping[str, str] | None = None,
) -> list[str]:
    """*argv* wrapped to run inside the sandbox: read-only filesystem, the shared
    subdirectory of *out* as the one writable directory, seen at ``/tmp`` and set as
    TMPDIR (so a command that drops to another uid, or one that names an absolute
    /tmp, can write), credential paths masked, network off unless *network*. An
    argument that names a path under ``out.work`` on the host is rewritten to the
    path the child sees. The child's environment is *child_env* (default: the
    caller's), handed over with ``--clearenv`` and ``--setenv`` so it exists only
    inside the sandbox; the sandbox executable itself must be started with
    ``launcher_env(argv)``. A path under /tmp that the run needs (the working
    directory, an absolute first argument) stays reachable, bound back read-only
    over the shared mount. Raises SandboxUnavailable (see the module docstring).

    The caller MUST start the returned command with ``start_new_session=True`` and
    stdin on ``/dev/null``: the flags no longer carry ``--new-session``, so the
    protection against a child injecting input into the caller's terminal rests on
    the child having no controlling terminal and no readable stdin."""
    primitive = resolve_primitive(config_root)
    preflight(primitive, out, network=network)
    environment = dict(os.environ if child_env is None else child_env)
    environment["TMPDIR"] = SANDBOX_TMP
    host_work = str(out.work)
    needed = [cwd]
    if argv and os.path.isabs(argv[0]) and not argv[0].startswith(host_work):
        needed.append(argv[0])
    argv = [part.replace(host_work, SANDBOX_TMP) for part in argv]
    setenv: list[str] = ["--clearenv"]
    for key, value in environment.items():
        setenv += ["--setenv", key, value]
    return [
        primitive,
        *_base_flags(network),
        *credential_masks(config_root),
        "--bind", host_work, SANDBOX_TMP,
        *_tmp_rebinds(needed),
        *setenv,
        "--chdir", str(cwd),
        "--",
        *argv,
    ]


def _tmp_rebinds(paths: Sequence[str | Path]) -> list[str]:
    """Read-only binds that keep the host paths in *paths* reachable under /tmp.

    The shared directory is mounted over /tmp, which hides whatever the host keeps
    there: a checkout used as the working directory, an interpreter, a tool. Each
    path that resolves under /tmp is bound back read-only, at its top-level entry
    under /tmp (so the siblings a venv or a checkout needs come along). Read-only is
    what the path had before the shared mount: the whole filesystem is read-only
    except the shared directory. The trade-off: the whole top-level entry is
    visible, not just the one path, which the child could already read through the
    read-only root before the mount."""
    tmp_real = os.path.realpath(SANDBOX_TMP)
    entries: list[str] = []
    for raw in paths:
        real = os.path.realpath(str(raw))
        if not real.startswith(tmp_real + "/"):
            continue
        entry = os.path.join(tmp_real, real[len(tmp_real) + 1 :].split("/", 1)[0])
        if entry not in entries and os.path.exists(entry):
            entries.append(entry)
    args: list[str] = []
    for entry in entries:
        args += ["--ro-bind", entry, entry]
    return args


def launcher_env(argv: Sequence[str]) -> dict[str, str] | None:
    """The environment to start *argv* with: the tool allow list when *argv* is a
    sandbox invocation built by ``sandboxed_argv`` (the sandbox executable is
    unsandboxed code and must not load anything from the caller's environment),
    else None, meaning the caller's own."""
    return tool_env() if "--clearenv" in argv else None


__all__ = [
    "CONFIG_SECTION",
    "KEY_EXECUTABLE",
    "KEY_OUTPUT_ROOT",
    "KEY_TOOL_DIRS",
    "PRIMITIVE_NAME",
    "SANDBOX_TMP",
    "TOOL_SEARCH_DIRS",
    "WORK_DIR_NAME",
    "OutputDir",
    "OutputRejected",
    "SandboxUnavailable",
    "credential_masks",
    "launcher_env",
    "output_root",
    "preflight",
    "require_available",
    "resolve_primitive",
    "resolve_tool",
    "sandboxed_argv",
    "tool_env",
]
