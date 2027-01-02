"""_install_check.py -- is this install complete?

A release is complete when every dependency the package declares is installed
and imports in the running interpreter, every ``clagentic_loadout`` module
imports, and the lazily imported schema validator in ``envelope`` resolves. A
console script's ``--help`` imports none of the lazy paths, so a release missing
``jsonschema`` passes a ``--help`` check and fails later, at the first schema
validation. ``scripts/install.sh`` runs this check on a release before it goes
live, and ``clagentic-loadout --check-install`` runs it against the installed
release on demand.

The declared dependency list is read from the installed distribution's own
metadata, never a copy of ``pyproject.toml``: a dependency added there is
checked with no change here.

Run it as ``python -I -m clagentic_loadout._install_check [--json]`` to check
the interpreter you name (``-I`` keeps the working directory and user site off
the import path).

:func:`help_scripts` is the installer's other check of a release: every console
script answers ``--help``. It is called with ``python -c`` rather than ``-I -m``
so that the scripts see the same environment as when they are started by hand.
"""

from __future__ import annotations

import importlib
import importlib.metadata as metadata
import json
import os
import pkgutil
import re
import runpy
import subprocess
import sys
from dataclasses import asdict, dataclass, field

PACKAGE = "clagentic_loadout"

#: Exit code of the read-only check when the install is incomplete. Outside the
#: 0-27 range the verbs own; 64 is the umbrella's usage error.
EXIT_INSTALL_INCOMPLETE = 65

#: The last output of :func:`help_scripts` when every script answered. The
#: installer reads anything else as "not established" and starts them one by one.
SCRIPTS_ANSWERED = "all-scripts-answered-help"

_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


@dataclass
class DependencyStatus:
    requirement: str
    distribution: str
    installed_version: str | None
    modules: list[str]
    ok: bool
    errors: list[str] = field(default_factory=list)


@dataclass
class InstallCheck:
    package: str
    dependencies: list[DependencyStatus]
    modules_checked: int
    failures: list[str]

    @property
    def ok(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "package": self.package,
            "dependencies": [asdict(dep) for dep in self.dependencies],
            "modules_checked": self.modules_checked,
            "failures": self.failures,
        }


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _applies(marker: str) -> bool:
    """Whether a requirement's environment marker holds here. Without
    ``packaging`` a marker cannot be evaluated: an ``extra`` marker is skipped
    (an extra is never required) and any other marker counts as applying, so an
    unevaluated marker can only over-report, never hide a missing dependency."""
    marker = marker.strip()
    if not marker:
        return True
    try:
        from packaging.markers import Marker
    except ImportError:
        return "extra" not in marker
    return Marker(marker).evaluate({"extra": ""})


def declared_requirements(package: str = PACKAGE) -> list[tuple[str, str]]:
    """(requirement text, distribution name) for every requirement the package
    declares that applies in this interpreter."""
    found: list[tuple[str, str]] = []
    for text in metadata.requires(_distribution_name(package)) or []:
        requirement, _, marker = text.partition(";")
        if not _applies(marker):
            continue
        match = _NAME.match(requirement)
        if match:
            found.append((text.strip(), match.group(1)))
    return found


def _distribution_name(package: str) -> str:
    for dist_name in metadata.packages_distributions().get(package, []):
        return dist_name
    return package


def _import_names(dist_name: str) -> list[str]:
    wanted = _normalize(dist_name)
    names = sorted(
        top
        for top, dists in metadata.packages_distributions().items()
        if wanted in {_normalize(d) for d in dists}
    )
    return names or [dist_name.replace("-", "_")]


def _import_error(name: str) -> str | None:
    try:
        importlib.import_module(name)
    except Exception as exc:  # any import-time failure is the finding
        return f"import {name}: {type(exc).__name__}: {exc}"
    return None


def _check_dependency(requirement: str, dist_name: str) -> DependencyStatus:
    try:
        version = metadata.version(dist_name)
    except metadata.PackageNotFoundError:
        return DependencyStatus(
            requirement, dist_name, None, [], False,
            [f"distribution {dist_name} is not installed"],
        )
    modules = _import_names(dist_name)
    errors = [err for err in (_import_error(m) for m in modules) if err]
    return DependencyStatus(requirement, dist_name, version, modules, not errors, errors)


def _own_modules(package: str) -> tuple[list[str], list[str]]:
    """(module names, walk errors) of the package and every submodule."""
    root = importlib.import_module(package)
    walk_errors: list[str] = []

    def _on_error(name: str) -> None:
        # walk_packages imports each subpackage to descend into it and reports a
        # failure of any exception type here. The subpackage is still yielded,
        # so check_install's per-module import records the failure; only its
        # children are skipped.
        del name

    names = [package]
    try:
        for info in pkgutil.walk_packages(root.__path__, prefix=f"{package}.", onerror=_on_error):
            names.append(info.name)
    except Exception as exc:  # an unreadable package directory ends the walk, not the check
        walk_errors.append(f"walk {package}: {type(exc).__name__}: {exc}")
    return names, walk_errors


