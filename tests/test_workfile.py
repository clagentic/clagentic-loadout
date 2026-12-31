"""`clagentic-loadout workfile`, through the umbrella entry point."""

from __future__ import annotations

import fcntl
import io
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from _repo_test_support import make_repo

from clagentic_loadout.cli import main
from clagentic_loadout.push import verb as push_verb
from clagentic_loadout.repo_test import exits as test_exits
from clagentic_loadout.repo_test import store as test_store
from clagentic_loadout.transport import provider_config
from clagentic_loadout.workfile import config, exits, store, verb

SRC = Path(__file__).resolve().parents[1] / "src"
DAY = 24 * 60 * 60
LONGEST = "x" * store.MAX_ENCODED_BYTES


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "box" / "store"
    path.parent.mkdir()
    monkeypatch.setenv(config.DIR_ENV_VAR, str(path))
    return path


def _settings(**section: object) -> None:
    path = provider_config.DEFAULT_USER_CONFIG_ROOT / provider_config.USER_CONFIG_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"workfiles": section}))


def _file(tmp_path: Path, data: bytes, name: str = "in.bin") -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _run(*args: str) -> int:
    return main(["workfile", *args])


def _listed(capsys: pytest.CaptureFixture[str], *args: str) -> list[tuple[str, str, int]]:
    capsys.readouterr()
    assert _run("list", "--json", *args) == exits.EXIT_OK
    return [(f["key"], f["name"], f["bytes"]) for f in json.loads(capsys.readouterr().out)["files"]]


def _put(tmp_path: Path, key: str, name: str, data: bytes = b"data", *args: str) -> None:
    assert _run("put", "--name", name, *args, "--", key, _file(tmp_path, data)) == exits.EXIT_OK


def _stored(root: Path, key: str, name: str) -> Path:
    return root / store.encode(key, "key") / store.encode(name, "name")


def _age(path: Path, put_ago: float, life: float) -> None:
    """Rewrite the header as if the file had been put *put_ago* days ago."""
    body = path.read_bytes().split(b"\n", 1)[1]
    put_at = int(time.time() - put_ago * DAY)
    path.write_bytes(b"clagentic-workfile 1 %d %d\n" % (put_at, put_at + int(life * DAY)) + body)


def _end_all(tmp_path: Path, root: Path) -> list[Path]:
    """Two ended files under one key and a live one beside a third ended one."""
    for key, name in (("gone", "a"), ("gone", "b"), ("kept", "old"), ("kept", "live")):
        _put(tmp_path, key, name)
    ended = [_stored(root, "gone", "a"), _stored(root, "gone", "b"), _stored(root, "kept", "old")]
    for path in ended:
        _age(path, 8, 7)
    return ended


def _assert_cleared(root: Path, ended: list[Path]) -> None:
    assert not any(path.exists() for path in ended)
    assert not (root / "gone").exists() and _stored(root, "kept", "live").is_file()


# -- what goes in comes out ----------------------------------------------------


@pytest.mark.parametrize("data", [b"", b"text\n", bytes(range(256)) * 3, b"clagentic-workfile 1 1 1\n"])
def test_another_process_gets_exactly_the_bytes_that_were_put(
    tmp_path: Path, root: Path, data: bytes
) -> None:
    env = {**os.environ, "PYTHONPATH": str(SRC), "HOME": str(tmp_path / "home")}

    def call(*args: str, stdin: bytes = b"") -> bytes:
        argv = [sys.executable, "-m", "clagentic_loadout", "workfile", *args]
        return subprocess.run(argv, input=stdin, capture_output=True, env=env, check=True).stdout

    call("put", "k", "-", "--name", "n", stdin=data)
    assert call("get", "k", "n") == data
    out = tmp_path / "out"
    assert json.loads(call("get", "k", "n", "--out", str(out))) == {"result": "written", "path": str(out)}
    assert out.read_bytes() == data
    (entry,) = json.loads(call("list", "--json"))["files"]
    assert (entry["key"], entry["name"], entry["bytes"]) == ("k", "n", len(data))
    assert entry["ends"].endswith("Z") and entry["ends"] in call("list").decode()


def test_out_never_replaces_a_file(tmp_path: Path, root: Path) -> None:
    _put(tmp_path, "k", "n", b"new")
    assert _run("get", "k", "n", "--out", _file(tmp_path, b"old", "there")) == exits.EXIT_OUT_FILE
    assert (tmp_path / "there").read_bytes() == b"old"


