"""`loadout-review apply-drops` through the CLI entry point, with synthetic findings,
scanner input, stage manifest and records files."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from clagentic_loadout.review import cli as review_cli

HEAD = "b" * 40
REFUSED = 64
HOSTILE = "it's \"quoted\" {braces} $(touch /tmp/x) `tick` ; | & > < \\ $HOME ~"


def _finding(n: int, **extra) -> dict:
    return {
        "file": f"src/f{n}.py", "line": 10 + n, "rule_id": f"R{n}",
        "message": f"problem {n}\n  spans   lines", "severity": "high", **extra,
    }


DOCUMENT = {
    "owner": "some-owner", "repo": "some-repo", "pr_number": 7, "head_sha": HEAD,
    "chunks": [{"index": 0, "files": ["src/f0.py"]}], "note": {"keep": ["me"]},
    "findings": [_finding(0), _finding(1), _finding(2)],
}
SCANNERS = {
    "head_sha": HEAD,
    "scanners": [
        {"scanner": "scan-a", "status": "ran", "hits": [
            {"file": "a/one.py", "line": 4, "rule_id": "A1", "message": "first hit"},
            {"file": "a/two.py", "line": 5, "rule_id": "A2", "message": "second   hit"},
        ]},
        {"scanner": "scan-b", "status": "not_invoked", "reason": "no tool"},
    ],
}


class Area:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, name: str, content, *, raw: bool = False) -> str:
        path = self.root / name
        path.write_bytes(content if isinstance(content, bytes) else (
            content if raw else json.dumps(content)
        ).encode("utf-8"))
        return str(path)

    def manifest(self, head: str = HEAD) -> str:
        return self.write(".loadout-review-stage.json", {
            "schema": "loadout-review-stage/1", "dir": str(self.root), "repo": "some-owner/some-repo",
            "pr": 7, "platform": "github", "head_sha": head, "base_sha": "a" * 40,
            "files": [], "deleted": [], "missing": [],
        })

    def apply(self, records: str | bytes, *extra: str, capsys, spec: bool = False, document=DOCUMENT):
        argv = [
            "apply-drops", "--findings", self.write("findings.json", document),
            "--records", self.write("records.txt", records, raw=True),
            "--judged-out", str(self.root / "judged.json"),
            "--dropped-out", str(self.root / "dropped.json"),
            *extra,
        ]
        if spec:
            argv += ["--coverage-out", str(self.root / "coverage.json"),
                     "--reject-reason-out", str(self.root / "reject.txt")]
        capsys.readouterr()
        code = review_cli.main(argv)
        captured = capsys.readouterr()
        lines = [line for line in captured.out.strip().splitlines() if line.startswith("{")]
        return code, (json.loads(lines[-1]) if lines else {}), captured.err

    def read(self, name: str):
        return json.loads((self.root / name).read_text(encoding="utf-8"))


@pytest.fixture
def area(tmp_path) -> Area:
    return Area(tmp_path)


def test_drops_a_finding_and_a_hit_and_lists_the_hits(area, capsys):
    scanner = area.write("scanner.json", SCANNERS)

    code, result, _ = area.apply(
        "drop 1 not a defect: guarded upstream\n\ndrop s2 test fixture\n",
        "--scanner-input", scanner, capsys=capsys,
    )

    assert code == 0 and result["result"] == "written"
    judged = area.read("judged.json")
    assert judged == {**DOCUMENT, "findings": [DOCUMENT["findings"][0], DOCUMENT["findings"][2]]}
    assert area.read("dropped.json") == [
        {"file": "src/f1.py", "line": 11, "rule_id": "R1", "message": "problem 1 spans lines",
         "reason": "not a defect: guarded upstream"},
        {"file": "a/two.py", "line": 5, "rule_id": "scan-a.A2", "message": "second hit",
         "reason": "test fixture"},
    ]
    assert [(h["id"], h["scanner"], h["file"], h["line"], h["rule_id"]) for h in result["hits"]] == [
        ("s1", "scan-a", "a/one.py", 4, "A1"), ("s2", "scan-a", "a/two.py", 5, "A2"),
    ]
    assert result["drops"] == {"findings": 1, "hits": 1}
    assert result["read_at"] is None and result["coverage"] is None


def test_an_empty_records_file_keeps_everything_and_lists_the_hits(area, capsys):
    code, result, _ = area.apply(
        "\n\n", "--scanner-input", area.write("scanner.json", SCANNERS), capsys=capsys
    )

    assert code == 0 and area.read("judged.json") == DOCUMENT and area.read("dropped.json") == []
    assert [h["id"] for h in result["hits"]] == ["s1", "s2"]


def test_a_bare_findings_array_is_judged_as_an_array(area, capsys):
    code, _, _ = area.apply("drop 0 r", capsys=capsys, document=DOCUMENT["findings"])

    assert code == 0 and area.read("judged.json") == DOCUMENT["findings"][1:]


REFUSALS = [
    ("unknown-keyword", "drop 0 ok\nfrob 1 y\n", "line 2", False),
    ("no-such-finding", "drop 9 reason\n", "line 1", False),
    ("duplicate-id", "drop 1 a\n\ndrop 1 b\n", "line 3", False),
    ("hit-beyond-the-list", "drop s3 reason\n", "line 1", False),
    ("hit-without-scanner-input-s0", "drop s0 reason\n", "line 1", False),
    ("not-an-id", "drop one reason\n", "line 1", False),
    ("drop-without-reason", "drop 1\n", "line 1", False),
    ("spec-record-outside-spec-mode", "drop 0 r\ntag 1 in-spec\n", "line 2", False),
    ("cover-outside-spec-mode", "cover ac-1 met\n", "line 1", False),
    ("reject-outside-spec-mode", "reject one line\n", "line 1", False),
    ("kept-finding-without-tag", "tag 0 in-spec\ncover ac-1 met\n", "no tag record", True),
    ("tag-on-dropped-finding", "drop 0 r\ntag 0 in-spec\ntag 1 in-spec\ntag 2 in-spec\ncover a met\n",
     "line 2", True),
    ("unknown-tag", "tag 0 maybe\n", "line 1", True),
    ("tag-twice", "tag 0 in-spec\ntag 0 out-of-spec\n", "line 2", True),
    ("no-cover-record", "tag 0 in-spec\ntag 1 in-spec\ntag 2 in-spec\n", "cover record", True),
    ("unknown-cover-status", "cover ac-1 half\n", "line 1", True),
    ("cover-twice", "tag 0 in-spec\ntag 1 in-spec\ntag 2 in-spec\ncover a met\ncover a unmet\n",
     "line 5", True),
    ("reject-with-fence-syntax", "tag 0 in-spec\ntag 1 in-spec\ntag 2 in-spec\ncover a met\n"
     "reject has ``` fence\n", "line 5", True),
    ("two-rejects", "tag 0 in-spec\ntag 1 in-spec\ntag 2 in-spec\ncover a met\nreject a\nreject b\n",
     "line 6", True),
    ("reject-text-empty", "reject\n", "line 1", True),
]


@pytest.mark.parametrize("records,needle,spec", [r[1:] for r in REFUSALS], ids=[r[0] for r in REFUSALS])
def test_an_unusable_records_file_is_refused_and_every_output_stays_as_it_was(
    area, capsys, records, needle, spec
):
    judged, dropped, coverage = (area.root / "judged.json", area.root / "dropped.json", area.root / "coverage.json")
    judged.write_text("earlier judged", encoding="utf-8")
    dropped.write_text("earlier dropped", encoding="utf-8")
    reject = area.root / "reject.txt"
    reject.write_text("earlier reject", encoding="utf-8")
    scanner = area.write("scanner.json", SCANNERS)

    code, result, err = area.apply(
        records, "--scanner-input", scanner, capsys=capsys, spec=spec
    )

    assert code == REFUSED and result == {}
    assert needle in err and str((area.root / "records.txt").resolve()) in err
    assert judged.read_text(encoding="utf-8") == "earlier judged"
    assert dropped.read_text(encoding="utf-8") == "earlier dropped"
    assert reject.read_text(encoding="utf-8") == "earlier reject" and not coverage.exists()


@pytest.mark.parametrize(
    "case", ["records-missing", "records-not-utf8", "findings-missing", "findings-not-json",
             "findings-wrong-shape", "scanner-malformed", "manifest-not-a-manifest"],
)
def test_an_unreadable_or_malformed_input_file_is_refused_naming_its_path(area, capsys, case):
    findings = area.write("findings.json", DOCUMENT)
    records = area.write("records.txt", "drop 0 r", raw=True)
    extra: list[str] = []
    culprit = records
    if case == "records-missing":
        records = culprit = str(area.root / "none.txt")
    elif case == "records-not-utf8":
        records = culprit = area.write("bad.txt", b"drop 0 \xff\xfe\n")
    elif case == "findings-missing":
        findings = culprit = str(area.root / "none.json")
    elif case == "findings-not-json":
        findings = culprit = area.write("bad.json", "{nope", raw=True)
    elif case == "findings-wrong-shape":
        findings = culprit = area.write("shape.json", {"findings": "x"})
    elif case == "scanner-malformed":
        culprit = area.write("scan.json", {"head_sha": HEAD, "scanners": "x"})
        extra = ["--scanner-input", culprit]
    else:
        culprit = area.write("m.json", {"schema": "other"})
        extra = ["--manifest", culprit]
    capsys.readouterr()

    code = review_cli.main([
        "apply-drops", "--findings", findings, "--records", records,
        "--judged-out", str(area.root / "j.json"), "--dropped-out", str(area.root / "d.json"), *extra,
    ])

    assert code == REFUSED and not (area.root / "j.json").exists()
    assert str(Path(culprit).resolve()) in capsys.readouterr().err


def test_a_reason_is_stored_byte_for_byte_and_no_subprocess_is_started(area, capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("a subprocess was started")

    monkeypatch.setattr(subprocess, "Popen", forbidden)

    code, _, _ = area.apply(f"drop 0 {HOSTILE}\ndrop 1   spaced  \t out  \n", capsys=capsys)

    assert code == 0
    assert [e["reason"] for e in area.read("dropped.json")] == [HOSTILE, "spaced  \t out  "]


SPEC_RECORDS = (
    "tag 0 in-spec\ntag 2 fix-caused\ncover ac-1 met\ncover ac-2 unmet\n"
    "drop 1 not real\nreject The guide change alters documented behaviour.\n"
)


def test_spec_mode_tags_kept_findings_and_writes_coverage_and_the_reject_reason(area, capsys):
    code, result, _ = area.apply(SPEC_RECORDS, capsys=capsys, spec=True)

    assert code == 0
    kept = area.read("judged.json")["findings"]
    assert [(f["rule_id"], f["spec_tag"]) for f in kept] == [("R0", "in-spec"), ("R2", "fix-caused")]
    assert area.read("coverage.json") == [
        {"criterion": "ac-1", "status": "met"}, {"criterion": "ac-2", "status": "unmet"},
    ]
    assert (area.root / "reject.txt").read_text(encoding="utf-8") == (
        "The guide change alters documented behaviour."
    )
    assert result["coverage"] == str((area.root / "coverage.json").resolve())
    assert result["reject_reason"] == str((area.root / "reject.txt").resolve())


def test_spec_mode_removes_the_reject_reason_an_earlier_run_left(area, capsys):
    (area.root / "reject.txt").write_text("left over", encoding="utf-8")
    records = "tag 0 in-spec\ntag 1 in-spec\ntag 2 in-spec\ncover ac-1 met\n"

    code, result, _ = area.apply(records, capsys=capsys, spec=True)

    assert code == 0 and not (area.root / "reject.txt").exists() and result["reject_reason"] is None


@pytest.mark.parametrize("given", ["coverage", "reject"])
def test_the_two_spec_mode_outputs_are_given_together(area, capsys, given):
    flag = {"coverage": "--coverage-out", "reject": "--reject-reason-out"}[given]

    code, _, err = area.apply("", flag, str(area.root / "x"), capsys=capsys)

    assert code == review_cli.EXIT_USAGE and "together" in err
    assert not (area.root / "judged.json").exists()


def test_a_manifest_stamps_read_at_on_every_dropped_entry(area, capsys):
    scanner = area.write("scanner.json", SCANNERS)
    records = "drop 0 r0\ndrop s1 r1\n"

    code, result, _ = area.apply(
        records, "--scanner-input", scanner, "--manifest", area.manifest(), capsys=capsys
    )
    assert code == 0 and result["read_at"] == HEAD
    assert [e["read_at"] for e in area.read("dropped.json")] == [HEAD, HEAD]

    code, result, _ = area.apply(records, "--scanner-input", scanner, capsys=capsys)
    assert code == 0 and result["read_at"] is None
    assert all("read_at" not in e for e in area.read("dropped.json"))


def test_a_scanner_input_stamped_for_another_head_than_the_manifest_is_refused(area, capsys):
    scanner = area.write("scanner.json", {**SCANNERS, "head_sha": "c" * 40})

    code, _, err = area.apply(
        "", "--scanner-input", scanner, "--manifest", area.manifest(), capsys=capsys
    )

    assert code == REFUSED and "stamped for head" in err


def _inline(area, subdir, records, *extra, capsys, spec=False, flag="--record"):
    """Run apply-drops with *records* given as one --record argument per line of the text
    (a blank line is a blank argument), outputs under *subdir*."""
    out = area.root / subdir
    out.mkdir(exist_ok=True)
    argv = [
        "apply-drops", "--findings", area.write("findings.json", DOCUMENT),
        "--judged-out", str(out / "judged.json"), "--dropped-out", str(out / "dropped.json"),
        *extra,
    ]
    if isinstance(records, str):
        records = records.removesuffix("\n").split("\n") if records else []
    for record in records:
        argv += [flag, record]
    if spec:
        argv += ["--coverage-out", str(out / "coverage.json"),
                 "--reject-reason-out", str(out / "reject.txt")]
    capsys.readouterr()
    code = review_cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out.replace(str(out), "OUT"), captured.err, out


def _file_form(area, subdir, records, *extra, capsys, spec=False):
    out = area.root / subdir
    out.mkdir(exist_ok=True)
    argv = [
        "apply-drops", "--findings", area.write("findings.json", DOCUMENT),
        "--records", area.write(f"{subdir}-records.txt", records, raw=True),
        "--judged-out", str(out / "judged.json"), "--dropped-out", str(out / "dropped.json"),
        *extra,
    ]
    if spec:
        argv += ["--coverage-out", str(out / "coverage.json"),
                 "--reject-reason-out", str(out / "reject.txt")]
    capsys.readouterr()
    code = review_cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out.replace(str(out), "OUT"), captured.err, out


#: (id, records, spec mode, scanner input, manifest, --records-out given). The blank
#: lines of the records-out row differ between the forms only in the text --records-out keeps.
PARITY = [
    ("plain", "drop 1 not a defect\n\ndrop 0 second\n", False, False, False, False),
    ("hostile-reason", f"drop 0 {HOSTILE}\n", False, False, False, False),
    ("manifest", "drop 2 r\n", False, False, True, False),
    ("scanner", "drop s2 fixture\ndrop 1 r\n", False, True, False, False),
    ("scanner-manifest", "drop s1 a\n", False, True, True, False),
    ("spec-tag-cover", "tag 0 in-spec\ntag 1 out-of-spec\ntag 2 fix-caused\ncover a met\ncover b unmet\n",
     True, False, False, False),
    ("spec-reject", "drop 1 r\ntag 0 in-spec\ntag 2 in-spec\ncover a met\nreject Behaviour is altered.\n",
     True, True, True, False),
    ("no-records-lists-hits", "", False, True, False, False),
    ("records-out", "drop 0 a\n\n  \ndrop 1 b  \n", False, False, False, True),
    ("add", "drop 1 r\nadd a.py:3 R category=other it breaks\ntag 0 in-spec\ntag 2 in-spec\n"
     "tag a1 in-spec\ncover a met\n", True, False, False, False),
]


@pytest.mark.parametrize(
    "records,spec,scanner,manifest,records_out", [r[1:] for r in PARITY], ids=[r[0] for r in PARITY]
)
def test_inline_records_give_byte_identical_outputs_and_stdout_to_a_records_file(
    area, capsys, records, spec, scanner, manifest, records_out
):
    extra = (["--scanner-input", area.write("scanner.json", SCANNERS)] if scanner else []) + (
        ["--manifest", area.manifest()] if manifest else []
    )
    f_extra = [*extra, "--records-out", str(area.root / "file-records.txt")] if records_out else extra
    i_extra = [*extra, "--records-out", str(area.root / "inline-records.txt")] if records_out else extra
    f_code, f_out, _, f_dir = _file_form(area, "file", records, *f_extra, capsys=capsys, spec=spec)
    i_code, i_out, _, i_dir = _inline(area, "inline", records, *i_extra, capsys=capsys, spec=spec)

    assert f_code == i_code == 0 and f_out == i_out
    names = sorted(p.name for p in f_dir.iterdir())
    assert names == sorted(p.name for p in i_dir.iterdir())
    for name in names:
        assert (f_dir / name).read_bytes() == (i_dir / name).read_bytes()
    if records_out:
        # The file form keeps its text byte for byte; the inline form its non-blank records.
        assert (area.root / "file-records.txt").read_bytes() == records.encode("utf-8")
        assert (area.root / "inline-records.txt").read_bytes() == b"drop 0 a\ndrop 1 b  \n"
    if not records:
        assert json.loads(i_out)["hits"][0]["id"] == "s1" and area.read("inline/judged.json") == DOCUMENT


#: Inline-only rows: (id, --record arguments, extra flags, exit code, needle, spec mode).
#: RECORDS_FILE in the flags stands for a records file the test writes.
INLINE_ONLY_REFUSALS = [
    ("newline-in-argument", ["drop 1 fine", "drop 0 a\nb"], (), REFUSED, "--record argument 2", False),
    ("carriage-return-in-argument", ["drop 0 a\rb"], (), REFUSED, "--record argument 1", False),
    ("trailing-crlf-in-argument", ["drop 0 a\r\n"], (), REFUSED, "--record argument 1", False),
    ("records-with-record", ["drop 0 r"], ("--records", "RECORDS_FILE"), 1, "--records", False),
    ("no-records-in-spec-mode", [], (), REFUSED, "no tag record", True),
]
INLINE_REFUSALS = [
    (name, records.removesuffix("\n").split("\n"), (), REFUSED, needle.replace("line ", "--record argument "), spec)
    for name, records, needle, spec in REFUSALS
] + INLINE_ONLY_REFUSALS


@pytest.mark.parametrize(
    "records,extra,code,needle,spec", [r[1:] for r in INLINE_REFUSALS], ids=[r[0] for r in INLINE_REFUSALS]
)
def test_an_unusable_inline_input_is_refused_naming_it_and_nothing_is_written(
    area, capsys, records, extra, code, needle, spec
):
    judged = area.root / "inline" / "judged.json"
    judged.parent.mkdir()
    judged.write_text("earlier judged", encoding="utf-8")
    records_out = area.root / "records-out.txt"
    flags = [area.write("records.txt", "", raw=True) if f == "RECORDS_FILE" else f for f in extra]

    got, out, err, _ = _inline(
        area, "inline", records, "--scanner-input", area.write("scanner.json", SCANNERS),
        "--records-out", str(records_out), *flags, capsys=capsys, spec=spec,
    )

    assert got == code and out == "" and needle in err
    assert judged.read_text(encoding="utf-8") == "earlier judged"
    assert not records_out.exists() and not (area.root / "inline" / "coverage.json").exists()


#: (id, records, --withheld-out given, needle). RECORD stands for how the form
#: names the record that is refused.
WITHHOLD_REFUSALS = [
    ("names-nothing", ["withhold 9 dropped r"], True, "RECORD 1: 9 names no finding"),
    ("names-no-hit", ["withhold s3 open r"], True, "RECORD 1: s3 names no scanner hit"),
    ("already-dropped", ["drop 1 a", "withhold 1 dropped b"], True, "RECORD 2: 1 is already dropped"),
    ("already-withheld", ["withhold s1 open a", "withhold s1 dropped b"], True,
     "RECORD 2: s1 is already withheld"),
    ("dropped-after", ["withhold 0 open a", "drop 0 b"], True, "RECORD 2: 0 is already withheld"),
    ("no-state", ["withhold 0"], True, "RECORD 1: withhold 0 needs one of ['dropped', 'open']"),
    ("unknown-state", ["withhold 0 hidden r"], True, "needs one of ['dropped', 'open']"),
    ("no-reason", ["withhold 0 open"], True, "RECORD 1: withhold 0 open needs a reason"),
    ("no-withheld-out", ["drop 1 a", "withhold 0 dropped b"], False,
     "RECORD 2: a withhold record needs --withheld-out"),
]


@pytest.mark.parametrize("form", ["inline", "file"])
@pytest.mark.parametrize(
    "records,with_out,needle", [r[1:] for r in WITHHOLD_REFUSALS], ids=[r[0] for r in WITHHOLD_REFUSALS]
)
def test_an_unusable_withhold_record_is_refused_and_nothing_is_written(
    area, capsys, form, records, with_out, needle
):
    out = area.root / "withheld.json"
    extra = ["--scanner-input", area.write("scanner.json", SCANNERS),
             *(["--withheld-out", str(out)] if with_out else [])]
    if form == "inline":
        code, _, err, directory = _inline(area, form, records, *extra, capsys=capsys)
        needle = needle.replace("RECORD ", "--record argument ")
    else:
        code, _, err, directory = _file_form(area, form, "\n".join(records), *extra, capsys=capsys)
        needle = needle.replace("RECORD ", "line ")

    assert code == REFUSED and needle in err
    assert not out.exists() and list(directory.iterdir()) == []


def test_a_withheld_candidate_is_written_in_full_to_its_own_output_only(area, capsys):
    scanner = area.write("scanner.json", SCANNERS)
    out = str(area.root / "withheld.json")
    records_out = area.root / "records-out.txt"
    # A wide umask and a readable file already there: neither widens the outputs.
    Path(out).write_text("[]", encoding="utf-8")
    os.chmod(out, 0o644)
    umask = os.umask(0)

    code, result, _ = area.apply(
        "withhold 1 open real and private\nwithhold s2 dropped private too\ndrop 0 public\n",
        "--scanner-input", scanner, "--withheld-out", out, "--manifest", area.manifest(),
        "--records-out", str(records_out), capsys=capsys,
    )
    os.umask(umask)
    assert [stat.S_IMODE(os.stat(p).st_mode) for p in (out, records_out)] == [0o600, 0o600]

    assert code == 0
    assert area.read("judged.json") == {
        **DOCUMENT, "findings": [DOCUMENT["findings"][2]],
        "withheld_digest": hashlib.sha256(Path(out).read_bytes()).hexdigest(),
    }
    assert [entry["rule_id"] for entry in area.read("dropped.json")] == ["R0"]
    assert area.read("withheld.json") == result["withheld"] == [
        {**DOCUMENT["findings"][1], "state": "open", "reason": "real and private", "read_at": HEAD},
        {"file": "a/two.py", "line": 5, "rule_id": "scan-a.A2", "message": "second hit",
         "scanner": "scan-a", "state": "dropped", "reason": "private too", "read_at": HEAD},
    ]
    assert result["withheld_counts"] == {"dropped": 1, "open": 1}
    assert result["drops"] == {"findings": 1, "hits": 0}


def test_a_withheld_finding_needs_no_spec_tag_and_cannot_take_one(area, capsys):
    out = ["--withheld-out", str(area.root / "withheld.json")]
    base = "withhold 1 dropped r\ntag 0 in-spec\ntag 2 in-spec\ncover a met\n"

    assert area.apply(base, *out, capsys=capsys, spec=True)[0] == 0
    code, _, err = area.apply(base + "tag 1 in-spec\n", *out, capsys=capsys, spec=True)

    assert code == REFUSED and "finding 1 is withheld and cannot be tagged" in err


@pytest.mark.parametrize(
    "document,needle",
    [
        (DOCUMENT["findings"], "a bare array cannot state"),
        ({**DOCUMENT, "withheld_digest": "0" * 64}, "already states withheld"),
    ],
    ids=["a-bare-array", "an-already-judged-document"],
)
def test_a_document_that_cannot_take_a_withhold_record_is_refused(area, capsys, document, needle):
    out = area.root / "withheld.json"

    code, _, err = area.apply(
        "withhold 0 open r", "--withheld-out", str(out), capsys=capsys, document=document
    )

    assert code == REFUSED and needle in err
    assert not out.exists() and not (area.root / "judged.json").exists()


@pytest.mark.parametrize(
    "record", ["", "drop 0 r", "tag 0 in-spec", "cover a met", "add a.py:1 R category=other m"]
)
def test_an_already_judged_document_takes_no_further_pass(area, capsys, record):
    withheld = area.root / "withheld.json"
    withheld.write_text("[the first pass]", encoding="utf-8")

    code, _, err = area.apply(
        record, "--withheld-out", str(withheld), capsys=capsys,
        document={**DOCUMENT, "withheld_digest": "0" * 64},
        spec=record.startswith(("tag", "cover")),
    )

    assert code == REFUSED and "already states withheld" in err
    assert withheld.read_text(encoding="utf-8") == "[the first pass]"
    assert not (area.root / "judged.json").exists()


#: A line that adds a finding, without its place.
_ADDED = "R category=correctness words"
#: (id, records, needle). RECORD stands for how the form names the refused record.
ADD_REFUSALS = [
    ("no-category", ["add a.py:1 R reachable=yes m"], "RECORD 1: add needs category"),
    ("unknown-name", ["add a.py:1 R category=other,risk=high m"], "RECORD 1: add has no fact 'risk=high'"),
    ("not-a-pair", ["add a.py:1 R other m"], "add has no fact 'other'"),
    ("unknown-value", ["add a.py:1 R category=other,reachable=maybe m"],
     "reachable must be one of ['yes', 'no', 'unknown'], got 'maybe'"),
    ("unknown-category", ["add a.py:1 R category=unknown m"], "category must be one of"),
    ("bad-cwe", ["add a.py:1 R category=other,cwe=79 m"], "cwe must look like CWE-79"),
    ("name-twice", ["add a.py:1 R category=other,category=other m"], "'category' twice"),
    ("no-line", [f"add a.py {_ADDED}"], "add needs <file>:<line>"),
    ("line-zero", [f"add a.py:0 {_ADDED}"], "add needs <file>:<line>"),
    ("path-with-a-space", [f"add my file.py:3 {_ADDED}"], "add needs <file>:<line>"),
    ("no-message", ["add a.py:1 R category=other"], "a message that is not blank"),
    ("blank-message", ["add a.py:1 R category=other    "], "a message that is not blank"),
    ("drop-an-added-one", [f"add a.py:1 {_ADDED}", "drop a1 r"], "RECORD 2: drop a1 means"),
    ("withhold-as-dropped", [f"add a.py:1 {_ADDED}", "withhold a1 dropped r"],
     "RECORD 2: withhold a1 dropped means"),
    ("names-no-add", ["withhold a1 open r"], "RECORD 1: a1 names no added finding"),
    ("tag-names-no-add", [f"add a.py:1 {_ADDED}", "tag a2 in-spec"], "names no added finding"),
    ("added-twice", [f"add a.py:1 {_ADDED}", "add a.py:1 R category=other words"],
     "RECORD 2: a.py:1:R with this message is already added"),
    ("equal-to-a-dropped-one", ["drop 0 r", "add src/f0.py:10 R0 category=other problem 0 spans lines"],
     "RECORD 2: the run already raised src/f0.py:10:R0"),
    ("equal-to-a-withheld-one",
     ["add src/f0.py:10 R0 category=other problem  0 spans lines", "withhold 0 open r"],
     "RECORD 1: the run already raised src/f0.py:10:R0"),
    ("equal-to-a-kept-one", ["add src/f0.py:10 R0 category=injection problem 0 spans lines"],
     "RECORD 1: the run already raised src/f0.py:10:R0"),
    ("at-a-scanner-hit", ["add a/one.py:4 scan-a.A1 category=injection seen"],
     "RECORD 1: a scanner hit is already at a/one.py:4:scan-a.A1"),
]


@pytest.mark.parametrize("form", ["inline", "file"])
@pytest.mark.parametrize(
    "records,needle", [r[1:] for r in ADD_REFUSALS], ids=[r[0] for r in ADD_REFUSALS]
)
def test_an_unusable_add_record_is_refused_and_nothing_is_written(
    area, capsys, form, records, needle
):
    out = area.root / "withheld.json"
    extra = ["--scanner-input", area.write("scanner.json", SCANNERS), "--withheld-out", str(out)]
    in_spec = any(record.startswith("tag") for record in records)
    if form == "inline":
        code, _, err, directory = _inline(area, form, records, *extra, capsys=capsys, spec=in_spec)
        needle = needle.replace("RECORD ", "--record argument ")
    else:
        code, _, err, directory = _file_form(
            area, form, "\n".join(records), *extra, capsys=capsys, spec=in_spec
        )
        needle = needle.replace("RECORD ", "line ")

    assert code == REFUSED and needle in err
    assert not out.exists() and list(directory.iterdir()) == []


@pytest.mark.parametrize("bare", [False, True], ids=["document", "bare-array"])
def test_an_added_finding_follows_the_kept_ones_with_every_fact_stated(area, capsys, bare):
    document = DOCUMENT["findings"] if bare else DOCUMENT

    code, result, _ = area.apply(
        "add dir:x/a.py:7 R9 category=injection,integrity=full,cwe=CWE-89 two  spaces  kept",
        capsys=capsys, document=document,
    )

    added = {
        "file": "dir:x/a.py", "line": 7, "rule_id": "R9", "message": "two  spaces  kept",
        "facts": {
            "category": "injection", "reachable": "unknown", "attacker_precondition": "unknown",
            "impact": {"confidentiality": "unknown", "integrity": "full", "availability": "unknown"},
            "durability": "unknown", "cwe": "CWE-89",
        },
        "reviewer_added": True,
    }
    judged = area.read("judged.json")
    assert code == 0
    assert (judged if bare else judged["findings"]) == [*DOCUMENT["findings"], added]
    assert result["added"] == [{"id": "a1", **added}]
