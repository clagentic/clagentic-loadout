"""push.private_repo -- an opt-in fixed hook and config environment for the git
runs of `push.git_push`.

Off by default. A USER-LEVEL config key (or environment variable) turns it on;
a repository's own config cannot. With it on, each network git command runs
from a private bare repository with a fixed config, which borrows the
checkout's objects through an alternates file (`PrivateRepository`). Objects,
refs and upstream reach the checkout through separate git commands, and the
repository's pre-push hooks run as a step of their own (`Checkout`).

For a partial clone the private repository gets a promisor remote of its own, at
the approved fetch address (`read_partial_clone`), and what a fetch brings is
copied into the checkout's object directory as files.

The caller passes an `env_factory(token)` context manager that builds the
environment of one git command; each step gets an environment of its own.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from clagentic_loadout.merge.pre_check_env import without_git_location
from clagentic_loadout.push.destination_guard import (
    CATEGORY_OFF_HOST,
    CATEGORY_UNSUPPORTED_TRANSPORT,
    DestinationDeniedError,
    check_fetch_destination,
)
from clagentic_loadout.push.git_hermeticity import (
    NO_EXECUTION_CONFIG,
    RepoLocalConfigHazardError,
    check_git_version,
)
from clagentic_loadout.push.git_login import with_empty_password
from clagentic_loadout.push.push_redaction import redact_push_secrets, redact_remote_locations
from clagentic_loadout.transport.provider_config import load_user_config_section

CONFIG_SECTION = "fixed_git_env"
KEY_ENABLED = "enabled"
KEY_PROXY = "proxy"
KEY_CA_FILE = "ca_file"
CONFIG_SECRET_KEYS = (
    {
        "section": CONFIG_SECTION,
        "reason": "a proxy URL can carry a user name and password",
        "paths": (KEY_PROXY,),
    },
)

ENABLE_ENV_VAR = "CLAGENTIC_LOADOUT_FIXED_GIT_ENV"
_ON = ("1", "true", "yes", "on")
_OFF = ("0", "false", "no", "off")

#: The hook runner hands its alias to git through GIT_CONFIG_GLOBAL, which git
#: reads from this version on.
_MIN_GIT_VERSION = (2, 32)

#: From this version on git runs the hooks its config defines, beside the hook
#: file, and `git hook run` runs the set a push would.
_GIT_RUNS_CONFIG_HOOKS = (2, 54)

_TURN_OFF = (
    f"This step sent nothing. To use the other path, set {CONFIG_SECTION}.{KEY_ENABLED} to false "
    f"in the user-level config, or {ENABLE_ENV_VAR}=0."
)

#: Everything the private repository is configured with besides what git's own
#: `init` writes. Global and system config are redirected away by the caller's
#: environment, so these lines are all a network command reads.
_PRIVATE_CONFIG = (
    ("core.hooksPath", os.devnull),
    ("core.fsmonitor", "false"),
    ("core.alternateRefsCommand", "true"),
    ("submodule.recurse", "false"),
    ("push.recurseSubmodules", "no"),
    ("fetch.recurseSubmodules", "false"),
    ("push.gpgSign", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("credential.helper", ""),
    ("uploadpack.allowAnySHA1InWant", "true"),
)

#: Keys of the checkout's config that name a proxy or a certificate setting.
_CHECKOUT_TRANSPORT_KEY_RE = re.compile(
    r"^(http\.(.*\.)?(proxy|sslcainfo|sslcapath|sslverify|sslcert|sslkey)|remote\..*\.proxy)\Z",
    re.IGNORECASE,
)
PARTIAL_CLONE_KEYS = r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$"
_HOOK_EVENT_KEYS = r"^hook\..*\.event$"
#: The start of a line of git's own trace, as GIT_TRACE=1 writes it.
TRACE_LINE = r"\d\d:\d\d:\d\d\.\d+ \S+\s+trace: "
#: The filters a partial clone can be served with.
_FILTER_RE = re.compile(
    r"blob:none|blob:limit=[0-9]+[kmg]?|tree:[0-9]+|object:type=(?:blob|tree|commit|tag)"
)
_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

EnvFactory = Callable[[str | None], contextlib.AbstractContextManager]


class FixedGitEnvRefusedError(RepoLocalConfigHazardError):
    """The setting is unusable, the checkout has a shape the private repository
    cannot serve, or a step could not be prepared. `cause` says which; *remedy*
    is added to the message for a refusal made before anything was sent."""

    def __init__(self, cause: str, remedy: str = "") -> None:
        super().__init__(f"{cause} {remedy}".rstrip())
        self.cause = cause


@dataclass(frozen=True)
class Settings:
    enabled: bool
    proxy: str | None = None
    ca_file: str | None = None


@dataclass(frozen=True)
class PartialClone:
    """What the private repository of a partial clone is configured with: a
    promisor remote *name* of its own at *url*. *by_name* fetches through that
    remote, so that git applies *object_filter* and marks the pack as promised,
    as it does for a fetch of a promisor remote."""

    url: str
    name: str
    object_filter: str | None
    by_name: bool


def load_settings(config_root: str | Path | None = None) -> Settings:
    """The user-level setting; the environment variable wins over the file. A
    value that is neither on nor off is refused rather than read as off."""
    section = load_user_config_section(CONFIG_SECTION, config_root=config_root)
    raw_env = os.environ.get(ENABLE_ENV_VAR, "").strip().lower()
    if raw_env:
        if raw_env not in _ON + _OFF:
            raise FixedGitEnvRefusedError(
                f"{ENABLE_ENV_VAR} must be one of {_ON + _OFF}, got {raw_env!r}. This step sent nothing."
            )
        enabled = raw_env in _ON
    else:
        enabled = section.get(KEY_ENABLED, False)
        if not isinstance(enabled, bool):
            raise FixedGitEnvRefusedError(
                f"{CONFIG_SECTION}.{KEY_ENABLED} in the user-level config must be true or "
                f"false, got {enabled!r}. This step sent nothing."
            )
    values = {}
    for key in (KEY_PROXY, KEY_CA_FILE):
        value = section.get(key)
        if enabled and value is not None and not (isinstance(value, str) and value):
            # The value is not echoed: a proxy URL can carry a password.
            raise FixedGitEnvRefusedError(
                f"{CONFIG_SECTION}.{key} in the user-level config must be a non-empty "
                f"string. {_TURN_OFF}"
            )
        values[key] = value
    proxy = values[KEY_PROXY]
    if enabled and proxy is not None and with_empty_password(proxy) is not None:
        # The value is not echoed.
        raise FixedGitEnvRefusedError(
            f"{CONFIG_SECTION}.{KEY_PROXY} in the user-level config has a user name but no "
            f"password; git cannot ask for one here. Write both, or neither. {_TURN_OFF}"
        )
    ca_file = values[KEY_CA_FILE]
    if enabled and ca_file is not None:
        values[KEY_CA_FILE] = os.path.expanduser(ca_file)
        # A relative path would be read from the working directory.
        if not os.path.isabs(values[KEY_CA_FILE]):
            raise FixedGitEnvRefusedError(
                f"{CONFIG_SECTION}.{KEY_CA_FILE} in the user-level config must be an "
                f"absolute path. {_TURN_OFF}"
            )
    return Settings(enabled=enabled, proxy=values[KEY_PROXY], ca_file=values[KEY_CA_FILE])


def require_supported_git(git_cwd: Path | None) -> None:
    resolved = check_git_version(git_cwd=git_cwd)
    if resolved[:2] < _MIN_GIT_VERSION:
        raise FixedGitEnvRefusedError(
            f"the fixed git environment needs git {'.'.join(map(str, _MIN_GIT_VERSION))} or "
            f"newer, this host has {'.'.join(map(str, resolved))}. {_TURN_OFF}"
        )


def without_proxy_secrets(
    result: subprocess.CompletedProcess, settings: Settings, *, mask_stdout: bool = True
) -> subprocess.CompletedProcess:
    """*result* with the user-level proxy address and its password masked in the
    streams git can quote them in. *mask_stdout* False leaves a stdout that
    holds ids and ref names only, which a short password could be part of."""
    proxy = settings.proxy
    if not proxy:
        return result
    user, colon, password = proxy.split("://", 1)[-1].rpartition("@")[0].partition(":")
    secrets = [proxy]
    if colon and password:
        secrets += [password, urllib.parse.unquote(password)]
        # git reads an unescaped delimiter as the end of the address and quotes
        # what came before it.
        head = re.split(r"[/?#]", password, maxsplit=1)[0]
        if head != password:
            # Each side of what git quotes can be as written or percent-decoded.
            secrets += [
                f"{name}:{part}"
                for name in (user, urllib.parse.unquote(user))
                for part in (head, urllib.parse.unquote(head))
            ]

    def mask(text: str) -> str:
        return redact_push_secrets(
            redact_remote_locations(text, (proxy,)), known_secrets=tuple(secrets)
        )

    stdout = mask(result.stdout) if mask_stdout else result.stdout
    return subprocess.CompletedProcess(result.args, result.returncode, stdout, mask(result.stderr))


def announce(action: str, *, private: bool) -> None:
    """Say on stderr which path a network git operation took."""
    if private:
        path = "from a private repository with a fixed hook and config environment"
    else:
        path = "as without the fixed git environment (local destination)"
    print(f"git: {action} runs {path}", file=sys.stderr)


def _git(args: list[str], *, env: dict, cwd: Path | str | None, stdin: str | None = None):
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        errors="replace",
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        input=stdin,
    )


def split_trace(text: str) -> tuple[str, str]:
    """(git's trace lines, every other line) of *text*."""
    trace: list[str] = []
    other: list[str] = []
    for line in text.splitlines(keepends=True):
        (trace if re.match(TRACE_LINE, line) else other).append(line)
    return "".join(trace), "".join(other)


def _git_bytes(args: list[str], *, env: dict, cwd: Path | str | None, stdin: bytes | None = None):
    """As `_git`, for a listing: text mode would turn a carriage return in a key
    or name into a line end and replace bytes that are not UTF-8."""
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        input=stdin,
    )


