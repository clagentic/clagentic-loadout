"""test_release_check.py — release-check through its real main().

One table: every case is the all-in-order input with some of it replaced. The
text and tag-list inputs are files written per case. The last two tests start
the file itself, without site-packages, from a lone copy of it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from clagentic_loadout import release_check as check

#: Everything in order. A list value is given as a repeated option.
_IN_ORDER = {
    "tag": "v1.1.0",
    "product-version": "1.1.0",
    "channel": "stable",
    "last-version": "1.0.0",
    "existing-tags": "tags",
    "text": "page",
}

#: The files a case may name. "tags" is the mixed form of the two git listings.
_FILES = {
    "tags": b"v0.9.0\n1111111111111111111111111111111111111111\trefs/tags/v1.0.0\n"
            b"2222222222222222222222222222222222222222\trefs/tags/v1.0.0^{}\n",
    "page": "seven ä".encode("utf-8"),
    "part-one": b"123456",
    "part-two": b"78\r\n",
    "binary": b"ab\0cd",
    "latin": b"\xff\xfe",
    "empty": b"",
    "failed-listing": b"v1.0.0\nfatal: Could not read from remote repository.\n",
}


def _pre(tag: str, last: str) -> dict:
    """A prerelease on its channel after *last*."""
    return {"tag": tag, "product-version": tag[1:], "channel": "prerelease", "last-version": last}


#: (id, replaced inputs, exit code, rules at fault)
_CASES = [
    ("in-order", {}, 0, []),
    ("product-version-with-v", {"product-version": "v1.1.0"}, 0, []),
    ("text-at-the-limit", {"text": "page", "limit": "7"}, 0, []),
    ("text-too-long", {"limit": "6"}, 170, ["text-length"]),
    ("tag-exists", {"existing-tags": "own-tag"}, 170, ["tag-free"]),
    ("tag-is-no-version", {"tag": "v1.1"}, 170, ["tag-form"]),
    ("tag-without-v", {"tag": "1.1.0"}, 170, ["tag-form"]),
    ("other-product-version", {"product-version": "1.0.9"}, 170, ["product-version"]),
    ("the-last-version-again", {"last-version": "1.1.0"}, 170, ["newer-version"]),
    ("older-than-the-last", {"last-version": "v2.0.0"}, 170, ["newer-version"]),
    ("ten-after-nine", {"tag": "v1.10.0", "product-version": "1.10.0", "last-version": "1.9.0"},
     0, []),
    ("stable-after-its-beta", {"tag": "v1.0.0", "product-version": "1.0.0",
                               "last-version": "1.0.0-beta.2", "existing-tags": "none"}, 0, []),
    ("beta-ten-after-beta-nine", _pre("v1.1.0-beta.10", "1.1.0-beta.9"), 0, []),
    ("beta-nine-after-beta-ten", _pre("v1.1.0-beta.9", "1.1.0-beta.10"), 170, ["newer-version"]),
    ("longer-prerelease-is-newer", _pre("v1.1.0-beta.1", "1.1.0-beta"), 0, []),
    ("words-after-numbers", _pre("v1.1.0-1", "1.1.0-alpha"), 170, ["newer-version"]),
    ("stable-on-the-prerelease-channel", {"channel": "prerelease"}, 0, []),
    ("prerelease-on-the-stable-channel",
     {"tag": "v1.1.0-rc.1", "product-version": "1.1.0-rc.1"}, 170, ["channel"]),
    ("every-fault-at-once",
     {"tag": "v1.0.0-rc.1", "product-version": "2.0.0", "existing-tags": "own-rc", "limit": "1"},
     170, ["channel", "newer-version", "product-version", "tag-free", "text-length"]),
    ("malformed-tag-and-long-text", {"tag": "release-1", "limit": "1"}, 170,
     ["tag-form", "text-length"]),
    ("texts-are-joined", {"text": ["part-one", "part-two"], "limit": "9"}, 170, ["text-length"]),
    ("joined-texts-within", {"text": ["part-one", "part-two"], "limit": "10"}, 0, []),
    ("unreadable-text", {"text": "absent"}, 171, None),
    ("one-unreadable-of-two", {"text": ["page", "absent"]}, 171, None),
    ("text-with-nul", {"text": "binary"}, 171, None),
    ("text-not-utf8", {"text": "latin"}, 171, None),
    ("unreadable-tag-list", {"existing-tags": "absent"}, 171, None),
    ("tag-list-without-a-name", {"existing-tags": "empty"}, 171, None),
    ("error-text-as-a-tag-list", {"existing-tags": "failed-listing"}, 171, None),
    ("a-number-past-the-digit-limit", {"last-version": "1." + "9" * 5000 + ".0"}, 170,
     ["newer-version"]),
    ("input-left-out", {"last-version": None}, 1, None),
    ("empty-value", {"product-version": ""}, 1, None),
    ("last-version-no-version", {"last-version": "latest"}, 1, None),
    ("none-beside-a-file", {"text": ["none", "page"]}, 1, None),
    ("unknown-channel", {"channel": "beta"}, 1, None),
    ("limit-zero", {"limit": "0"}, 1, None),
]


@pytest.fixture
def folder(tmp_path, monkeypatch) -> Path:
    for name, content in _FILES.items():
        (tmp_path / name).write_bytes(content)
    (tmp_path / "own-tag").write_text("v1.1.0\n", encoding="utf-8")
    (tmp_path / "own-rc").write_text("v1.0.0-rc.1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _argv(inputs: dict) -> list[str]:
    argv = []
    for option, value in inputs.items():
        if value is None:
            continue
        for one in value if isinstance(value, list) else [value]:
            argv += [f"--{option}", one]
    return argv


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


@pytest.mark.parametrize("replaced, code, at_fault", [c[1:] for c in _CASES],
                         ids=[c[0] for c in _CASES])
def test_release_check(replaced, code, at_fault, folder, capsys):
    before = _snapshot(folder)
    assert check.main(_argv({**_IN_ORDER, **replaced})) == code
    out = capsys.readouterr().out
    assert _snapshot(folder) == before
    if at_fault is None:
        assert out == ""
        return
    result = json.loads(out)
    assert sorted(f["rule"] for f in result["faults"]) == at_fault
    assert result["in_order"] is (not at_fault)


def test_too_long_names_both_numbers(folder, capsys):
    assert check.main(_argv({**_IN_ORDER, "limit": "6"})) == check.EXIT_NOT_IN_ORDER
    assert "7 characters, the limit is 6" in capsys.readouterr().err


#: (id, replaced inputs, rules not checked)
_UNCHECKED = [
    ("all-given", {}, []),
    ("first-release-without-file-or-page",
     {"product-version": "none", "last-version": "none", "existing-tags": "none", "text": "none"},
     ["newer-version", "product-version", "tag-free", "text-length"]),
    ("malformed-tag", {"tag": "one"}, ["channel", "newer-version", "product-version"]),
]


@pytest.mark.parametrize("replaced, unchecked", [c[1:] for c in _UNCHECKED],
                         ids=[c[0] for c in _UNCHECKED])
def test_the_result_lists_what_was_and_was_not_checked(replaced, unchecked, folder, capsys):
    check.main(_argv({**_IN_ORDER, **replaced}))
    result = json.loads(capsys.readouterr().out)
    assert sorted(r["rule"] for r in result["not_checked"]) == unchecked
    assert len(result["checked"]) + len(unchecked) == 6


@pytest.mark.parametrize("limit, code", [("7", 0), ("6", 170)], ids=["in-order", "too-long"])
def test_a_lone_copy_of_the_file_runs_without_site_packages(limit, code, folder):
    copy = shutil.copy(check.__file__, folder / "copied_release_check.py")
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-B", copy, *_argv({**_IN_ORDER, "limit": limit})],
        capture_output=True,
        text=True,
    )
    assert done.returncode == code, done.stderr
    assert json.loads(done.stdout)["in_order"] is (code == 0)
