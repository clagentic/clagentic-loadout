"""Every push path hands the reports the same base refs: the remote-tracking ref of
the base first, the bare base second. Driven through the verb, recording what the
verification step is given."""

from __future__ import annotations

import pytest

from clagentic_loadout.push import verb as push_verb
from tests._support.push_verb import repo_with_remote  # noqa: F401  (fixture reused)
from tests._support.stale_base import (
    drop_remote_tracking_base,
    make_local_base_stale,
    run_create,
    run_update_pr,
)

REMOTE_FIRST = ("refs/remotes/origin/main", "main")
FRESH_SYMBOL = {"lib/c.py": "def fresh():\n    pass\n"}


@pytest.fixture
def recorded_base_refs(monkeypatch):
    seen: list[tuple[str, ...]] = []
    real = push_verb._run_verification_outcome

    def record(*args, **kwargs):
        seen.append(tuple(kwargs["base_refs"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(push_verb, "_run_verification_outcome", record)
    return seen


@pytest.mark.parametrize("tracking", [True, False], ids=["remote-tracking-ref", "no-remote-tracking-ref"])
def test_the_update_and_create_paths_pass_the_same_base_refs(
    repo_with_remote, monkeypatch, capsys, recorded_base_refs, tracking
):
    repo, _remote = repo_with_remote
    make_local_base_stale(repo, {"lib/a.py": "def keep():\n    pass\n"}, FRESH_SYMBOL)
    if not tracking:
        drop_remote_tracking_base(repo)

    update_err = run_update_pr(repo, monkeypatch, capsys)
    create_err = run_create(repo, monkeypatch, capsys)

    # The remote-tracking ref is listed first even when it does not exist, so the
    # reports fall back to the bare base exactly as the create path does.
    assert recorded_base_refs == [REMOTE_FIRST, REMOTE_FIRST]
    fallback_line = "new public symbol with no caller and no test"
    assert (fallback_line in update_err) is (fallback_line in create_err) is (not tracking)