def _listing(args: list[str], *, env: dict, cwd: Path | str | None, what: str) -> list[str]:
    """The entries of a NUL-terminated git listing; [] when git finds none."""
    result = _git_bytes(args, env=env, cwd=cwd)
    # 1: nothing matched.
    if result.returncode not in (0, 1):
        raise FixedGitEnvRefusedError(f"{what} failed (exit {result.returncode}).", _TURN_OFF)
    return [entry for entry in os.fsdecode(result.stdout).split("\0") if entry]


def _require(result: subprocess.CompletedProcess, what: str) -> str:
    if result.returncode != 0:
        # git's own text is withheld: it can quote a remote location.
        raise FixedGitEnvRefusedError(f"{what} failed (exit {result.returncode}).", _TURN_OFF)
    return result.stdout.strip()


def _own_env(env: dict) -> dict:
    """*env* without anything that would point git elsewhere or add config."""
    return without_git_location(env)


def _tracking_ref(refspecs: list[str], ref: str) -> str | None:
    """The tracking ref a push records for *ref* under a remote's fetch
    refspecs, or None. As in git, a negative refspec (no destination) does not
    take a pushed ref out."""
    for spec in refspecs:
        src, _, dst = spec.lstrip("+").partition(":")
        if not dst:
            continue
        head, star, tail = src.partition("*")
        if star:
            if ref.startswith(head) and ref.endswith(tail) and len(ref) >= len(head) + len(tail):
                return dst.replace("*", ref[len(head) : len(ref) - len(tail)], 1)
        elif src == ref:
            return dst
    return None


