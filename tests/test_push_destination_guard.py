"""push.destination_guard: which git destinations may receive the minted token."""

from __future__ import annotations

import pytest

from clagentic_loadout.push import destination_guard
from clagentic_loadout.push.destination_guard import (
    CATEGORY_MIXED_TRANSPORT,
    CATEGORY_NOT_CONFIGURED,
    CATEGORY_OFF_HOST,
    CATEGORY_UNRESOLVED,
    CATEGORY_UNSUPPORTED_TRANSPORT,
    DestinationDeniedError,
    check_push_destination,
    destinations_are_local,
)
from tests._gate_repo import git, seed_base_commit

ANCHOR = "https://git-host.example.com:3000"
GITHUB_ANCHOR = "https://github.com"


@pytest.fixture
def tree(tmp_path):
    path = tmp_path / "tree"
    seed_base_commit(path)
    return path


def _remote(tree, url, *, push_urls=(), name="origin"):
    git(tree, "remote", "add", name, url)
    for push_url in push_urls:
        git(tree, "config", "--add", f"remote.{name}.pushurl", push_url)


@pytest.mark.parametrize(
    ("url", "anchor"),
    [
        ("https://git-host.example.com:3000/o/r.git", ANCHOR),
        ("https://GIT-HOST.example.com:3000/o/r", ANCHOR),
        ("https://user@git-host.example.com:3000/o/r.git", ANCHOR),
        ("https://github.com/o/r.git", GITHUB_ANCHOR),
        ("https://github.com:443/o/r.git", GITHUB_ANCHOR),
        ("file:///srv/git/r.git", ANCHOR),
        ("/srv/git/r.git", ANCHOR),
        ("../sibling/r.git", ANCHOR),
        ("relative/dir/with:colon", ANCHOR),
    ],
)
def test_destinations_that_may_receive_the_token(tree, url, anchor):
    _remote(tree, url)

    check_push_destination("origin", anchor_url=anchor, git_cwd=tree)


@pytest.mark.parametrize(
    ("url", "category"),
    [
        ("https://other.example.com:3000/o/r.git", CATEGORY_OFF_HOST),
        ("https://git-host.example.com/o/r.git", CATEGORY_OFF_HOST),
        ("https://git-host.example.com:3001/o/r.git", CATEGORY_OFF_HOST),
        ("http://git-host.example.com@127.0.0.1:3000/o/r.git", CATEGORY_OFF_HOST),
        ("http://127.0.0.1:1/o/r.git", CATEGORY_OFF_HOST),
        ("http://git-host.example.com:3000/o/r.git", CATEGORY_OFF_HOST),
        ("https://git-host.example.com:3000\\@127.0.0.1/o/r.git", CATEGORY_UNRESOLVED),
        ("ssh://git@git-host.example.com:3000/o/r.git", CATEGORY_UNSUPPORTED_TRANSPORT),
        ("git://git-host.example.com/o/r.git", CATEGORY_UNSUPPORTED_TRANSPORT),
        ("ftp://git-host.example.com/o/r.git", CATEGORY_UNSUPPORTED_TRANSPORT),
        ("ext::sh -c true", CATEGORY_UNSUPPORTED_TRANSPORT),
        ("http::https://git-host.example.com:3000/o/r.git", CATEGORY_UNSUPPORTED_TRANSPORT),
        ("git@git-host.example.com:o/r.git", CATEGORY_UNSUPPORTED_TRANSPORT),
        ("git-host.example.com:o/r.git", CATEGORY_UNSUPPORTED_TRANSPORT),
    ],
)
def test_destinations_that_are_refused(tree, url, category):
    _remote(tree, url)

    with pytest.raises(DestinationDeniedError) as excinfo:
        check_push_destination("origin", anchor_url=ANCHOR, git_cwd=tree)

    assert excinfo.value.category == category


def test_a_name_that_is_not_a_configured_remote_is_refused(tree):
    _remote(tree, "https://git-host.example.com:3000/o/r.git")

    for value in ("https://git-host.example.com:3000/o/r.git", "missing", "."):
        with pytest.raises(DestinationDeniedError) as excinfo:
            check_push_destination(value, anchor_url=ANCHOR, git_cwd=tree)
        assert excinfo.value.category == CATEGORY_NOT_CONFIGURED


def test_every_pushurl_is_checked_not_just_the_first(tree):
    _remote(
        tree,
        "https://git-host.example.com:3000/o/r.git",
        push_urls=["https://git-host.example.com:3000/o/r.git", "https://other.example.com/o/r.git"],
    )

    with pytest.raises(DestinationDeniedError) as excinfo:
        check_push_destination("origin", anchor_url=ANCHOR, git_cwd=tree)

    assert excinfo.value.category == CATEGORY_OFF_HOST