def test_a_put_replaces_and_renews_and_a_failed_one_leaves_the_earlier_file(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(tmp_path, "k", "n", b"first")
    _age(_stored(root, "k", "n"), 6, 7)
    capsys.readouterr()
    assert _run("list", "--json") == 0
    before = json.loads(capsys.readouterr().out)["files"][0]["ends"]

    _put(tmp_path, "k", "n", b"second!")
    assert _listed(capsys) == [("k", "n", 7)]
    assert _run("list", "--json") == 0
    assert json.loads(capsys.readouterr().out)["files"][0]["ends"] > before

    def interrupted(*args: object) -> None:
        raise OSError("interrupted")

    with monkeypatch.context() as broken:
        broken.setattr(os, "replace", interrupted)
        assert _run("put", "k", _file(tmp_path, b"third"), "--name", "n") == exits.EXIT_STORE
    capsys.readouterr()
    assert _run("get", "k", "n") == 0
    assert capsys.readouterr().out == "second!"
    assert os.listdir(root / "k") == ["n"]


# -- any text as a key or a name -----------------------------------------------


@pytest.mark.parametrize(
    "key,name",
    [
        ("a/b", "c/d"), ("..", ".."), (".", "."), (".lock", ".hidden"), ("../../up", "/abs"),
        ("with space", "tab\there"), ("Schlüssel", "naïve ✓"), ("-dash", "-x"),
        ("a%2Fb", "%2E"), (LONGEST, LONGEST),
    ],
)
def test_any_text_comes_back_and_stays_inside_the_store(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], key: str, name: str
) -> None:
    assert _run("put", f"--name={name}", "--", key, _file(tmp_path, b"v")) == 0
    # A second key that an unescaped path would confuse with the first.
    _put(tmp_path, "a_b", "other")
    assert sorted(_listed(capsys)) == sorted([(key, name, 1), ("a_b", "other", 4)])
    assert _run("get", "--", key, name) == 0
    assert capsys.readouterr().out == "v"
    assert os.listdir(root.parent) == ["store"]
    assert sorted(os.listdir(root)) == sorted([".lock", "a_b", store.encode(key, "key")])
    assert _run("remove", "--", key, name) == 0
    assert _listed(capsys) == [("a_b", "other", 4)]


@pytest.mark.parametrize(
    "key,name,says",
    [
        ("", "n", "key is empty"), ("k", "", "name is empty"),
        (LONGEST + "x", "n", "key is too long"), ("k", LONGEST + "x", "name is too long"),
        ("é" * 40, "n", "key is too long"), ("\udcff", "n", "not valid text"),
    ],
)
def test_an_empty_or_too_long_key_or_name_is_a_usage_error(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], key: str, name: str, says: str
) -> None:
    assert _run("put", key, _file(tmp_path, b"v"), "--name", name) == exits.EXIT_USAGE
    assert says in capsys.readouterr().err
    assert not root.exists()


# -- life ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "section,args,days",
    [
        ({}, [], 7), ({}, ["--days", "30"], 30), ({"default_days": 2}, [], 2),
        ({"max_days": 3}, [], 3), ({}, ["--days", "1"], 1),
    ],
)
def test_the_end_a_put_prints(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str],
    section: dict, args: list[str], days: int
) -> None:
    _settings(**section)
    before = int(time.time())
    _put(tmp_path, "k", "n", b"v", *args)
    ends = json.loads(capsys.readouterr().out)["ends"]
    expected = [time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t + days * DAY)) for t in (before, time.time())]
    assert expected[0] <= ends <= expected[1]


@pytest.mark.parametrize("days", ["31", "0", "-1", "forever"])
def test_a_life_outside_the_limit_writes_nothing(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], days: str
) -> None:
    assert _run("put", "k", _file(tmp_path, b"v"), "--days", days) == exits.EXIT_USAGE
    assert days == "forever" or "max_days (30)" in capsys.readouterr().err
    assert not root.exists()


@pytest.mark.parametrize(
    "section",
    [{"max_days": 0}, {"max_days": "30"}, {"max_total_mb": True}, {"default_days": 10**9},
     {"max_dayz": 3}, {"dir": 3}],
)
def test_an_invalid_setting_is_reported_and_never_replaced_by_a_default(
    tmp_path: Path, root: Path, section: dict
) -> None:
    _settings(**section)
    assert _run("put", "k", _file(tmp_path, b"v")) == exits.EXIT_CONFIG
    assert not root.exists()