def check_install(package: str = PACKAGE, validator_probe: bool = True) -> InstallCheck:
    """Run every check and return the structured result; never raises for a
    broken install, since the broken parts are what it reports.

    *validator_probe* resolves the lazily imported schema validator in the
    package's ``envelope`` module; a package without one passes False."""
    failures: list[str] = []
    try:
        requirements = declared_requirements(package)
    except metadata.PackageNotFoundError:
        requirements = []
        failures.append(f"no installed distribution metadata for {package}")
    dependencies = [_check_dependency(req, name) for req, name in requirements]
    for dep in dependencies:
        failures.extend(f"{dep.distribution}: {err}" for err in dep.errors)

    try:
        module_names, walk_errors = _own_modules(package)
    except Exception as exc:  # the package's own import failed, of any exception type
        module_names, walk_errors = [], [f"import {package}: {type(exc).__name__}: {exc}"]
    failures.extend(walk_errors)
    for name in module_names:
        err = _import_error(name)
        if err:
            failures.append(err)

    if validator_probe:
        try:
            importlib.import_module(f"{package}.envelope")._get_validator_classes()
        except Exception as exc:
            failures.append(
                f"{package}.envelope._get_validator_classes: {type(exc).__name__}: {exc}"
            )

    return InstallCheck(package, dependencies, len(module_names), failures)


def _load_package(package: str) -> bool:
    """Import every module of *package*, for the forks to share. False when one
    fails to import, so that the script that needs it is then started as its own
    process and refused under its own name.

    A script run in a fork finds the modules already imported, so an import cycle
    that fails only when a script's module is the first one imported is not seen
    here; the test suite starts every console script as its own process."""
    try:
        names, walk_errors = _own_modules(package)
    except Exception:  # the caller then starts the scripts one by one, which reports it
        return False
    return not walk_errors and not any(_import_error(name) for name in names)


def _names_this_interpreter(script: str) -> bool:
    with open(script, "rb") as handle:
        first = handle.readline()
    return first.rstrip(b"\n") == b"#!" + os.fsencode(sys.executable)


def _answers_help(script: str) -> bool:
    """Whether ``script --help`` ends with 0. A script naming this interpreter
    runs in a fork of this process; any other is started as its own process."""
    if not _names_this_interpreter(script):
        done = subprocess.run(
            [script, "--help"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return done.returncode == 0
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        sys.argv = [script, "--help"]
        sys.path[0] = os.path.dirname(script)
        runpy.run_path(script, run_name="__main__")
        # Nothing on the way out catches this or what the script raises, so the
        # child ends as the interpreter ends a script of its own.
        sys.exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


def help_scripts(scripts: list[str], package: str = PACKAGE) -> int:
    """Run each of *scripts* with ``--help``, loading the package they share once.
    Returns 0 and prints :data:`SCRIPTS_ANSWERED` when every one ended with 0,
    else 1 without saying which: the installer finds and names it by starting the
    scripts one by one."""
    if not (hasattr(os, "fork") and _load_package(package)):
        return 1
    if not all(_answers_help(script) for script in scripts):
        return 1
    print(SCRIPTS_ANSWERED)
    return 0


def render(result: InstallCheck, as_json: bool) -> str:
    if as_json:
        return json.dumps(result.to_dict(), indent=2)
    lines = [f"{'ok' if result.ok else 'INCOMPLETE'}: {result.package}"]
    for dep in result.dependencies:
        state = "ok" if dep.ok else "FAILED"
        version = dep.installed_version or "not installed"
        lines.append(f"  {dep.distribution} {version} ({', '.join(dep.modules) or '-'}): {state}")
    lines.append(f"  modules imported: {result.modules_checked}")
    lines.extend(f"  failure: {failure}" for failure in result.failures)
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Entry for ``--check-install`` and ``python -m``: exit 0 when complete,
    EXIT_INSTALL_INCOMPLETE otherwise. A usage error is the umbrella's 64."""
    flags = set(argv)
    if flags - {"--json"}:
        print(
            f"clagentic-loadout --check-install: unexpected argument(s) "
            f"{sorted(flags - {'--json'})}; the only option is --json.",
            file=sys.stderr,
        )
        return 64
    result = check_install()
    print(render(result, "--json" in flags))
    return 0 if result.ok else EXIT_INSTALL_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