def ls_remote_arguments(remote: str, ref: str | None) -> list[str]:
    """The `ls-remote` that reads branch *ref* of *remote*, or with None every
    ref and what HEAD names."""
    if ref is None:
        return ["ls-remote", "--symref", "--", remote]
    return ["ls-remote", "--exit-code", "--", remote, f"refs/heads/{ref}"]


class PrivateRepository:
    """One private bare repository. Built by `open_private_repository`;
    unusable after it closes."""

    def __init__(
        self, path: Path, env_factory: EnvFactory, partial: PartialClone | None = None
    ) -> None:
        self.path = path
        self._env_factory = env_factory
        self.partial = partial

    # -- network commands: each runs in the environment made for it ------------

    def _network(self, env: dict, args: list[str]) -> subprocess.CompletedProcess:
        return _git(
            [f"--git-dir={self.path}", "-c", "credential.helper=", *args],
            env=_own_env(env),
            cwd=self.path,
        )

    def ls_remote(self, env: dict, url: str, ref: str | None) -> subprocess.CompletedProcess:
        return self._network(env, ls_remote_arguments(url, ref))

    def fetch(self, env: dict, url: str, source: str) -> subprocess.CompletedProcess:
        if _OBJECT_ID_RE.fullmatch(source):
            refspec = source
        else:
            dest = source if source.startswith("refs/") else f"refs/heads/{source}"
            refspec = f"+{source}:{dest}"
        if self.partial is not None and self.partial.by_name:
            url = self.partial.name
        return self._network(
            env, ["fetch", "--no-tags", "--no-recurse-submodules", "--", url, refspec]
        )

    def push(
        self, env: dict, url: str, branch: str, *, dry_run: bool, verbose: bool
    ) -> subprocess.CompletedProcess:
        ref = f"refs/heads/{branch}"
        flags = [flag for flag, wanted in (("--dry-run", dry_run), ("-v", verbose)) if wanted]
        return self._network(env, ["push", *flags, "--", url, f"{ref}:{ref}"])

    def set_branch(self, branch: str, oid: str) -> None:
        """Name the commit being pushed inside the private repository."""
        with self._env_factory(None) as env:
            _require(
                _git(
                    [f"--git-dir={self.path}", "update-ref", f"refs/heads/{branch}", oid],
                    env=_own_env(env),
                    cwd=self.path,
                ),
                "naming the commit to push",
            )