@pytest.mark.parametrize("place", ["config", "default"])
def test_the_store_is_where_the_settings_put_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    monkeypatch.delenv(config.DIR_ENV_VAR)
    where = provider_config.DEFAULT_USER_CONFIG_ROOT / "state" / "workfiles"
    if place == "config":
        where = tmp_path / "chosen"
        _settings(dir=str(where))
    _put(tmp_path, "k", "n")
    assert _stored(where, "k", "n").is_file()


def test_an_ended_file_is_not_fetched_or_listed_before_any_sweep(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(tmp_path, "k", "n")
    _age(_stored(root, "k", "n"), 8, 7)
    monkeypatch.setattr(verb, "clear_ended", lambda: None)
    assert _listed(capsys) == []
    assert _run("get", "k", "n") == exits.EXIT_NOT_FOUND
    assert _stored(root, "k", "n").is_file()


# -- ended files leave the disk ------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [["list"], ["get", "kept", "live"], ["remove", "no-such-key"], ["put", "new", "-", "--name", "n"],
     ["sweep"], ["test run"], ["push verification"]],
    ids=lambda call: call[0],
)
def test_the_next_call_deletes_what_has_ended(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch, call: list[str]
) -> None:
    ended = _end_all(tmp_path, root)
    (tmp_path / "in.bin").unlink()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"v")))

    _through(tmp_path, monkeypatch, call)

    _assert_cleared(root, ended)


def _through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: list[str]) -> str | None:
    """One workfile call, test run or push verification, which must succeed."""
    if call == ["test run"]:
        monkeypatch.setenv(test_store.REPORTS_DIR_ENV_VAR, str(tmp_path / "reports"))
        repo = make_repo(tmp_path / "repo")
        assert main(["test", "run", "full", "--repo-root", str(repo)]) == test_exits.EXIT_OK
    elif call == ["push verification"]:
        repo = make_repo(tmp_path / "repo")
        check = {"name": "unit", "argv": [sys.executable, "-c", "pass"], "timeout_seconds": 60}
        (repo / ".clagentic" / "loadout" / "config.yaml").write_text(
            yaml.safe_dump({"push": {"verify": [check]}})
        )
        assert "**unit**: PASS" in push_verb._run_verification(repo, body=None, skip=False)
    else:
        assert _run(*call) == exits.EXIT_OK


@pytest.mark.parametrize("call", [["test run"], ["push verification"]], ids=lambda call: call[0])
def test_a_sweep_that_cannot_run_is_one_line_and_changes_no_result(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, call: list[str]
) -> None:
    root.write_text("not a directory")

    _through(tmp_path, monkeypatch, call)

    lines = [line for line in capsys.readouterr().err.splitlines() if "workfile sweep" in line]
    assert len(lines) == 1 and "were not cleared" in lines[0] and str(root) in lines[0]


@pytest.mark.parametrize("change", ["lowered max_days", "far mtime", "chmod", "rename and back"])
def test_no_file_outlives_the_longest_life_now_in_force(
    tmp_path: Path, root: Path, change: str
) -> None:
    _put(tmp_path, "k", "n", b"v", "--days", "30")
    path = _stored(root, "k", "n")
    _age(path, 5, 30 if change == "lowered max_days" else 4)
    if change == "lowered max_days":
        _settings(max_days=3)
    elif change == "far mtime":
        os.utime(path, (2**32, 2**32))
    elif change == "chmod":
        path.chmod(0o644)
    else:
        path.rename(path.with_name("away")).rename(path)
    assert _run("sweep") == 0
    assert not path.parent.exists()


# -- the size of all files together --------------------------------------------


