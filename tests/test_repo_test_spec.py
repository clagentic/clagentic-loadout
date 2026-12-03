"""The profile's `test` block: its strict schema, and its place in the profile."""

from __future__ import annotations

import pytest
import yaml

from clagentic_loadout.repo_test.spec import TestBlockError, parse_test_block
from clagentic_loadout.review import repo_profile as rp


def _profile(test_block: object) -> dict:
    return {"class": "internal", "test": test_block}


def test_a_full_block_parses_with_every_key() -> None:
    block = {
        "full": ["run", "{junit}"],
        "impacted": ["run", "{junit}", "{base}"],
        "files": ["run", "{junit}"],
        "base": "origin/main",
    }

    parsed = parse_test_block(block)

    assert parsed.full == ("run", "{junit}")
    assert parsed.impacted == ("run", "{junit}", "{base}")
    assert parsed.base == "origin/main"
    assert parsed.declared_keys() == ["full", "impacted", "files", "base"]


def test_cache_env_parses_as_names_and_counts_as_declared() -> None:
    parsed = parse_test_block({"full": ["run", "{junit}"], "cache_env": ["GOCACHE", "GOMODCACHE", "GOCACHE"]})

    assert parsed.cache_env == ("GOCACHE", "GOMODCACHE")
    assert parsed.declared_keys() == ["full", "cache_env"]
    assert parse_test_block({"full": ["run", "{junit}"]}).cache_env == ()


def test_env_passthrough_parses_as_names_and_counts_as_declared() -> None:
    parsed = parse_test_block({"full": ["run", "{junit}"], "env_passthrough": ["EXAMPLE_NEEDED"]})

    assert parsed.env_passthrough == ("EXAMPLE_NEEDED",)
    assert parsed.declared_keys() == ["full", "env_passthrough"]
    assert parse_test_block({"full": ["run", "{junit}"]}).env_passthrough == ()


def test_duplicate_argv_entries_are_kept() -> None:
    parsed = parse_test_block({"full": ["run", "-v", "-v", "{junit}"]})

    assert parsed.full == ("run", "-v", "-v", "{junit}")


@pytest.mark.parametrize(
    "block,fragment",
    [
        ({"fulll": ["x", "{junit}"]}, "test.fulll"),
        ({"full": "run {junit}"}, "test.full must be a non-empty list"),
        ({"full": []}, "test.full must be a non-empty list"),
        ({"full": ["run"]}, "{junit}"),
        ({"full": ["run", "{junit}", "{base}"]}, "only impacted"),
        ({"full": ["run", 3, "{junit}"]}, "test.full[1]"),
        ({"full": ["run", "a\nb", "{junit}"]}, "test.full[1]"),
        ({"impacted": ["run", "{junit}"], "base": "-rf"}, "test.base"),
        ("full", "test must be a mapping"),
        ({"cache_env": "GOCACHE"}, "test.cache_env must be a list"),
        ({"cache_env": ["/tmp/go"]}, "test.cache_env entry '/tmp/go'"),
        ({"cache_env": ["gocache"]}, "test.cache_env entry 'gocache'"),
        ({"cache_env": ["A=B"]}, "test.cache_env entry 'A=B'"),
        ({"cache_env": [3]}, "test.cache_env entry 3"),
        ({"cache_env": ["TMPDIR"]}, "test.cache_env entry 'TMPDIR'"),
        ({"cache_env": ["PATH"]}, "test.cache_env entry 'PATH'"),
        ({"cache_env": ["HOME"]}, "test.cache_env entry 'HOME'"),
        ({"cache_env": ["LD_PRELOAD"]}, "test.cache_env entry 'LD_PRELOAD'"),
        ({"env_passthrough": "TOKEN_NAME"}, "test.env_passthrough must be a list of environment variable names"),
        ({"env_passthrough": ["lower_name"]}, "test.env_passthrough must be a list of environment variable names"),
        ({"env_passthrough": ["A=B"]}, "test.env_passthrough must be a list of environment variable names"),
    ],
)
def test_a_malformed_block_is_refused_naming_the_key(block: object, fragment: str) -> None:
    with pytest.raises(TestBlockError) as caught:
        parse_test_block(block)

    assert fragment in str(caught.value)


def test_the_profile_carries_the_block_and_names_the_key_when_it_is_bad() -> None:
    good = rp.parse_profile_document(yaml.safe_load("class: internal\ntest:\n  full: [run, '{junit}']\n"))
    assert good.test is not None and good.test.full == ("run", "{junit}")

    with pytest.raises(rp.ProfileFormatError, match=r"test\.full"):
        rp.parse_profile_document(_profile({"full": ["run"]}))


def test_the_shipped_example_and_this_repositorys_own_profile_declare_test_commands() -> None:
    from pathlib import Path

    loadout_dir = Path(__file__).resolve().parent.parent / ".clagentic" / "loadout"
    for name in ("profile.yaml.example", "profile.yaml"):
        profile = rp.parse_profile_document(yaml.safe_load((loadout_dir / name).read_text(encoding="utf-8")))
        assert profile.test is not None and profile.test.full is not None, name


def test_a_profile_without_a_block_has_no_test_declaration() -> None:
    assert rp.parse_profile_document({"class": "internal"}).test is None
    assert rp.parse_profile_document({"class": "internal", "test": {}}).test is None