class Checkout:
    """The steps that run on the checkout itself."""

    def __init__(
        self, git_cwd: Path | None, env_factory: EnvFactory, *, temp_parent: str | None = None
    ) -> None:
        self._git_cwd = git_cwd
        self._env_factory = env_factory
        self._temp_parent = temp_parent
        self._hooks_off: tuple[str, ...] | None = None

    def _run(
        self, args: list[str], *, stdin: str | None = None, transports: str = ""
    ) -> subprocess.CompletedProcess:
        """One step on the checkout. git uses only the *transports* named in
        GIT_ALLOW_PROTOCOL, which outranks every `protocol.*` setting of a
        config; empty, so a step reaches no server, not even to fetch an object
        a partial clone lacks."""
        options = [*NO_EXECUTION_CONFIG, *self.config_hooks_off()]
        with self._env_factory(None) as env:
            env = {**env, "GIT_ALLOW_PROTOCOL": transports}
            return _git([*options, *args], env=env, cwd=self._git_cwd, stdin=stdin)

    def _git_runs_config_hooks(self) -> bool:
        return check_git_version(git_cwd=self._git_cwd)[:2] >= _GIT_RUNS_CONFIG_HOOKS

    def config_hooks_off(self) -> tuple[str, ...]:
        """The git options that switch off, by name, every hook the checkout's
        config defines; () with a git that runs none. A name `-c` cannot carry
        is refused."""
        if self._hooks_off is None:
            names = []
            if self._git_runs_config_hooks():
                with self._env_factory(None) as env:
                    keys = _listing(
                        ["config", "-z", "--name-only", "--get-regexp", _HOOK_EVENT_KEYS],
                        env=env,
                        cwd=self._git_cwd,
                        what="listing the hooks of the checkout's config",
                    )
                names = sorted({key.removeprefix("hook.").removesuffix(".event") for key in keys})
            # git splits a `-c` argument at its first equals sign.
            if any("=" in name for name in names):
                raise FixedGitEnvRefusedError(
                    "a hook in this checkout's config has a name with an equals sign, which "
                    "cannot be switched off for one git command. Rename that hook.",
                    _TURN_OFF,
                )
            self._hooks_off = tuple(
                part for name in names for part in ("-c", f"hook.{name}.enabled=false")
            )
        return self._hooks_off

    def note_transport_settings(self) -> None:
        with self._env_factory(None) as env:
            _note_checkout_transport_settings(self._git_cwd, env)

    def branch_tip(self, branch: str) -> str | None:
        result = self._run(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"])
        return result.stdout.strip() if result.returncode == 0 else None

    def transfer(
        self, remote: str, source: str, private: Path, *, carry_objects: bool = False
    ) -> subprocess.CompletedProcess:
        """Bring what was fetched into *private* into the checkout, updating
        FETCH_HEAD and the tracking ref the way a fetch of *remote* would.
        *carry_objects* copies the fetched objects as files first: a partial
        clone's private repository cannot serve them to a fetch, which would
        then only update the refs."""
        if carry_objects:
            self._carry_objects(private / "objects")
        alias = f"loadout-{uuid.uuid4().hex}"
        config = ["-c", "gc.auto=0", "-c", "maintenance.auto=false"]
        config += ["-c", f"remote.{alias}.url={private}"]
        for spec in self._fetch_refspecs(remote):
            config += ["-c", f"remote.{alias}.fetch={spec}"]
        return self._run(
            [*config, "fetch", "--no-recurse-submodules", "--", alias, source], transports="file"
        )

    def _carry_objects(self, source: Path) -> None:
        """Copy the packs and loose objects in *source* into the checkout."""
        with self._env_factory(None) as env:
            target = _common_git_dir(self._git_cwd, env) / "objects"
        found = [*source.glob("pack/pack-*"), *source.glob("[0-9a-f][0-9a-f]/*")]
        try:
            # An index is what makes its pack visible, so it goes in last.
            for path in sorted(found, key=lambda p: p.suffix == ".idx"):
                place = target / path.relative_to(source)
                if path.suffix == ".keep" or place.exists():
                    continue
                place.parent.mkdir(parents=True, exist_ok=True)
                draft = place.with_name(f"tmp_loadout_{uuid.uuid4().hex}")
                shutil.copy2(path, draft)
                os.replace(draft, place)
        except OSError as exc:
            raise FixedGitEnvRefusedError(
                f"writing the fetched objects into the checkout failed ({type(exc).__name__})."
            ) from exc

    def _fetch_refspecs(self, remote: str) -> list[str]:
        # A git config key, passed as one argument.
        key = ".".join(("remote", remote, "fetch"))
        result = self._run(["config", "--get-all", key])
        return result.stdout.splitlines() if result.returncode == 0 else []

    def record_pushed(self, remote: str, branch: str, oid: str) -> bool:
        """What `push --set-upstream` records in the checkout after a success.
        False, after a warning, when it could not be recorded."""
        try:
            tracking = _tracking_ref(self._fetch_refspecs(remote), f"refs/heads/{branch}")
            results = []
            if tracking is not None:
                results.append(
                    self._run(["update-ref", "-m", "update by push", "--end-of-options", tracking, oid])
                )
            results.append(self._run(["config", f"branch.{branch}.remote", remote]))
            results.append(self._run(["config", f"branch.{branch}.merge", f"refs/heads/{branch}"]))
            recorded = all(r.returncode == 0 for r in results)
        except (OSError, FixedGitEnvRefusedError):
            # The push has already succeeded, so this is not its failure.
            recorded = False
        if not recorded:
            print(
                f"git: WARNING -- the push of {branch!r} succeeded but its tracking ref or "
                f"upstream could not be recorded in the checkout",
                file=sys.stderr,
            )
        return recorded

    # -- the repository's own pre-push hooks ------------------------------------

    def run_pre_push_hook(
        self, remote: str, url: str, branch: str, oid: str, remote_oid: str | None
    ) -> subprocess.CompletedProcess | None:
        """Run the checkout's pre-push hooks with what `git push` would give
        them, or None when there is nothing to run."""
        ran = self._run_pre_push_hooks(remote, url, branch, oid, remote_oid)
        # A hook can have changed the config: its hooks are read anew.
        self._hooks_off = None
        return ran

    def _run_pre_push_hooks(
        self, remote: str, url: str, branch: str, oid: str, remote_oid: str | None
    ) -> subprocess.CompletedProcess | None:
        if self._git_runs_config_hooks():
            if not self.has_pre_push_hook():
                return None
            return self._run_hooks_with_git(remote, url, self._hook_input(branch, oid, remote_oid))
        hook = self._hook_file()
        if hook is None:
            return None
        stdin = self._hook_input(branch, oid, remote_oid)
        alias = f"loadout-hook-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory(prefix="loadout_hook_", dir=self._temp_parent) as temp:
            config_file = Path(temp) / "config"
            # A git alias, so git itself sets the hook's working directory and
            # GIT_* environment, as it does for a push. The alias comes from a
            # global config file of its own and puts that setting back before
            # the hook starts.
            with self._env_factory(None) as env:
                _require(
                    _git(
                        [
                            "config",
                            "--file",
                            str(config_file),
                            f"alias.{alias}",
                            f"!GIT_CONFIG_GLOBAL={os.devnull}; export GIT_CONFIG_GLOBAL; exec",
                        ],
                        env=env,
                        cwd=temp,
                    ),
                    "preparing the pre-push hook run",
                )
                return _git(
                    ["-c", "credential.helper=", alias, str(hook), remote, url],
                    env={**env, "GIT_CONFIG_GLOBAL": str(config_file)},
                    cwd=self._git_cwd,
                    stdin=stdin,
                )

    def _run_hooks_with_git(
        self, remote: str, url: str, stdin: str
    ) -> subprocess.CompletedProcess:
        """`git hook run`: the hooks of the config, then the file. git sends what
        they print to stderr; it is returned as stdout, which is never part of a
        transcript of git's own lines. git's trace lines stay on stderr."""
        with tempfile.TemporaryDirectory(prefix="loadout_hook_", dir=self._temp_parent) as temp:
            lines = Path(temp) / "stdin"
            lines.write_bytes(os.fsencode(stdin))
            with self._env_factory(None) as env:
                ran = _git(
                    [
                        "-c", "credential.helper=", "hook", "run", "--ignore-missing",
                        f"--to-stdin={lines}", "pre-push", "--", remote, url,
                    ],
                    env=env,
                    cwd=self._git_cwd,
                    stdin="",
                )
        trace, printed = split_trace(ran.stderr)
        return subprocess.CompletedProcess(ran.args, ran.returncode, ran.stdout + printed, trace)

    def has_pre_push_hook(self) -> bool:
        """True when git runs a pre-push hook for this checkout."""
        if not self._git_runs_config_hooks():
            return self._hook_file() is not None
        # Without NO_EXECUTION_CONFIG: it would take the hook file out of the list.
        with self._env_factory(None) as env:
            listed = _git_bytes(["hook", "list", "-z", "pre-push"], env=env, cwd=self._git_cwd)
        # 1: none. Another failure of the listing counts as a hook: asked before
        # the hooks run, git then says what is wrong; asked after a push failed, it
        # is not raised over that failure.
        if listed.returncode not in (0, 1):
            return True
        entries = os.fsdecode(listed.stdout).split("\0")
        return any(e and not e.startswith(("disabled\t", "event-disabled\t")) for e in entries)

    def _hook_file(self) -> Path | None:
        """The pre-push hook file git runs for this checkout, or None."""
        top = self._run(["rev-parse", "--show-toplevel"])
        root = Path(top.stdout.strip()) if top.returncode == 0 else Path(self._git_cwd or ".")
        # Without NO_EXECUTION_CONFIG: the question is where the hooks really are.
        with self._env_factory(None) as env:
            located = _git(["rev-parse", "--git-path", "hooks/pre-push"], env=env, cwd=root)
        hook = (root / _require(located, "locating the pre-push hook")).absolute()
        return hook if hook.is_file() and os.access(hook, os.X_OK) else None

    def _hook_input(self, branch: str, oid: str, remote_oid: str | None) -> str:
        """The ref line git writes to a pre-push hook. git writes none for a ref
        that is already up to date or is not a fast-forward."""
        if remote_oid == oid:
            return ""
        if remote_oid is not None:
            known = self._run(["cat-file", "-e", f"{remote_oid}^{{commit}}"])
            if known.returncode == 0:
                ancestor = self._run(["merge-base", "--is-ancestor", remote_oid, oid])
                if ancestor.returncode != 0:
                    return ""
        ref = f"refs/heads/{branch}"
        return f"{ref} {oid} {ref} {remote_oid or '0' * len(oid)}\n"


def _note_checkout_transport_settings(git_cwd: Path | None, env: dict) -> None:
    listed = _listing(
        ["config", "-z", "--list", "--name-only"],
        env=env,
        cwd=git_cwd,
        what="listing the checkout's config",
    )
    if any(_CHECKOUT_TRANSPORT_KEY_RE.match(key) for key in listed):
        print(
            "git: note -- the checkout's config has proxy or certificate settings; they are "
            f"not used on this path (set {CONFIG_SECTION}.{KEY_PROXY} or "
            f"{CONFIG_SECTION}.{KEY_CA_FILE} in the user-level config)",
            file=sys.stderr,
        )


def _common_git_dir(git_cwd: Path | None, env: dict) -> Path:
    result = _git(["rev-parse", "--git-common-dir"], env=env, cwd=git_cwd)
    return (Path(git_cwd or ".") / _require(result, "locating the checkout's git directory")).resolve()


def _refused_partial_clone(cause: str) -> FixedGitEnvRefusedError:
    return FixedGitEnvRefusedError(f"this checkout is a partial clone {cause}", _TURN_OFF)


def _promisor_remotes(entries: list[str]) -> tuple[set[str], dict[str, str]]:
    """(the promisor remotes, their filters) in a `config -z` listing of
    PARTIAL_CLONE_KEYS."""
    names: set[str] = set()
    filters: dict[str, str] = {}
    for entry in entries:
        key, newline, value = entry.partition("\n")
        if key == "extensions.partialclone":
            names.add(value)
            continue
        name, _, variable = key.removeprefix("remote.").rpartition(".")
        if variable == "partialclonefilter":
            filters[name] = value
            names.add(name)
        # A key with no value reads as true.
        elif not newline or value.lower() not in ("", "false", "no", "off", "0"):
            names.add(name)
    return names, filters


def read_partial_clone(
    git_cwd: Path | None,
    env_factory: EnvFactory,
    remote: str,
    fetch_urls: tuple[str, ...],
    *,
    temp_parent: str | None = None,
) -> PartialClone | None:
    """What a private repository needs to serve the checkout as a partial clone,
    or None when it is not one. *fetch_urls* are the approved fetch addresses of
    *remote*. Raises FixedGitEnvRefusedError, naming the cause and no value from
    the config, when a promisor remote, address or filter cannot be used."""
    with env_factory(None) as env:
        entries = _listing(
            ["config", "-z", "--get-regexp", PARTIAL_CLONE_KEYS],
            env=env,
            cwd=git_cwd,
            what="listing the partial clone settings",
        )
        common = _common_git_dir(git_cwd, env)
    names, filters = _promisor_remotes(entries)
    promised = any((common / "objects" / "pack").glob("*.promisor"))
    if not names and not promised:
        return None
    url = fetch_urls[0]
    if not url.lower().startswith(("http://", "https://")):
        raise _refused_partial_clone(
            "and the fetch address of the remote is not an http(s) address, so there is "
            "nowhere to fetch its missing objects from. Give the remote an http(s) fetch "
            "address on the approved host."
        )
    if promised and not filters:
        raise _refused_partial_clone(
            "with promisor packs and no filter in its config. Set "
            "remote.<name>.partialclonefilter for its promisor remote."
        )
    if not all(_FILTER_RE.fullmatch(value) for value in filters.values()):
        raise _refused_partial_clone(
            "with a filter that is not served here. Served are blob:none, blob:limit=<size>, "
            "tree:<depth> and object:type=<type>."
        )
    # The remote itself is approved already.
    for name in sorted(names - {remote}):
        try:
            check_fetch_destination(name, anchor_url=url, git_cwd=git_cwd, temp_parent=temp_parent)
        except DestinationDeniedError as exc:
            cause = {
                CATEGORY_OFF_HOST: "is on another host than the approved address",
                CATEGORY_UNSUPPORTED_TRANSPORT: "uses a helper or a transport that is not allowed",
            }.get(exc.category, "is not a configured remote with a usable address")
            raise _refused_partial_clone(
                f"with a promisor remote that {cause}. Point it at the approved host over "
                f"http(s), or take its promisor setting out."
            ) from exc
    return PartialClone(
        url=url,
        name=f"loadout-{uuid.uuid4().hex}",
        object_filter=filters.get(remote),
        by_name=remote in names,
    )


def _quoted(value: str) -> str:
    """*value* as a quoted git config value. Inside the quotes git keeps blanks,
    `#` and `;` as they are."""
    for plain, escaped in (("\\", "\\\\"), ('"', '\\"'), ("\n", "\\n"), ("\t", "\\t")):
        value = value.replace(plain, escaped)
    return f'"{value}"'


def _write_config(path: Path, wanted: list[tuple[str, str]], env: dict) -> None:
    """Add *wanted* to the config `init` wrote, in an owner-only file. A file,
    because a value of the user-level setting is not for a command line."""
    config = path / "config"
    entries = []
    for key, value in wanted:
        section, _, name = key.partition(".")
        subsection, dot, variable = name.rpartition(".")
        if dot:
            section = f"{section} {_quoted(subsection)}"
        entries.append(f"[{section}]\n\t{variable} = {_quoted(value)}\n")
    draft = path / "config.new"
    handle = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(config.read_text(encoding="utf-8") + "".join(entries))
    os.replace(draft, config)

    listed = _git(["config", "--file", str(config), "--list", "-z"], env=env, cwd=path)
    read = dict(entry.partition("\n")[::2] for entry in listed.stdout.split("\0") if entry)
    for key, value in wanted:
        if listed.returncode != 0 or read.get(key.lower()) != value:
            # The key only: a value can carry a password.
            raise FixedGitEnvRefusedError(
                f"configuring the private repository ({key}) failed.", _TURN_OFF
            )


def _build(
    path: Path,
    git_cwd: Path | None,
    settings: Settings,
    env: dict,
    temp: Path,
    *,
    partial: PartialClone | None,
) -> None:
    common = _common_git_dir(git_cwd, env)
    object_format = _git(["config", "--get", "extensions.objectformat"], env=env, cwd=git_cwd)
    own = _own_env(env)
    template = temp / "template"
    template.mkdir()
    init = ["init", "--bare", "--quiet", f"--template={template}"]
    if object_format.stdout.strip():
        init.append(f"--object-format={object_format.stdout.strip()}")
    _require(_git([*init, str(path)], env=own, cwd=temp), "creating the private repository")

    wanted = list(_PRIVATE_CONFIG)
    if settings.proxy:
        wanted.append(("http.proxy", settings.proxy))
    if settings.ca_file:
        wanted.append(("http.sslCAInfo", settings.ca_file))
    if partial is not None:
        wanted.append((f"remote.{partial.name}.url", partial.url))
        wanted.append((f"remote.{partial.name}.promisor", "true"))
        if partial.object_filter is not None:
            wanted.append((f"remote.{partial.name}.partialclonefilter", partial.object_filter))
    _write_config(path, wanted, own)

    (path / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (path / "objects" / "info" / "alternates").write_text(f"{common / 'objects'}\n", encoding="utf-8")
    if (common / "shallow").is_file():
        shutil.copyfile(common / "shallow", path / "shallow")

    # The checkout's ref tips, so a fetch asks only for what is missing.
    listed = _git_bytes(
        ["for-each-ref", "--format=create refs/borrowed/%(refname) %(objectname)"], env=env, cwd=git_cwd
    )
    if listed.returncode == 0 and listed.stdout:
        _git_bytes(
            [f"--git-dir={path}", "update-ref", "--stdin"], env=own, cwd=path, stdin=listed.stdout
        )


@contextlib.contextmanager
def open_private_repository(
    git_cwd: Path | None,
    settings: Settings,
    env_factory: EnvFactory,
    *,
    temp_parent: str | None = None,
    partial: PartialClone | None = None,
):
    """A PrivateRepository for one step, removed on exit. *partial* is what
    `read_partial_clone` found."""
    temp = Path(tempfile.mkdtemp(prefix="loadout_private_git_", dir=temp_parent))
    try:
        path = temp / "repo.git"
        with env_factory(None) as env:
            _build(path, git_cwd, settings, env, temp, partial=partial)
        yield PrivateRepository(path, env_factory, partial)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


__all__ = [
    "CONFIG_SECRET_KEYS",
    "CONFIG_SECTION",
    "Checkout",
    "ENABLE_ENV_VAR",
    "FixedGitEnvRefusedError",
    "PartialClone",
    "PrivateRepository",
    "Settings",
    "announce",
    "load_settings",
    "open_private_repository",
    "read_partial_clone",
    "require_supported_git",
    "without_proxy_secrets",
]
