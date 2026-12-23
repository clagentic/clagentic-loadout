"""The tracking remote of a merge-verb fixture, served over HTTP."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
from pathlib import Path

import pytest

from clagentic_loadout.push import private_repo
from clagentic_loadout.transport import provider_config
from tests.test_push_guard_fetch_hermetic import _AuthenticatedGitServer, _http_backend_available

#: Where the base branch's fetch goes: a local path (the fixture as it is), or
#: the same repository over HTTP with the setting off or on.
_NEEDS_HTTP_BACKEND = pytest.mark.skipif(
    not _http_backend_available(), reason="git http-backend is not installed on this host"
)
TRACKING_REMOTES = [
    "local",
    pytest.param("served-setting-off", marks=_NEEDS_HTTP_BACKEND),
    pytest.param("served-setting-on", marks=_NEEDS_HTTP_BACKEND),
]


def _git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


@contextlib.contextmanager
def tracking_remote(tree: Path, kind: str, password: str, monkeypatch):
    """Yield (extra verb arguments, the commit the served branch advanced to).

    For "local" the fixture is left alone and both are empty. Otherwise the
    tracking remote's repository is served over HTTP, with one commit the tree
    does not have yet, and `origin` names the same address."""
    if kind == "local":
        yield {}, None
        return
    monkeypatch.setenv(private_repo.ENABLE_ENV_VAR, "1" if kind.endswith("-on") else "0")
    root = tree.parent / f"{tree.name}-served"
    bare = root / "some-owner" / "some-repo.git"
    shutil.copytree(_git(tree, "remote", "get-url", "mirror"), bare)
    later = root.parent / f"{tree.name}-later"
    _git(tree.parent, "clone", "-q", str(bare), str(later))
    _git(later, "-c", "user.email=a@example.com", "-c", "user.name=A", "commit", "-q",
         "--allow-empty", "-m", "feat: later")
    _git(later, "push", "-q", "origin", "main")
    with _AuthenticatedGitServer(root, password) as server:
        url = f"http://{server.authority}/some-owner/some-repo.git"
        # The server is the configured git host.
        config_root = provider_config.DEFAULT_USER_CONFIG_ROOT
        config_root.mkdir(parents=True, exist_ok=True)
        (config_root / "config.yaml").write_text(
            f"forgejo:\n  base_url: http://{server.authority}\n", encoding="utf-8"
        )
        for name in ("origin", "mirror"):
            _git(tree, "remote", "set-url", name, url)
        yield {"--git-host-base-url": f"http://{server.authority}"}, _git(later, "rev-parse", "HEAD")
