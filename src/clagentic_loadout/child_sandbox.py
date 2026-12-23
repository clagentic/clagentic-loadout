"""child_sandbox -- run the agent-editable child of a gate-store verb inside a sandbox
that loadout builds, by calling the host's sandbox primitive directly.

The verbs that write a store a gate reads (``test run``, ``lint run``, ``build run``
and the verification of ``push``) run the repository's own declared command: a test,
lint or build command, plus whatever it loads (conftest, pyproject, scripts) that the
agent may have edited. That child must never run with the caller's full reach, and
the code that writes the record must never run inside the child's reach. This module
is the one place that draws that line:

* the child gets the whole filesystem read-only (the host /tmp included: nothing
  is hidden and nothing is mounted over it), exactly one writable directory (a
  fresh, unlisted, sticky ``0o1733`` directory that this module created for the run
  under the host TMPDIR, else /tmp, bound at its own host path and set as TMPDIR; a
  write to any other absolute /tmp path fails read-only), no network unless the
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
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from clagentic_loadout.review.atomic_io import ensure_private_dir
from clagentic_loadout.session.config import SessionConfigError, load_session_profile
from clagentic_loadout.session.layer import credential_paths_for
from clagentic_loadout.transport.provider_config import DEFAULT_USER_CONFIG_ROOT, load_user_config_section

PRIMITIVE_NAME = "bwrap"
CONFIG_SECTION = "sandbox"
KEY_EXECUTABLE = "executable"
KEY_OUTPUT_ROOT = "output_root"
#: Secret-key disposition of `sandbox:` for `config show`.
CONFIG_SECRET_KEYS = (
    {"section": CONFIG_SECTION, "reason": "executable, output root and tool directory paths only"},
)

#: The child's one writable directory: created fresh for each run under the host
#: temp location, its name random and unlisted. Mode 0o1733: any user may enter and
#: create files in it (a command that drops to another user can write its temp files
#: and its report), nobody but the owner can list it, and the sticky bit keeps one
#: user from removing or renaming another's file.
WORK_DIR_PREFIX = "loadout-run-"
WORK_DIR_MODE = 0o1733

# TMPDIR (via tempfile.gettempdir) is tried first. These are the POSIX/FHS
# standard temporary directories, the same fallback set the standard library's
# tempfile module tries; they are not a deployment- or host-specific path.
_FALLBACK_BASES = ("/tmp", "/var/tmp")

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


def others_can_traverse(path: Path) -> bool:
    """True when every directory from the root down to *path* has the search bit
    for others, along both the lexical chain (the path as written, which is how
    the sandbox binds it and how another user reaches it) and the resolved chain
    (where a symlink leads)."""
    for start in (Path(os.path.abspath(path)), path.resolve()):
        current = start
        while True:
            try:
                if not current.stat().st_mode & stat.S_IXOTH:
                    return False
            except OSError:
                return False
            if current.parent == current:
                break
            current = current.parent
    return True


def scratch_base() -> Path:
    """The first temp location we can create in that an unrelated user can reach,
    else the process's own temp dir (which still serves a command that keeps the
    caller's user)."""
    default = Path(tempfile.gettempdir())
    for candidate in (default, *(Path(p) for p in _FALLBACK_BASES)):
        if candidate.is_dir() and os.access(candidate, os.W_OK | os.X_OK) and others_can_traverse(candidate):
            return candidate
    return default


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
    """The directories of a sandboxed run, created fresh by ``create``.

    ``path`` is the private run directory under the output root (owner-only, never
    reachable from the sandbox). ``work`` is the child's one writable directory,
    under the host temp location (``scratch_base``), random name, mode
    ``WORK_DIR_MODE``, bound read-write at its own host path and set as TMPDIR;
    it is the only place the record step reads the report from.

    ``verify`` is the record step's gate: it refuses a path that is no longer the
    directory ``create`` made (replaced, symlinked, re-created with planted
    content) or whose owner or mode changed. Both directories are held open from
    creation until ``remove``, so their inodes cannot be handed to a replacement."""

    path: Path
    device: int
    inode: int
    handle: int
    work: Path
    work_device: int
    work_inode: int
    work_handle: int
    closed: bool = False

    @classmethod
    def create(cls, config_root: str | Path | None = None) -> OutputDir:
        root = output_root(config_root)
        path: Path | None = None
        work: Path | None = None
        handles: list[int] = []
        try:
            ensure_private_dir(root)
            path = Path(tempfile.mkdtemp(prefix="run-", dir=root))
            handles.append(os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
            # Created and chmod'd by name, then held open and checked by inode,
            # owner and exact mode at every verify().
            work = Path(tempfile.mkdtemp(prefix=WORK_DIR_PREFIX, dir=scratch_base()))
            os.chmod(work, WORK_DIR_MODE)
            handles.append(os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
        except OSError as exc:
            for handle in handles:
                os.close(handle)
            for leftover in (path, work):
                if leftover is not None:
                    shutil.rmtree(leftover, ignore_errors=True)
            raise SandboxUnavailable(
                f"cannot create a sandbox output directory under {str(root)!r} and a writable "
                f"directory under the temp location: {exc}; nothing was run or recorded"
            ) from exc
        info, work_info = os.fstat(handles[0]), os.fstat(handles[1])
        return cls(path, info.st_dev, info.st_ino, handles[0], work, work_info.st_dev, work_info.st_ino, handles[1])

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
            or (work.st_dev, work.st_ino) != (self.work_device, self.work_inode)
            or work.st_uid != os.geteuid()
            or stat.S_IMODE(work.st_mode) != WORK_DIR_MODE
        ):
            raise OutputRejected(
                f"the shared directory {str(self.work)!r} is not the one this run created, or its owner "
                f"or mode changed (owner {work.st_uid}, mode {stat.S_IMODE(work.st_mode):04o}); "
                "nothing in it is read"
            )

    def remove(self) -> str | None:
        """Remove both directories; returns what could not be removed, else None."""
        if not self.closed:
            self.closed = True
            os.close(self.handle)
            os.close(self.work_handle)
        problems: list[str] = []
        for directory, label in ((self.path, "output directory"), (self.work, "writable directory")):
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                continue
            except OSError as exc:
                problems.append(f"could not remove the sandbox {label} {str(directory)!r}: {exc}")
        return "; ".join(problems) or None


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


#: Names a declared cache variable may never take: the launcher owns them.
_CACHE_ENV_RESERVED = ("TMPDIR", "PATH", "HOME")
_CACHE_ENV_NAME_RE = re.compile(r"\A[A-Z_][A-Z0-9_]*\Z")

#: Subdirectory of the writable directory that holds the per-run cache directories.
CACHE_SUBDIR = "cache"


def parse_cache_env(value: object, where: str) -> tuple[str, ...]:
    """The cache variable names a repository declares at key path *where*
    (``cache_env``): a list of upper-case environment variable names, or nothing.
    Raises ValueError naming *where* and the offending value for a path, a value
    with '=', a lowercase name, ``TMPDIR``, ``PATH``, ``HOME`` or any ``LD_*``
    name. The one validator every profile block that declares ``cache_env`` calls."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of environment variable names, got {value!r}")
    for item in value:
        if not isinstance(item, str) or _CACHE_ENV_NAME_RE.match(item) is None:
            raise ValueError(
                f"{where} entry {item!r} is not an environment variable name "
                "(upper-case letters, digits and '_'; no path and no '=')"
            )
        if item in _CACHE_ENV_RESERVED or item.startswith("LD_"):
            raise ValueError(f"{where} entry {item!r} is reserved: the launcher sets it, or it loads code")
    return tuple(dict.fromkeys(value))


#: Subdirectory of the writable directory that is the child's HOME under an isolated-home run.
ISOLATED_HOME_SUBDIR = "home"
#: Commands load configuration and code from HOME, so only its owner may create entries; others may still enter.
ISOLATED_HOME_MODE = 0o711
#: Not inherited under an isolated HOME: each would lead a command back into the caller's real
#: home, or (the last two) into the caller's running user session, which a clean runner lacks.
ISOLATED_HOME_DROPPED_ENV = (
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
)


def parse_env_override(text: str) -> tuple[str, str]:
    """One per-run ``NAME=VALUE`` override, split at the first '='. Raises ValueError
    for text with no '=', a name that is not upper-case letters, digits and '_', a
    reserved name (``TMPDIR``, ``PATH``, ``HOME`` or any ``LD_*``: the launcher owns
    them, or they load code) or a value holding a NUL. The message names the
    name or the text read, never the value: a value may be a secret."""
    name, sep, value = text.partition("=")
    if not sep:
        raise ValueError(f"environment override {text!r} is not NAME=VALUE")
    if _CACHE_ENV_NAME_RE.match(name) is None:
        raise ValueError(
            f"environment override name {name!r} is not valid: use upper-case letters, digits and '_', "
            "not starting with a digit"
        )
    if name == "HOME":
        raise ValueError("environment override name 'HOME' is reserved: use --isolated-home for an empty HOME")
    if name in _CACHE_ENV_RESERVED or name.startswith("LD_"):
        raise ValueError(f"environment override name {name!r} is reserved: the launcher sets it, or it loads code")
    if "\0" in value:
        raise ValueError(f"the value of environment override {name!r} contains a NUL character")
    return name, value


#: Environment variables a sandboxed child inherits from the calling process when its
#: block restricts the environment. Everything else (tokens, API keys, cloud
#: credentials) is dropped unless the block names it in ``env_passthrough``.
#: Locale variables are named one by one: a prefix match on ``LC_`` would also pass a
#: caller's ``LC_API_TOKEN``.
CHILD_ENV_ALLOWLIST = (
    "PATH", "HOME", "TMPDIR",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_COLLATE", "LC_MESSAGES", "LC_MONETARY",
    "LC_NUMERIC", "LC_TIME", "LC_ADDRESS", "LC_IDENTIFICATION", "LC_MEASUREMENT", "LC_NAME",
    "LC_PAPER", "LC_TELEPHONE",
)

ENV_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


def build_child_env(source: Mapping[str, str], passthrough: Iterable[str] = ()) -> dict[str, str]:
    """The environment a restricted child runs under: the allowlisted variables of
    *source* plus any explicitly named in *passthrough*."""
    extra = frozenset(passthrough)
    return {
        key: value
        for key, value in source.items()
        if key in CHILD_ENV_ALLOWLIST or key in extra
    }


def parse_env_passthrough(value: object, where: str, *, upper_case_only: bool = False) -> tuple[str, ...]:
    """The variable names a block hands through to its child (``env_passthrough``) at
    key path *where*: a list of environment variable names (the caller passes ``[]``
    for an absent key, so an explicit null is refused). Raises ValueError naming
    *where* and the value for a non-list, a path, a value with '=' or any other
    non-name; with *upper_case_only* a lowercase name is refused too. The one
    validator every block that declares ``env_passthrough`` calls."""
    pattern = _CACHE_ENV_NAME_RE if upper_case_only else ENV_NAME_RE
    if not isinstance(value, list) or not all(isinstance(n, str) and pattern.match(n) for n in value):
        raise ValueError(f"{where} must be a list of environment variable names, got {value!r}")
    return tuple(value)


def _cache_env_setup(out: OutputDir, names: Sequence[str]) -> dict[str, str]:
    """Create ``<out.work>/cache/<NAME>`` for each declared name and return the
    variable-to-path map. Fresh for the run (the writable directory is), and inside
    the one writable bind, so nothing else becomes writable and the directories go
    with the run. Prepare and command of one run share them."""
    if not names:
        return {}
    cache = out.work / CACHE_SUBDIR
    paths: dict[str, str] = {}
    for directory in (cache, *(cache / name for name in names)):
        try:
            directory.mkdir(exist_ok=True)
            directory.chmod(WORK_DIR_MODE)
        except OSError as exc:
            raise SandboxUnavailable(
                f"cannot create the cache directory {str(directory)!r}: {exc}; nothing was run or recorded"
            ) from exc
    for name in names:
        paths[name] = str(cache / name)
    return paths


def _isolated_home_setup(out: OutputDir) -> str:
    """Create the empty HOME directory of an isolated-home run inside the one writable
    directory and return its path."""
    home = out.work / ISOLATED_HOME_SUBDIR
    try:
        # Created with the mode, so others never hold write even before the chmod,
        # which restores the bits a narrow umask took away.
        home.mkdir(mode=ISOLATED_HOME_MODE)
        home.chmod(ISOLATED_HOME_MODE)
    except OSError as exc:
        raise SandboxUnavailable(
            f"cannot create the isolated home directory {str(home)!r}: {exc}; nothing was run or recorded"
        ) from exc
    return str(home)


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


ARGS_FLAG = "--args"


def _args_file(out: OutputDir, args: Sequence[str]) -> IO[bytes]:
    """An unlinked file under ``out.work`` holding *args* NUL-terminated, rewound,
    for the primitive's ``--args FD``. It has no name, so nothing else can open it,
    and the child's filesystem never lists it. Raises SandboxUnavailable when it
    cannot be made or an argument holds a NUL (it could not be passed intact)."""
    if any("\0" in arg for arg in args):
        raise SandboxUnavailable(
            "an environment name or value for the sandboxed child contains a NUL byte, "
            "which cannot be passed intact; nothing was run or recorded"
        )
    try:
        handle = tempfile.TemporaryFile(dir=out.work)
    except OSError as exc:
        raise SandboxUnavailable(
            f"cannot create the argument file under {str(out.work)!r}: {exc}; nothing was run or recorded"
        ) from exc
    try:
        handle.write(b"".join(os.fsencode(arg) + b"\0" for arg in args))
        handle.flush()
        handle.seek(0)
    except OSError as exc:
        handle.close()
        raise SandboxUnavailable(
            f"cannot write the argument file under {str(out.work)!r}: {exc}; nothing was run or recorded"
        ) from exc
    return handle


class SandboxArgv(list):
    """The command ``sandboxed_argv`` returns: a plain argument list plus the open
    file the primitive reads its environment arguments from (``--args FD``). The
    spawner passes ``spawn_fds(argv)`` as ``pass_fds`` and calls ``close_args``
    once the command has been started (or will not be)."""

    args_file: IO[bytes] | None = None


def spawn_fds(argv: Sequence[str]) -> tuple[int, ...]:
    """The descriptors the spawner of *argv* must pass to the child (``pass_fds``):
    the argument file of a ``sandboxed_argv`` command, none for any other command."""
    handle = getattr(argv, "args_file", None)
    return () if handle is None or handle.closed else (handle.fileno(),)


def close_args(argv: Sequence[str]) -> None:
    """Close the argument file of a ``sandboxed_argv`` command; safe to repeat and
    a no-op for any other command."""
    handle = getattr(argv, "args_file", None)
    if handle is not None:
        handle.close()


def preflight(primitive: str, out: OutputDir, *, network: bool) -> None:
    """Start a sandbox with the real flags and check it bounds writes and reads
    its arguments from a descriptor. Raises SandboxUnavailable naming *primitive*
    and the check that failed."""
    args = _args_file(out, ["--clearenv"])
    try:
        argv = [
            primitive,
            *_base_flags(network),
            "--bind", str(out.work), str(out.work),
            ARGS_FLAG, str(args.fileno()),
            "--",
            sys.executable, "-I", "-c", _PROBE_SOURCE, str(out.path.parent), str(out.work),
        ]
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=_PROBE_TIMEOUT_SECONDS,
                stdin=subprocess.DEVNULL,
                env=tool_env(),
                pass_fds=(args.fileno(),),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailable(
                f"check start probe failed: {primitive!r} could not be run ({type(exc).__name__}: {exc}); "
                "nothing was run or recorded"
            ) from exc
    finally:
        args.close()
    if proc.returncode == _PROBE_NOT_READ_ONLY:
        raise SandboxUnavailable(
            f"check read-only probe failed: {primitive!r} started but the child could still write "
            "outside its output directory; nothing was run or recorded"
        )
    if proc.returncode != 0:
        detail = " ".join(proc.stderr.split())[-300:] or f"exit {proc.returncode}"
        if ARGS_FLAG in proc.stderr:
            raise SandboxUnavailable(
                f"check arguments-from-descriptor failed: {primitive!r} does not support {ARGS_FLAG} FD, "
                f"which keeps environment values out of the process arguments: {detail}; "
                "nothing was run or recorded"
            )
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
    cache_env: Sequence[str] = (),
    env_overrides: Mapping[str, str] | None = None,
    isolated_home: bool = False,
) -> SandboxArgv:
    """*argv* wrapped to run inside the sandbox: read-only filesystem (the host
    /tmp included, nothing hidden, no bind over it), ``out.work`` as the one
    writable directory, bound at its own host path and set as TMPDIR (so a command
    that drops to another uid can write its temp files and report; a write to any
    other absolute /tmp path fails read-only), credential paths masked, network off
    unless *network*. The child's environment is *child_env* (default: the
    caller's), handed over as ``--clearenv`` and ``--setenv`` arguments read from
    an unlinked file (``--args FD``), so no value appears in the process arguments,
    which other local users can read, and the environment exists only inside the
    sandbox. The sandbox executable itself must be started with
    ``launcher_env(argv)`` and ``pass_fds=spawn_fds(argv)``, and the file closed
    with ``close_args(argv)`` afterwards. A primitive without ``--args`` raises
    SandboxUnavailable (see the module docstring); there is no argument fallback.

    Each name in *cache_env* (validated by ``parse_cache_env``) is set to a fresh
    directory under ``out.work``, overriding any value from *child_env* or the
    caller: a toolchain cache that lives outside TMPDIR stays inside the one
    writable directory and is cold on every run.

    *env_overrides* (names validated by ``parse_env_override``) are set on top of the
    child's environment, before the cache variables, so a declared cache directory
    still wins. With *isolated_home* HOME is a fresh empty directory under
    ``out.work``, removed with it, and the ``ISOLATED_HOME_DROPPED_ENV`` variables
    are not inherited.

    The caller MUST start the returned command with ``start_new_session=True`` and
    stdin on ``/dev/null``: the flags no longer carry ``--new-session``, so the
    protection against a child injecting input into the caller's terminal rests on
    the child having no controlling terminal and no readable stdin."""
    primitive = resolve_primitive(config_root)
    preflight(primitive, out, network=network)
    environment = dict(os.environ if child_env is None else child_env)
    host_work = str(out.work)
    environment["TMPDIR"] = host_work
    if isolated_home:
        # Before the overrides are set, so an override of one of these still applies.
        for name in ISOLATED_HOME_DROPPED_ENV:
            environment.pop(name, None)
    environment.update(env_overrides or {})
    if isolated_home:
        environment["HOME"] = _isolated_home_setup(out)
    environment.update(_cache_env_setup(out, parse_cache_env(list(cache_env), "cache_env")))
    setenv: list[str] = ["--clearenv"]
    for key, value in environment.items():
        setenv += ["--setenv", key, value]
    masks = credential_masks(config_root)
    args = _args_file(out, setenv)
    result = SandboxArgv(
        [
            primitive,
            *_base_flags(network),
            *masks,
            "--bind", host_work, host_work,
            ARGS_FLAG, str(args.fileno()),
            "--chdir", str(cwd),
            "--",
            *argv,
        ]
    )
    result.args_file = args
    return result


def launcher_env(argv: Sequence[str]) -> dict[str, str] | None:
    """The environment to start *argv* with: the tool allow list when *argv* is a
    sandbox invocation built by ``sandboxed_argv`` (the sandbox executable is
    unsandboxed code and must not load anything from the caller's environment),
    else None, meaning the caller's own. A sandbox invocation is recognised by its
    ``--args`` flag before the ``--`` that ends the sandbox's own flags, together
    with ``--die-with-parent``, so a wrapped command's own words never match."""
    head = list(argv[: argv.index("--")] if "--" in argv else argv)
    return tool_env() if ARGS_FLAG in head and "--die-with-parent" in head else None


__all__ = [
    "CONFIG_SECTION",
    "KEY_EXECUTABLE",
    "KEY_OUTPUT_ROOT",
    "KEY_TOOL_DIRS",
    "PRIMITIVE_NAME",
    "ARGS_FLAG",
    "TOOL_SEARCH_DIRS",
    "WORK_DIR_MODE",
    "WORK_DIR_PREFIX",
    "CACHE_SUBDIR",
    "CHILD_ENV_ALLOWLIST",
    "ENV_NAME_RE",
    "OutputDir",
    "OutputRejected",
    "SandboxArgv",
    "SandboxUnavailable",
    "build_child_env",
    "close_args",
    "credential_masks",
    "launcher_env",
    "others_can_traverse",
    "output_root",
    "parse_cache_env",
    "parse_env_override",
    "parse_env_passthrough",
    "preflight",
    "require_available",
    "resolve_primitive",
    "resolve_tool",
    "sandboxed_argv",
    "scratch_base",
    "spawn_fds",
    "tool_env",
]
