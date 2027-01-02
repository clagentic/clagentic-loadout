"""A pip stand-in that copies the run's one real release instead of building the
same code again.

The installer under test runs whole: it makes a release directory, calls this as
that release's pip, then verifies, records and switches it as it always does. For
a source that holds the same package as the run's real install, the release is a
copy of that install with its paths made its own: a complete, working one, with
its interpreter, packages and scripts. For any other source (changed code or
metadata, an editable install) a real environment is built and the real pip
runs, so a copy never stands in for code it was not built from.

`_install_support.copying_builder` writes this file out as the pip of a release,
with ``TEMPLATE_INFO`` set in front of it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

#: What a release is made of. The installer's own record in a release root is not
#: among them: it writes that for each release itself.
_PARTS = ("bin", "include", "lib", "lib64", "pyvenv.cfg")


def fingerprint(source: Path) -> str:
    """A digest of what a build of *source* is made from: the package metadata and
    every file under src, without what a build in place leaves there."""
    digest = hashlib.sha256()
    files = [source / "pyproject.toml", *sorted((source / "src").rglob("*"))]
    for path in files:
        relative = path.relative_to(source)
        if any(part == "__pycache__" or part.endswith(".egg-info") for part in relative.parts):
            continue
        if path.is_file():
            digest.update(f"{relative}\0".encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _script_header(python: str) -> str:
    """The first lines pip writes on a console script of the interpreter *python*:
    a shebang, or a shell wrapper when the path is long or holds a space."""
    if " " not in python and len(python) + 3 <= 127:
        return f"#!{python}\n"
    quoted = f'"{python}"' if " " in python else python
    return f"#!/bin/sh\n'''exec' {quoted} \"$0\" \"$@\"\n' '''\n"


def _relocate(path: Path, old: str, new: str) -> None:
    text = path.read_bytes()
    if old.encode() not in text:
        return
    interpreter = re.escape(old) + r"/bin/(python[0-9.]*)"
    header = re.match(
        rf"""(?:#!{interpreter}\n|#!/bin/sh\n'''exec' "?{interpreter}"? "\$0" "\$@"\n' '''\n)""",
        text.decode(),
    )
    body = text.decode()
    if header:
        name = header.group(1) or header.group(2)
        body = _script_header(f"{new}/bin/{name}") + body[header.end() :]
    path.write_text(body.replace(old, new))


def copy_release(template: Path, release: Path) -> None:
    """Copy the release at *template* into *release* and make its paths its own.
    Files are copied, not linked: tests write into the releases they make."""
    for part in _PARTS:
        source, target = template / part, release / part
        if source.is_symlink():
            target.symlink_to(os.readlink(source))
        elif source.is_dir():
            shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
        elif source.is_file():
            shutil.copy2(source, target)
    for path in [*(release / "bin").iterdir(), release / "pyvenv.cfg"]:
        if path.is_file() and not path.is_symlink():
            _relocate(path, str(template), str(release))


def main(argv: list[str], template_info: str) -> None:
    release = Path(os.path.abspath(argv[0])).parent.parent
    info = json.loads(Path(template_info).read_text())
    source = Path(argv[-1])
    same = (
        argv[1] == "install"
        and "--editable" not in argv
        and (source / "pyproject.toml").is_file()
        and fingerprint(source) == info["fingerprint"]
    )
    if same:
        copy_release(Path(info["release"]), release)
        return
    shutil.rmtree(release)
    subprocess.run([sys.executable, "-m", "venv", str(release)], check=True)
    pip = str(release / "bin" / "pip")
    os.execv(pip, [pip, *argv[1:]])


if __name__ == "__main__":
    main(sys.argv, TEMPLATE_INFO)  # noqa: F821  (set by whoever writes this out)
