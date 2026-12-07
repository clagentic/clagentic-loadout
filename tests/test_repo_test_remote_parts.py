"""repo_test.remote_parts: the identity a remote URL names, and how a record is read back."""

from __future__ import annotations

import hashlib

import pytest

from clagentic_loadout.git_origin import parse_origin_url
from clagentic_loadout.repo_test.provenance import remote_parts
from clagentic_loadout.repo_test.remote_parts import RemoteIdentity, identity_from_record, parse_remote_parts
from clagentic_loadout.repo_test.repo_match import recorded_remote, repo_matches

H = "git.example.test"

# (url, host, port, owner, name); None for host means the URL names nothing.
SHAPES = [
    (f"https://{H}/o/r.git", H, None, "o", "r"),
    (f"https://{H}/o/r", H, None, "o", "r"),
    (f"https://User:tok-en@{H.upper()}/o/r.git", H, None, "o", "r"),
    (f"https://{H}:8443/o/r.git", H, 8443, "o", "r"),
    (f"https://{H}:443/o/r", H, None, "o", "r"),
    (f"ssh://{H}:22/o/r", H, None, "o", "r"),
    (f"https://{H}/group/sub/repo.git", H, None, "group/sub", "repo"),
    (f"https://{H}/a/b/c/repo", H, None, "a/b/c", "repo"),
    (f"https://tok-en@{H}/org/project/_git/repo", H, None, "org/project/_git", "repo"),
    (f"ssh://git@{H}:2222/group/sub/repo.git", H, 2222, "group/sub", "repo"),
    (f"git@{H}:o/r.git", H, None, "o", "r"),
    (f"git@{H}:group/sub/repo.git", H, None, "group/sub", "repo"),
    (f"https://{H}/o/.github", H, None, "o", ".github"),
    (f"https://{H}/o/r.git?access_token=x", None, None, "", ""),
    (f"https://{H}/o/r.git#frag", None, None, "", ""),
    (f"https://{H}/r", None, None, "", ""),
    (f"https://{H}/o//r", None, None, "", ""),
    (f"https://{H}/o/../r", None, None, "", ""),
    (f"https://{H}/o/_other/r", None, None, "", ""),
    (f"https://{H}:notaport/o/r", None, None, "", ""),
    (f"ftp://{H}/o/r", None, None, "", ""),
    ("https://[", None, None, "", ""),
    ("", None, None, "", ""),
]


def _digest(owner: str) -> str:
    return hashlib.sha256(owner.lower().encode()).hexdigest()


def _identity(host: str, port: int | None, owner: str, name: str) -> RemoteIdentity:
    """One owner segment is text; several are only a digest."""
    if "/" in owner:
        return RemoteIdentity(host, port, None, name, _digest(owner))
    return RemoteIdentity(host, port, owner, name)


@pytest.mark.parametrize(("url", "host", "port", "owner", "name"), SHAPES)
def test_url_shapes(url: str, host: str | None, port: int | None, owner: str, name: str) -> None:
    expected = None if host is None else _identity(host, port, owner, name)
    assert parse_remote_parts(url) == expected
    parts = remote_parts(url)
    assert (parts is None) == (expected is None)
    if parts is not None:
        assert "tok-en" not in repr(parts) and parts["port"] == port
        if "/" in owner:
            assert parts["owner"] is None and parts["owner_digest"] == _digest(owner)
            assert not any(segment in repr(parts) for segment in owner.split("/") if len(segment) > 2)
            assert RemoteIdentity(host, port, None, name, _digest(owner.upper())) == expected


@pytest.mark.parametrize(("url", "host", "port", "owner", "name"), [s for s in SHAPES if s[1]])
def test_the_two_segment_shapes_agree_with_parse_origin_url(
    url: str, host: str, port: int | None, owner: str, name: str
) -> None:
    target = parse_origin_url(url)
    if "/" in owner or owner.endswith("_git"):
        assert target is None
    else:
        assert target is not None and (target.host, target.owner, target.name) == (host, owner, name)


RECORDS = [
    ({"remote_url": f"https://{H}/o/r.git"}, RemoteIdentity(H, None, "o", "r")),
    ({"remote_url": f"https://{H}:8443/o/r.git"}, RemoteIdentity(H, 8443, "o", "r")),
    # No port key: the record predates ports, so its port is unknown, not absent.
    ({"remote": {"host": H, "owner": "o", "name": "r"}}, RemoteIdentity(H, None, "o", "r", None, False)),
    ({"remote": {"host": H, "port": None, "owner": "o", "name": "r"}}, RemoteIdentity(H, None, "o", "r")),
    (
        {"remote": {"host": H, "port": 8443, "owner": None, "owner_digest": _digest("g/s"), "name": "r"}},
        RemoteIdentity(H, 8443, None, "r", _digest("g/s")),
    ),
    ({"remote": {"host": H, "owner": "o", "owner_digest": _digest("g/s"), "name": "r"}}, None),
    ({"remote": {"host": H, "owner": None, "name": "r"}}, None),
    ({"remote": {"host": H, "port": "8443", "owner": "o", "name": "r"}}, None),
    ({"remote": {"host": H, "owner": "", "name": "r"}}, None),
    ({"remote": None}, None),
    ({}, None),
]


@pytest.mark.parametrize(("repo", "identity"), RECORDS)
def test_schema_1_2_and_3_records_read_back(repo: dict, identity: RemoteIdentity | None) -> None:
    assert recorded_remote(repo) == identity
    if "remote" in repo:
        assert identity_from_record(repo["remote"]) == identity


NESTED = {"remote": {"host": H, "port": None, "owner": None, "owner_digest": _digest("g/s"), "name": "r"}}


@pytest.mark.parametrize(
    ("repo", "wanted", "matches"),
    [
        ({"remote": {"host": H, "port": 8443, "owner": "o", "name": "r"}}, f"{H}:8443/o/r", True),
        ({"remote": {"host": H, "port": 8443, "owner": "o", "name": "r"}}, f"https://{H}:8443/o/r.git", True),
        ({"remote": {"host": H, "port": 8443, "owner": "o", "name": "r"}}, f"{H}/o/r", False),
        ({"remote": {"host": H, "port": 8443, "owner": "o", "name": "r"}}, f"https://{H}:9443/o/r.git", False),
        ({"remote": {"host": H, "port": None, "owner": "o", "name": "r"}}, f"{H}:8443/o/r", False),
        ({"remote": {"host": H, "owner": "o", "name": "r"}}, f"{H}:8443/o/r", True),
        (NESTED, f"https://{H}/g/s/r.git", True),
        (NESTED, f"git@{H}:g/s/r.git", True),
        (NESTED, f"{H}/G/S/r", True),
        (NESTED, f"{H}/g/s/r", True),
        (NESTED, f"{H}/g/t/r", False),
        (NESTED, f"{H}:8443/g/s/r", False),
        (NESTED, "g/s/r", False),
        (NESTED, f"{H}/s/r", False),
        ({"remote_url": f"https://{H}/o/r.git"}, f"{H}/o/r", True),
        ({"remote_url": f"https://{H}/o/r.git"}, f"{H}:8443/o/r", False),
    ],
)
def test_repo_matches_compares_the_full_identity(repo: dict, wanted: str, matches: bool) -> None:
    assert repo_matches({"path": "/repos/x", "name": "x", **repo}, wanted) is matches