@pytest.mark.parametrize(
    ("fetch_url", "push_urls", "category"),
    [
        ("https://other.example.com/o/r.git", ["https://git-host.example.com:3000/o/r.git"], CATEGORY_OFF_HOST),
        ("https://other.example.com/o/r.git", [], CATEGORY_OFF_HOST),
        ("http://git-host.example.com:3000/o/r.git", ["https://git-host.example.com:3000/o/r.git"], CATEGORY_OFF_HOST),
        ("https://git-host.example.com:3000/o/r.git", ["http://git-host.example.com:3000/o/r.git"], CATEGORY_OFF_HOST),
        ("ssh://git@other.example.com/o/r.git", ["file:///srv/git/r.git"], CATEGORY_UNSUPPORTED_TRANSPORT),
        ("git@other.example.com:o/r.git", ["/srv/git/r.git"], CATEGORY_UNSUPPORTED_TRANSPORT),
    ],
)
def test_the_fetch_destination_is_checked_even_when_the_push_destination_is_fine(
    tree, fetch_url, push_urls, category
):
    """The pre-reauthor fetch and the readback present the token to the fetch url,
    so an off-host fetch url refuses the push before the mint."""
    _remote(tree, fetch_url, push_urls=push_urls)

    with pytest.raises(DestinationDeniedError) as excinfo:
        check_push_destination("origin", anchor_url=ANCHOR, git_cwd=tree)

    assert excinfo.value.category == category


def test_a_local_fetch_url_with_an_anchored_push_url_is_allowed(tree):
    _remote(
        tree, "/srv/git/r.git", push_urls=["https://git-host.example.com:3000/o/r.git"]
    )

    check_push_destination("origin", anchor_url=ANCHOR, git_cwd=tree)


def test_a_global_insteadof_rule_is_not_applied_when_resolving(tree, tmp_path, monkeypatch):
    """The credentialed subprocess runs without global config, so the check
    must resolve the destination the same way: a user-level rewrite that
    would hide an off-host url (or invent one) is ignored."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        '[url "https://other.example.com/"]\n\tinsteadOf = https://git-host.example.com:3000/\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    _remote(tree, "https://git-host.example.com:3000/o/r.git")

    check_push_destination("origin", anchor_url=ANCHOR, git_cwd=tree)


def test_an_unparseable_anchor_is_refused(tree):
    _remote(tree, "https://git-host.example.com:3000/o/r.git")

    with pytest.raises(DestinationDeniedError) as excinfo:
        check_push_destination("origin", anchor_url="", git_cwd=tree)

    assert excinfo.value.category == CATEGORY_UNRESOLVED


def test_refusal_messages_name_a_category_never_a_value(tree):
    secret = "FAKETOKEN0123456789"
    for url in (
        f"https://user:{secret}@other.example.com/o/r.git",
        f"ssh://{secret}@other.example.com/o/r.git",
        f"/local/{secret}/r.git?token={secret}\x01",
    ):
        git(tree, "remote", "add", "probe", url)
        with pytest.raises(DestinationDeniedError) as excinfo:
            check_push_destination("probe", anchor_url=ANCHOR, git_cwd=tree)
        git(tree, "remote", "remove", "probe")
        assert secret not in str(excinfo.value)
        assert "example.com" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("local_url", "network_url"),
    [
        ("/srv/git/r.git", "https://git-host.example.com:3000/o/r.git"),
        ("file:///srv/git/r.git", "https://git-host.example.com:3000/o/r.git"),
    ],
)
@pytest.mark.parametrize("local_first", [True, False])
def test_a_push_set_mixing_local_and_network_destinations_is_refused(
    tree, local_url, network_url, local_first
):
    """A credentialed environment must never reach a local receive-pack, and a
    credential-free one cannot serve the network member: no environment fits."""
    first, second = (local_url, network_url) if local_first else (network_url, local_url)
    _remote(tree, first, push_urls=[first, second])

    with pytest.raises(DestinationDeniedError) as excinfo:
        check_push_destination("origin", anchor_url=ANCHOR, git_cwd=tree)

    assert excinfo.value.category == CATEGORY_MIXED_TRANSPORT
    with pytest.raises(DestinationDeniedError):
        destinations_are_local("origin", push=True, git_cwd=tree)


def test_destinations_are_local_follows_the_destination_set_asked_for(tree):
    _remote(tree, "/srv/git/r.git", push_urls=["https://git-host.example.com:3000/o/r.git"])

    assert destinations_are_local("origin", push=False, git_cwd=tree) is True
    assert destinations_are_local("origin", push=True, git_cwd=tree) is False


@pytest.mark.parametrize(
    ("remote", "expected"),
    [("/srv/git/r.git", True), ("file:///srv/git/r.git", True), ("not-configured", True),
     ("https://git-host.example.com:3000/o/r.git", False)],
)
def test_an_unconfigured_remote_value_is_itself_the_destination(tree, remote, expected):
    assert destinations_are_local(remote, push=True, git_cwd=tree) is expected


def test_every_category_has_a_message():
    for category in (
        CATEGORY_MIXED_TRANSPORT,
        CATEGORY_NOT_CONFIGURED,
        CATEGORY_OFF_HOST,
        CATEGORY_UNRESOLVED,
        CATEGORY_UNSUPPORTED_TRANSPORT,
    ):
        assert str(DestinationDeniedError(category))
    assert destination_guard.__all__
