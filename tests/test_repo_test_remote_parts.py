"""repo_test.remote_parts: the identity a remote URL names, and how a record is read back."""

from __future__ import annotations

import hashlib

import pytest

from clagentic_loadout.git_origin import parse_origin_url
from clagentic_loadout.repo_test.provenance import remote_parts
from clagentic_loadout.repo_test.remote_parts import (
    RemoteIdentity,
    identity_from_record,
    parse_remote_parts,
    same_remote,
)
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
    """The exact-bytes digest a current record holds."""
    return hashlib.sha256(owner.encode()).hexdigest()


def _lowered(owner: str) -> str:
    """The digest a record written before exact-bytes digests holds."""
    return _digest(owner.lower())


def _identity(host: str, port: int | None, owner: str, name: str) -> RemoteIdentity:
    """Every owner shape is only a digest."""
    return RemoteIdentity(host, port, None, name, _digest(owner), True, _lowered(owner))


@pytest.mark.parametrize(("url", "host", "port", "owner", "name"), SHAPES)
def test_url_shapes(url: str, host: str | None, port: int | None, owner: str, name: str) -> None:
    expected = None if host is None else _identity(host, port, owner, name)
    assert parse_remote_parts(url) == expected
    parts = remote_parts(url)
    assert (parts is None) == (expected is None)
    if parts is not None:
        assert "tok-en" not in repr(parts) and parts["port"] == port
        assert parts["owner"] is None and parts["owner_digest"] == _digest(owner)
        assert parts["owner_digest_exact"] is True and parts["owner_digest_lower"] == _lowered(owner)
        assert not any(segment in repr(parts) for segment in owner.split("/") if len(segment) > 2)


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
    ({"remote_url": f"https://{H}/o/r.git"}, _identity(H, None, "o", "r")),
    ({"remote_url": f"https://{H}:8443/o/r.git"}, _identity(H, 8443, "o", "r")),
    # No port key: the record predates ports, so its port is unknown, not absent.
    ({"remote": {"host": H, "owner": "o", "name": "r"}}, RemoteIdentity(H, None, "o", "r", None, False)),
    ({"remote": {"host": H, "port": None, "owner": "o", "name": "r"}}, RemoteIdentity(H, None, "o", "r")),
    # No exact marker: a legacy nested record hashed the lowercased owner.
    (
        {"remote": {"host": H, "port": 8443, "owner": None, "owner_digest": _digest("g/s"), "name": "r"}},
        RemoteIdentity(H, 8443, None, "r", _digest("g/s"), True, _digest("g/s"), True),
    ),
    (
        {
            "remote": {
                "host": H,
                "port": None,
                "owner": None,
                "owner_digest": _digest("O"),
                "owner_digest_exact": True,
                "owner_digest_lower": _lowered("O"),
                "name": "r",
            }
        },
        RemoteIdentity(H, None, None, "r", _digest("O"), True, _lowered("O")),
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


def _current(owner: str) -> dict:
    parts = remote_parts(f"https://{H}/{owner}/r.git")
    assert parts is not None
    return {"remote": parts}


CURRENT = _current("o")
CURRENT_NESTED = _current("g/s")


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        (f"https://{H}/Org/r.git", f"https://{H}/org/r.git", False),
        (f"https://{H}/org/r.git", f"git@{H}:org/r", True),
        (f"https://{H}/a/B/r.git", f"https://{H}/a/b/r.git", False),
        (f"https://{H}/org/r.git", f"https://{H}:8443/org/r.git", False),
    ],
)
def test_same_remote_keeps_case_distinct_owners_distinct(left: str, right: str, same: bool) -> None:
    left_id, right_id = parse_remote_parts(left), parse_remote_parts(right)
    assert left_id is not None and right_id is not None
    assert same_remote(left_id, right_id) is same
    # Records of the same two remotes agree with the parsed identities.
    left_rec, right_rec = recorded_remote(_current_url(left)), recorded_remote(_current_url(right))
    assert left_rec is not None and right_rec is not None
    assert same_remote(left_rec, right_rec) is same


def _current_url(url: str) -> dict:
    parts = remote_parts(url)
    assert parts is not None
    return {"remote": parts}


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
        # A current record: exact bytes, so owner/name names it and case is significant.
        (CURRENT, "o/r", True),
        (CURRENT, f"{H}/o/r", True),
        (CURRENT, f"https://{H}/o/r.git", True),
        (CURRENT, "O/r", False),
        (CURRENT, f"https://{H}/O/r.git", False),
        (CURRENT, "p/r", False),
        (CURRENT_NESTED, f"{H}/g/s/r", True),
        (CURRENT_NESTED, f"{H}/G/S/r", False),
        (CURRENT_NESTED, "g/s/r", False),
        # A legacy plaintext owner still matches by its text, and exactly.
        ({"remote": {"host": H, "owner": "O", "name": "r"}}, "O/r", True),
        ({"remote": {"host": H, "owner": "O", "name": "r"}}, f"https://{H}/O/r", True),
        ({"remote": {"host": H, "owner": "O", "name": "r"}}, f"https://{H}/o/r", False),
        ({"remote_url": f"https://{H}/o/r.git"}, f"{H}/o/r", True),
        ({"remote_url": f"https://{H}/o/r.git"}, f"{H}:8443/o/r", False),
    ],
)
def test_repo_matches_compares_the_full_identity(repo: dict, wanted: str, matches: bool) -> None:
    assert repo_matches({"path": "/repos/x", "name": "x", **repo}, wanted) is matches