def test_a_full_store_refuses_and_evicts_nothing(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _settings(max_total_mb=1)
    most = b"x" * (config.BYTES_PER_MB - 10)
    _put(tmp_path, "big", "n", most)
    capsys.readouterr()

    assert _run("put", "k", _file(tmp_path, b"y" * 11), "--name", "n") == exits.EXIT_FULL
    said = capsys.readouterr().err
    for part in ("max_total_mb = 1", f"in use {len(most)} bytes", f'"big" {len(most)} bytes'):
        assert part in said
    assert _run("put", "k", _file(tmp_path, most + b"z" * 100), "--name", "n") == exits.EXIT_FULL
    assert "larger than the limit" in capsys.readouterr().err
    assert _listed(capsys) == [("big", "n", len(most))] and not (root / "k").exists()

    # A replacement counts its new size only, and an ended file counts nothing.
    _put(tmp_path, "big", "n", most + b"y" * 10)
    _age(_stored(root, "big", "n"), 8, 7)
    _put(tmp_path, "k", "n", most)
    assert _listed(capsys) == [("k", "n", len(most))]


@pytest.mark.parametrize("other", ["put", "sweep"])
def test_two_processes_at_once_stay_within_the_limit_and_lose_nothing(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], other: str
) -> None:
    _settings(max_total_mb=1)
    size = config.BYTES_PER_MB * 2 // 3
    _put(tmp_path, "seed", "n", b"")
    data = _file(tmp_path, b"x" * size)
    # Neither child reads the config root of this process, so each gets its own.
    home = tmp_path / "home"
    user = home / ".config" / "clagentic" / "loadout"
    user.mkdir(parents=True)
    (user / "config.yaml").write_text("workfiles: {max_total_mb: 1}\n")
    env = {**os.environ, "PYTHONPATH": str(SRC), "HOME": str(home)}
    second = ["put", "two", data, "--name", "n"] if other == "put" else ["sweep"]

    with open(root / ".lock") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        children = [
            subprocess.Popen(
                [sys.executable, "-m", "clagentic_loadout", "workfile", *args],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for args in (["put", "one", data, "--name", "n"], second)
        ]
        time.sleep(1)
        assert [child.poll() for child in children] == [None, None]
    codes = sorted(child.wait(timeout=60) for child in children)

    kept = [(key, n) for key, _name, n in _listed(capsys) if key != "seed"]
    if other == "put":
        assert codes == [exits.EXIT_OK, exits.EXIT_FULL] and len(kept) == 1
    else:
        assert codes == [exits.EXIT_OK, exits.EXIT_OK] and kept == [("one", size)]


# -- what this verb did not write ----------------------------------------------


@pytest.mark.parametrize("call", [["sweep"], ["remove", "k"], ["remove", "k", "foreign"]])
def test_foreign_entries_are_left_and_never_followed(
    tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str], call: list[str]
) -> None:
    _put(tmp_path, "k", "n")
    outside = tmp_path / "outside"
    outside.mkdir()
    _put(tmp_path, "elsewhere", "n")
    _age(_stored(root, "elsewhere", "n"), 8, 7)
    (root / "elsewhere" / "n").rename(outside / "ended")
    (root / "elsewhere").rmdir()
    foreign = [root / "k" / "foreign", root / "k" / "link", root / "k" / "dir", root / "linked",
               root / "their-dir", root / "loose"]
    foreign[0].write_text("no header")
    foreign[1].symlink_to(outside / "ended")
    foreign[2].mkdir()
    foreign[3].symlink_to(outside)
    foreign[4].mkdir(mode=0o755)
    foreign[5].write_text("no header")

    assert _run(*call) == 0

    assert all(os.path.lexists(path) for path in foreign) and (outside / "ended").is_file()
    assert _listed(capsys) == ([("k", "n", 4)] if call != ["remove", "k"] else [])
    for name in ("foreign", "link", "dir"):
        assert _run("get", "k", name) != 0
    assert _run("get", "linked", "ended") == exits.EXIT_NOT_FOUND
    assert _run("put", "k", _file(tmp_path, b"v"), "--name", "foreign") == exits.EXIT_STORE
    assert _run("put", "linked", _file(tmp_path, b"v"), "--name", "n") == exits.EXIT_STORE
    assert foreign[0].read_text() == "no header" and os.listdir(outside) == ["ended"]


def test_sweep_removes_the_temp_file_of_a_killed_put(tmp_path: Path, root: Path) -> None:
    _put(tmp_path, "k", "n")
    leftover = root / "k" / f".n.{'0' * 32}.tmp"
    other = root / "k" / ".n.tmp"
    leftover.write_text("half")
    other.write_text("theirs")
    assert _run("sweep") == 0
    assert not leftover.exists() and other.exists()


def test_the_store_is_private(tmp_path: Path, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(tmp_path, "k", "n")
    modes = [stat.S_IMODE(p.stat().st_mode) for p in (root, root / "k", root / "k" / "n")]
    assert modes == [0o700, 0o700, 0o600]
    for args in (["--help"], ["put", "--help"]):
        capsys.readouterr()
        assert _run(*args) == 0
        assert "Do not put secrets here" in " ".join(capsys.readouterr().out.split())
