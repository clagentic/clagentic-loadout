"""The verdict record: its schema, the store it lives in, the one reader that
consumers read it through, the fence adapter, and the `loadout-record` verb."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from clagentic_loadout.transport import provider_config
from clagentic_loadout.verdict_record import verb as record_verb
from clagentic_loadout.verdict_record.companion import (
    CompanionUnreadableError,
    read_companion,
    write_companion,
)
from clagentic_loadout.verdict_record.emit import emit_record, try_emit_record
from clagentic_loadout.verdict_record.reader import (
    STATUS_FAILED,
    STATUS_MEASURED,
    STATUS_NOT_MEASURED,
    RequiredGate,
    read_gates,
    record_from_fence,
)
from clagentic_loadout.verdict_record.record import (
    RecordFormatError,
    build_record,
    gate_name,
    new_record_id,
    validate_record_dict,
)
from clagentic_loadout.verdict_record.review_record import (
    load_review_records,
    find_review_records,
    REVIEW_RECORDS_DIR_ENV_VAR,
    build_review_record,
    load_review_record,
    review_records_root,
    write_review_record,
)
from clagentic_loadout.verdict_record.store import (
    RECORDS_DIR_ENV_VAR,
    RecordNotFoundError,
    StoreError,
    load_record,
    newest_record_for_gate,
    records_at_head,
    records_root,
    write_record,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40
T0 = "2026-01-01T00:00:00Z"
T1 = "2026-01-01T00:00:05Z"
T2 = "2026-01-01T00:00:09Z"


def _record(gate="reviewer:agent-alpha", head=HEAD_A, exit=0, started=T0, finished=T1, **kw):
    return build_record(
        gate=gate, head_sha=head, tool="test-tool", exit=exit, started=started,
        finished=finished, **kw,
    )


class TestSchema:
    def test_a_record_carries_every_field_the_contract_names(self):
        data = _record(repo="some-owner/some-repo", tree_sha="c" * 40, evidence_ref="comment:7").as_dict()
        assert set(data) == {
            "schema_version", "id", "gate", "head_sha", "tree_sha", "repo", "spec_hash",
            "tool", "exit", "started", "finished", "evidence_ref", "waiver",
        }
        assert data["schema_version"] == 1
        assert data["spec_hash"] is None and data["waiver"] is None

    def test_round_trips_through_the_validator(self):
        original = _record(repo="some-owner/some-repo")
        assert validate_record_dict(original.as_dict()) == original

    @pytest.mark.parametrize(
        "overrides",
        [
            {"head_sha": "abc123"},
            {"head_sha": "A" * 40},
            {"gate": ""},
            {"gate": "two\nlines"},
            {"tool": ""},
            {"started": "yesterday"},
            {"started": T1, "finished": T0},
            {"repo": "no-slash"},
            {"tree_sha": "short"},
        ],
    )
    def test_a_value_the_schema_refuses_is_refused(self, overrides):
        fields = {"gate": "ci", "head_sha": HEAD_A, "tool": "t", "exit": 0, "started": T0, "finished": T1}
        fields.update(overrides)
        with pytest.raises(RecordFormatError):
            build_record(**fields)

    def test_an_exit_must_be_an_integer(self):
        data = _record().as_dict()
        for bad in ("0", 0.5, True, None):
            with pytest.raises(RecordFormatError):
                validate_record_dict({**data, "exit": bad})

    def test_an_unknown_field_is_refused(self):
        with pytest.raises(RecordFormatError):
            validate_record_dict({**_record().as_dict(), "extra": 1})

    def test_a_sha256_object_name_is_a_valid_head(self):
        assert _record(head="d" * 64).head_sha == "d" * 64


class TestStore:
    def test_write_then_read_by_id(self, tmp_path):
        root = tmp_path / "records"
        record = _record()
        path = write_record(root, record)
        assert path == root / HEAD_A / f"{record.id}.json"
        assert load_record(root, record.id) == record

    def test_record_is_readable_by_every_user_and_dir_is_traversable(self, tmp_path):
        root = tmp_path / "records"
        record = _record()
        path = write_record(root, record)
        assert (path.stat().st_mode & 0o777) == 0o644
        assert ((root / HEAD_A).stat().st_mode & 0o555) == 0o555

    def test_a_head_directory_takes_the_mode_of_a_pre_created_shared_root(self, tmp_path):
        root = tmp_path / "records"
        root.mkdir()
        os.chmod(root, 0o2775)
        write_record(root, _record())
        assert (root / HEAD_A).stat().st_mode & 0o7777 == 0o2775

    def test_a_root_the_tool_creates_is_0755(self, tmp_path):
        root = tmp_path / "records"
        write_record(root, _record())
        assert root.stat().st_mode & 0o7777 == 0o755
        assert (root / HEAD_A).stat().st_mode & 0o7777 == 0o755

    def test_records_at_head_lists_only_that_head_oldest_first(self, tmp_path):
        root = tmp_path / "records"
        first = _record(record_id="20260101T000000Z-00000001")
        second = _record(gate="ci", record_id="20260101T000001Z-00000002")
        other = _record(head=HEAD_B)
        for record in (second, first, other):
            write_record(root, record)
        found = records_at_head(root, HEAD_A)
        assert [r.id for r in found.records] == [first.id, second.id]
        assert found.skipped == ()

    def test_a_missing_root_holds_no_records(self, tmp_path):
        assert records_at_head(tmp_path / "absent", HEAD_A).records == ()

    def test_an_unknown_id_is_not_found(self, tmp_path):
        with pytest.raises(RecordNotFoundError):
            load_record(tmp_path / "records", new_record_id())

    @pytest.mark.parametrize("bad", ["../etc/passwd", "x", "20260101T000000Z-zzzzzzzz", ""])
    def test_an_id_is_validated_before_it_touches_a_path(self, tmp_path, bad):
        with pytest.raises(StoreError, match="not a verdict record id"):
            load_record(tmp_path / "records", bad)

    def test_a_head_is_validated_before_it_touches_a_path(self, tmp_path):
        with pytest.raises(StoreError, match="not a full commit sha"):
            records_at_head(tmp_path / "records", "../../x")

    def test_a_file_that_is_not_a_valid_record_is_skipped_and_named(self, tmp_path):
        root = tmp_path / "records"
        good = _record()
        write_record(root, good)
        bad_id = "20260101T000000Z-badbadff"
        (root / HEAD_A / f"{bad_id}.json").write_text("{not json", encoding="utf-8")
        found = records_at_head(root, HEAD_A)
        assert [r.id for r in found.records] == [good.id]
        assert len(found.skipped) == 1 and bad_id in found.skipped[0]

    def test_a_record_filed_under_another_head_is_not_counted(self, tmp_path):
        root = tmp_path / "records"
        record = _record(head=HEAD_B)
        (root / HEAD_A).mkdir(parents=True)
        (root / HEAD_A / f"{record.id}.json").write_text(
            json.dumps(record.as_dict()), encoding="utf-8"
        )
        found = records_at_head(root, HEAD_A)
        assert found.records == ()
        assert "filed under" in found.skipped[0]

    def test_a_symlinked_head_directory_is_not_written_through(self, tmp_path):
        root = tmp_path / "records"
        root.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, root / HEAD_A)
        with pytest.raises(StoreError, match="symlink"):
            write_record(root, _record())
        assert list(elsewhere.iterdir()) == []

    def test_a_root_inside_the_repository_under_review_is_refused(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(StoreError, match="the pull request under review can write"):
            write_record(repo / "records", _record(), untrusted_roots=(repo,))
        with pytest.raises(StoreError):
            records_at_head(repo / "records", HEAD_A, untrusted_roots=(repo,))

    def test_newest_record_of_a_gate_across_heads_skips_other_repos(self, tmp_path):
        root = tmp_path / "records"
        write_record(root, _record(head=HEAD_A, repo="some-owner/other", record_id="20260101T000009Z-00000009"))
        wanted = _record(head=HEAD_B, repo="some-owner/some-repo", record_id="20260101T000001Z-00000001")
        write_record(root, wanted)
        found = newest_record_for_gate(root, "reviewer:agent-alpha", repo="some-owner/some-repo")
        assert found == wanted
        assert newest_record_for_gate(root, "ci", repo="some-owner/some-repo") is None


class TestRecordsRoot:
    def test_environment_variable_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv(RECORDS_DIR_ENV_VAR, str(tmp_path / "from-env"))
        assert records_root() == tmp_path / "from-env"

    def test_user_config_setting_is_next(self, monkeypatch, tmp_path):
        monkeypatch.delenv(RECORDS_DIR_ENV_VAR, raising=False)
        (tmp_path / "config.yaml").write_text(
            f"verdict_records:\n  dir: {tmp_path / 'from-config'}\n", encoding="utf-8"
        )
        assert records_root(config_root=tmp_path) == tmp_path / "from-config"

    def test_an_unconfigured_deployment_still_has_a_working_default(self, monkeypatch, tmp_path):
        monkeypatch.delenv(RECORDS_DIR_ENV_VAR, raising=False)
        monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path / "cfg")
        root = records_root()
        assert root == tmp_path / "cfg" / "state" / "verdict-records"
        record = emit_record(
            gate="ci", head_sha=HEAD_A, tool="t", exit=0, started=T0, finished=T1
        )
        assert load_record(root, record.id) == record


class TestReader:
    def _read(self, tmp_path, gates, head=HEAD_A, **kw):
        readings, _skipped = read_gates(
            tmp_path / "records", [RequiredGate(g) for g in gates], head, **kw
        )
        return {r.gate: r for r in readings}

    def test_a_gate_with_no_record_is_not_measured(self, tmp_path):
        reading = self._read(tmp_path, ["ci"])["ci"]
        assert reading.status == STATUS_NOT_MEASURED and reading.other_head is None
        assert not reading.ok

    def test_a_record_at_the_head_measures_the_gate(self, tmp_path):
        write_record(tmp_path / "records", _record(gate="ci"))
        reading = self._read(tmp_path, ["ci"])["ci"]
        assert reading.status == STATUS_MEASURED and reading.ok

    def test_a_record_at_another_head_is_not_measured_and_names_that_head(self, tmp_path):
        write_record(tmp_path / "records", _record(gate="ci", head=HEAD_B))
        reading = self._read(tmp_path, ["ci"])["ci"]
        assert reading.status == STATUS_NOT_MEASURED
        assert reading.other_head == HEAD_B
        assert reading.expected_head == HEAD_A

    def test_a_record_that_did_not_pass_is_a_failed_gate(self, tmp_path):
        write_record(tmp_path / "records", _record(gate="ci", exit=3))
        reading = self._read(tmp_path, ["ci"])["ci"]
        assert reading.status == STATUS_FAILED and reading.record.exit == 3

    def test_the_newest_record_at_the_head_decides(self, tmp_path):
        root = tmp_path / "records"
        write_record(root, _record(gate="ci", exit=1, started=T0, finished=T1))
        write_record(root, _record(gate="ci", exit=0, started=T1, finished=T2))
        assert self._read(tmp_path, ["ci"])["ci"].status == STATUS_MEASURED
        write_record(root, _record(gate="ci", exit=1, started=T2, finished="2026-01-01T00:01:00Z"))
        assert self._read(tmp_path, ["ci"])["ci"].status == STATUS_FAILED

    def test_a_record_naming_another_repository_does_not_count(self, tmp_path):
        write_record(tmp_path / "records", _record(gate="ci", repo="some-owner/other"))
        readings = self._read(tmp_path, ["ci"], repo="some-owner/some-repo")
        assert readings["ci"].status == STATUS_NOT_MEASURED

    def test_every_required_gate_is_read_in_the_order_asked(self, tmp_path):
        write_record(tmp_path / "records", _record(gate="b"))
        readings, _ = read_gates(
            tmp_path / "records", [RequiredGate("a"), RequiredGate("b")], HEAD_A
        )
        assert [(r.gate, r.status) for r in readings] == [
            ("a", STATUS_NOT_MEASURED), ("b", STATUS_MEASURED),
        ]


class TestFenceAdapter:
    def _fence(self, head=HEAD_A, exit=0):
        return record_from_fence(
            gate="reviewer:agent-alpha", head_sha=head, exit=exit,
            comment_id=77, created_at="2026-01-01T02:00:00+02:00", repo="some-owner/some-repo",
        )

    def test_a_fence_becomes_a_record_naming_its_comment(self):
        record = self._fence()
        assert record.evidence_ref == "comment:77"
        assert record.tool == "verdict-fence"
        assert record.exit == 0
        assert record.started == record.finished == "2026-01-01T00:00:00Z"

    def test_a_fence_the_gate_did_not_pass_does_not_pass(self, tmp_path):
        readings, _ = read_gates(
            tmp_path / "records", [RequiredGate("reviewer:agent-alpha")], HEAD_A,
            adapted={"reviewer:agent-alpha": [self._fence(exit=1)]},
        )
        assert readings[0].status == STATUS_FAILED

    def test_the_reader_takes_an_adapted_record_at_the_exact_head(self, tmp_path):
        readings, _ = read_gates(
            tmp_path / "records", [RequiredGate("reviewer:agent-alpha")], HEAD_A,
            adapted={"reviewer:agent-alpha": [self._fence()]},
        )
        assert readings[0].status == STATUS_MEASURED
        assert readings[0].record.evidence_ref == "comment:77"

    def test_an_adapted_record_at_another_head_is_not_measured(self, tmp_path):
        readings, _ = read_gates(
            tmp_path / "records", [RequiredGate("reviewer:agent-alpha")], HEAD_A,
            adapted={"reviewer:agent-alpha": [self._fence(head=HEAD_B)]},
        )
        assert readings[0].status == STATUS_NOT_MEASURED


class TestRecordPrecedence:
    GATE = "reviewer:agent-alpha"

    def _read(self, tmp_path, adapted=None):
        readings, _ = read_gates(
            tmp_path / "records", [RequiredGate(self.GATE)], HEAD_A, adapted=adapted
        )
        return readings[0]

    def _stand_in(self, comment_id, created_at="2026-01-01T00:00:00Z"):
        return record_from_fence(
            gate=self.GATE, head_sha=HEAD_A, exit=0, comment_id=comment_id, created_at=created_at
        )

    def test_a_ruling_applied_stand_in_replaces_the_stored_record_for_its_comment(self, tmp_path):
        write_record(
            tmp_path / "records",
            _record(gate=self.GATE, exit=1, started=T1, finished=T2, evidence_ref="comment:7"),
        )
        reading = self._read(tmp_path, {self.GATE: [self._stand_in(7)]})
        assert reading.status == STATUS_MEASURED
        assert reading.record.tool == "verdict-fence"
        assert len(reading.superseded) == 1

    def test_a_later_passing_record_for_another_comment_does_not_clear_a_failing_one(self, tmp_path):
        root = tmp_path / "records"
        write_record(root, _record(gate=self.GATE, exit=1, started=T0, finished=T1, evidence_ref="comment:7"))
        write_record(root, _record(gate=self.GATE, exit=0, started=T1, finished=T2, evidence_ref="comment:8"))
        reading = self._read(tmp_path)
        assert reading.status == STATUS_FAILED
        assert reading.record.evidence_ref == "comment:7"
        assert len(reading.deciding) == 2

    def test_a_stand_in_for_one_comment_does_not_cover_a_failing_record_of_another(self, tmp_path):
        write_record(
            tmp_path / "records",
            _record(gate=self.GATE, exit=1, started=T0, finished=T1, evidence_ref="comment:7"),
        )
        assert self._read(tmp_path, {self.GATE: [self._stand_in(8)]}).status == STATUS_FAILED

    def test_newest_stored_record_decides_within_one_comment(self, tmp_path):
        root = tmp_path / "records"
        write_record(root, _record(gate=self.GATE, exit=1, started=T0, finished=T1, evidence_ref="comment:7"))
        write_record(root, _record(gate=self.GATE, exit=0, started=T1, finished=T2, evidence_ref="comment:7"))
        assert self._read(tmp_path).status == STATUS_MEASURED


class TestTryEmit:
    def test_a_refused_write_is_reported_and_returns_none(self, tmp_path, capsys):
        result = try_emit_record(
            "test-prog", gate="ci", head_sha="short", tool="t", exit=0, started=T0, finished=T1,
            root=tmp_path / "records",
        )
        assert result is None
        err = capsys.readouterr().err
        assert "test-prog" in err and "not measured" in err


class TestVerb:
    def test_show_prints_the_record_by_id(self, tmp_path, capsys):
        record = emit_record(
            gate="ci", head_sha=HEAD_A, tool="t", exit=0, started=T0, finished=T1,
            evidence_ref="check:x",
        )
        assert record_verb.main(["show", record.id]) == record_verb.EXIT_OK
        assert json.loads(capsys.readouterr().out) == record.as_dict()

    def test_show_of_an_unknown_id_is_not_found(self, capsys):
        assert record_verb.main(["show", new_record_id()]) == record_verb.EXIT_NOT_FOUND
        assert "no verdict record" in capsys.readouterr().err

    def test_show_of_a_malformed_id_is_a_usage_error(self, capsys):
        assert record_verb.main(["show", "../x"]) == record_verb.EXIT_USAGE

    def test_show_of_an_invalid_record_reports_the_file(self, capsys):
        record = emit_record(gate="ci", head_sha=HEAD_A, tool="t", exit=0, started=T0, finished=T1)
        path = records_root() / HEAD_A / f"{record.id}.json"
        path.write_text("[]", encoding="utf-8")
        assert record_verb.main(["show", record.id]) == record_verb.EXIT_RECORD_INVALID

    def test_show_of_an_unreadable_root_is_the_documented_store_exit(self, monkeypatch, tmp_path, capsys):
        root = tmp_path / "records"
        root.mkdir()
        monkeypatch.setenv(RECORDS_DIR_ENV_VAR, str(root))
        real_iterdir = Path.iterdir

        def deny(self):
            if self == root:
                raise PermissionError(13, "Permission denied", str(self))
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", deny)
        assert record_verb.main(["show", new_record_id()]) == record_verb.EXIT_STORE_UNUSABLE
        assert "cannot read the verdict records root" in capsys.readouterr().err

    def test_list_filters_by_head_and_gate(self, capsys):
        emit_record(gate="ci", head_sha=HEAD_A, tool="t", exit=0, started=T0, finished=T1)
        emit_record(gate="other", head_sha=HEAD_A, tool="t", exit=0, started=T0, finished=T1)
        emit_record(gate="ci", head_sha=HEAD_B, tool="t", exit=0, started=T0, finished=T1)
        assert record_verb.main(["list", "--head", HEAD_A, "--gate", "ci"]) == record_verb.EXIT_OK
        listed = json.loads(capsys.readouterr().out)
        assert [r["gate"] for r in listed["records"]] == ["ci"]
        assert listed["records"][0]["head_sha"] == HEAD_A

    def test_list_needs_a_full_sha(self, capsys):
        assert record_verb.main(["list", "--head", "abc"]) == record_verb.EXIT_USAGE

    def test_the_verb_has_no_write_subcommand(self, capsys):
        assert record_verb.main(["write", "--gate", "ci"]) == record_verb.EXIT_USAGE


def _review_record(comment_id="77", head=HEAD_A, **overrides):
    fields = dict(
        comment_id=comment_id, repo="some-owner/some-repo", pr=3, head_sha=head,
        role="reviewer", policy_base_sha=HEAD_B, spec_hash=None, engines=[],
        evaluated=[], open_findings=[], advisory=[], dropped=[], chunks=None,
    )
    return build_review_record(**{**fields, **overrides})


class TestReviewRecords:
    def test_the_root_follows_the_environment_then_the_setting_then_the_default(
        self, monkeypatch, tmp_path
    ):
        (tmp_path / "config.yaml").write_text(
            f"review_records:\n  dir: {tmp_path / 'from-config'}\n", encoding="utf-8"
        )
        monkeypatch.setenv(REVIEW_RECORDS_DIR_ENV_VAR, str(tmp_path / "from-env"))
        assert review_records_root(config_root=tmp_path) == tmp_path / "from-env"
        monkeypatch.delenv(REVIEW_RECORDS_DIR_ENV_VAR)
        assert review_records_root(config_root=tmp_path) == tmp_path / "from-config"
        (tmp_path / "config.yaml").unlink()
        assert review_records_root(config_root=tmp_path) == tmp_path / "state" / "review-records"

    def test_a_record_reads_back_by_comment_id_whatever_its_head(self, tmp_path):
        root = tmp_path / "records"
        wanted = _review_record("77", head=HEAD_B, chunks=[{"index": 1, "files": ["a.py"]}])
        write_review_record(root, _review_record("76", head=HEAD_A))
        write_review_record(root, wanted)
        assert load_review_record(root, "77") == wanted
        assert wanted["chunks"] == [{"index": 1, "files": ["a.py"], "hunks": None}]

    def test_a_multi_pass_record_states_its_passes_through_the_one_schema(self, tmp_path):
        root = tmp_path / "records"
        stability = {"passes_total": 2, "stable": True, "seen_in_some_passes": []}
        evaluated = [{"file": "a.py", "line": 1, "rule_id": "R1", "message": "m",
                      "passes_seen": 2, "passes_total": 2}]
        record = _review_record("77", stability=stability, evaluated=evaluated)

        write_review_record(root, record)

        assert (record["schema_version"], record["passes_total"]) == (2, 2)
        assert load_review_record(root, "77") == record
        # A review of one pass is the record it always was.
        plain = _review_record("78")
        assert plain["schema_version"] == 1 and "passes_total" not in plain and "stability" not in plain

    @pytest.mark.parametrize(
        "change",
        [
            {"passes_total": 1},
            {"passes_total": "2"},
            {"findings": {"evaluated": [{"passes_seen": 0}], "open": [], "advisory": []}},
            {"findings": {"evaluated": [{"passes_total": 1}], "open": [], "advisory": []}},
        ],
        ids=["one-pass", "not-an-integer", "seen-zero", "evaluated-total-one"],
    )
    def test_the_schema_refuses_a_malformed_pass_field(self, tmp_path, change):
        stability = {"passes_total": 2, "stable": True, "seen_in_some_passes": []}
        record = {**_review_record("77", stability=stability), **change}

        with pytest.raises(StoreError):
            write_review_record(tmp_path / "records", record)

    def test_a_private_companion_is_owner_only_and_is_never_taken_for_a_record(self, tmp_path):
        root = review_records_root(config_root=tmp_path)
        record = _review_record("77")
        write_review_record(root, record)
        target = root / HEAD_A / "77.private.json"
        target.write_text("{}", encoding="utf-8")
        os.chmod(target, 0o644)
        where = dict(config_root=tmp_path, head_sha=HEAD_A, comment_id=77)
        umask = os.umask(0)

        written = write_companion(content={"withheld": [{"message": "zqmessage"}]}, **where)
        os.umask(umask)

        assert written == {"written": True, "path": str(target)}
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE((root / HEAD_A / "77.json").stat().st_mode) == 0o644
        assert read_companion(**where)["withheld"] == [{"message": "zqmessage"}]
        assert load_review_records(root, "77") == [record]
        assert find_review_records(
            root, head=HEAD_A, repo="some-owner/some-repo", pr=3, role="reviewer"
        ) == [record]

    @pytest.mark.parametrize(
        "case", ["a-symlinked-head", "an-untrusted-root", "none-there", "an-unreadable-one"]
    )
    def test_a_companion_that_cannot_be_written_or_read_says_why(self, tmp_path, case):
        root = review_records_root(config_root=tmp_path)
        where = dict(config_root=tmp_path, head_sha=HEAD_A, comment_id="77")
        if case == "none-there":
            with pytest.raises(CompanionUnreadableError, match="no private companion"):
                read_companion(**where)
            return
        root.mkdir(parents=True)
        if case == "an-unreadable-one":
            (root / HEAD_A).mkdir()
            (root / HEAD_A / "77.private.json").write_text("{cut short", encoding="utf-8")
        untrusted = [root] if case == "an-untrusted-root" else []
        if case == "a-symlinked-head":
            (tmp_path / "elsewhere").mkdir()
            (root / HEAD_A).symlink_to(tmp_path / "elsewhere")

        written = write_companion(content={"withheld": []}, untrusted_roots=untrusted, **where)

        assert written["written"] is False and "77" in written["reason"]
        # Nothing is written, and one that is there is not overwritten.
        # The link's target is searched too: a write through the link would land there.
        kept = [
            path.read_text(encoding="utf-8")
            for where_to_look in (root, tmp_path)
            for path in where_to_look.glob("**/77.private.json")
        ]
        assert kept == (["{cut short"] if case == "an-unreadable-one" else [])

    def test_a_comment_id_that_is_not_digits_never_reaches_a_path(self, tmp_path):
        with pytest.raises(StoreError):
            load_review_record(tmp_path, "../x")
        with pytest.raises(StoreError):
            _review_record("../x")

    def test_the_verb_prints_the_record(self, capsys):
        record = _review_record("77")
        write_review_record(review_records_root(), record)
        assert record_verb.main(["review", "77"]) == record_verb.EXIT_OK
        assert json.loads(capsys.readouterr().out) == record

    def test_the_verb_names_the_resolved_root_when_there_is_no_record(self, capsys):
        assert record_verb.main(["review", "77"]) == record_verb.EXIT_NOT_FOUND
        err = capsys.readouterr().err
        assert "no review record for comment 77" in err
        assert str(review_records_root()) in err

    def test_the_verb_refuses_an_id_that_is_not_digits(self, capsys):
        assert record_verb.main(["review", "../x"]) == record_verb.EXIT_USAGE

    def test_a_chunk_with_well_formed_spans_is_valid(self, capsys):
        span = {"file": "a.py", "first": 1, "last": 4, "old_first": 1, "old_last": 3}
        record = _review_record("77", chunks=[{"index": 1, "files": ["a.py"], "hunks": [span]}])
        write_review_record(review_records_root(), record)
        assert record_verb.main(["review", "77"]) == record_verb.EXIT_OK
        assert json.loads(capsys.readouterr().out)["chunks"][0]["hunks"] == [span]

    def test_a_comment_held_by_two_heads_returns_the_newest_and_names_the_other(self, capsys):
        root = review_records_root()
        older = {**_review_record("77", head=HEAD_A), "recorded_at": "2026-01-01T00:00:00Z"}
        newer = {**_review_record("77", head=HEAD_B), "recorded_at": "2026-01-02T00:00:00Z"}
        write_review_record(root, older)
        write_review_record(root, newer)
        assert record_verb.main(["review", "77"]) == record_verb.EXIT_OK
        captured = capsys.readouterr()
        assert json.loads(captured.out) == newer
        assert HEAD_A in captured.err

    def test_head_selects_the_older_record_and_a_head_without_one_is_not_found(self, capsys):
        root = review_records_root()
        older = {**_review_record("77", head=HEAD_A), "recorded_at": "2026-01-01T00:00:00Z"}
        newer = {**_review_record("77", head=HEAD_B), "recorded_at": "2026-01-02T00:00:00Z"}
        write_review_record(root, older)
        write_review_record(root, newer)
        assert record_verb.main(["review", "77", "--head", HEAD_A]) == record_verb.EXIT_OK
        assert json.loads(capsys.readouterr().out) == older
        other = "c" * 40
        assert record_verb.main(["review", "77", "--head", other]) == record_verb.EXIT_NOT_FOUND
        assert other in capsys.readouterr().err
        assert record_verb.main(["review", "77", "--head", "abc"]) == record_verb.EXIT_USAGE

    def test_a_record_that_fails_the_schema_is_not_written_and_the_failure_is_reported(
        self, tmp_path
    ):
        from clagentic_loadout.review.post_record import record_posted_review

        result = record_posted_review(
            config_root=tmp_path,
            comment_id="77", repo="some-owner/some-repo", pr="3", head_sha=HEAD_A,
            role="reviewer", policy_base_sha=None, spec_hash=None, engines=[],
            evaluated=[], open_findings=[], advisory=[], dropped=[], chunks=None,
        )
        assert result["written"] is False
        assert "pr" in result["reason"]
        assert not list(review_records_root(config_root=tmp_path).glob("*/77.json"))

    @pytest.mark.parametrize(
        "content",
        [
            "[]",
            "{not json",
            json.dumps({"comment_id": "78", "head_sha": HEAD_A}),
            json.dumps({k: v for k, v in _review_record("77").items() if k != "findings"}),
            json.dumps({**_review_record("77"), "pr": "3"}),
            json.dumps(
                {**_review_record("77"), "chunks": [{"index": 1, "files": [1], "hunks": [1]}]}
            ),
        ],
        ids=[
            "not-an-object",
            "not-json",
            "names-another-comment",
            "missing-required-field",
            "wrong-typed-field",
            "chunk-elements-of-the-wrong-type",
        ],
    )
    def test_the_verb_reports_a_file_that_is_not_a_valid_record(self, content, capsys):
        path = write_review_record(review_records_root(), _review_record("77"))
        path.write_text(content, encoding="utf-8")
        assert record_verb.main(["review", "77"]) == record_verb.EXIT_RECORD_INVALID
        assert "77.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "module",
    [
        "clagentic_loadout.verdict_record.store",
        "clagentic_loadout.verdict_record.emit",
        "clagentic_loadout.verdict_record.review_record",
        "clagentic_loadout.verdict_record.verb",
        "clagentic_loadout.push.verb",
        "clagentic_loadout.review.verb",
        "clagentic_loadout.merge.verb",
        "clagentic_loadout.merge.record_gate",
    ],
)
def test_each_entry_module_imports_first_in_a_fresh_interpreter(module):
    """The review package imports the review verb, which writes records, so an
    import order that differs from the test suite's (the push verb or the store
    first) must not trip a circular import. Each console script starts that way."""
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True, text=True, env={**os.environ, "PYTHONPATH": src_dir},
    )
    assert result.returncode == 0, result.stderr


def test_gate_names_are_kind_colon_name():
    assert gate_name("reviewer", "agent-alpha") == "reviewer:agent-alpha"
