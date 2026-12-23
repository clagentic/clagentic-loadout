"""`loadout-review procedure` through the CLI entry point, on both platforms, against the
synthetic review host: the printed lines are split and run, in order, through the entry
points of the verbs they name, with no stub of any of them."""

from __future__ import annotations

import json
import os
import shlex
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from clagentic_loadout.merge import verb as merge_verb
from clagentic_loadout.merge import verdict as merge_verdict
from clagentic_loadout.review import cli as review_cli
from clagentic_loadout.review.policy_source import PROFILE_PATH
from clagentic_loadout.spec import model
from clagentic_loadout.spec import store as spec_store
from clagentic_loadout.spec import verb as spec_verb
from clagentic_loadout.transport import github_app_config, provider_config
from clagentic_loadout.transport.git_host_api import GIT_HOST_BASE_URL_ENV_VAR
from clagentic_loadout.verdict_record.review_record import load_review_record, review_records_root
from tests._review_cli_support import Env, identity_provider, make_diff
from tests._review_evaluate_support import facts
from tests._ruling_support import commit_files, gate_repo, tip
from tests._support.merge_verb import (
    AllowingAuthorityProvider,
    RecordingTokenProvider,
    base_args,
    make_opener,
)
from tests._support.review_host import FORGEJO_BASE_URL, ReviewHost

CHANGED = "src/mod.py"
REPO = "some-owner/some-repo"
DOT_REPO = "some-owner/.profile"
ROLE = "reviewer"
CRITERIA = ("ac-1", "ac-2")
JUSTIFICATION = "Only wording in the guide changed; no behaviour is touched."
REJECTION = "The change alters documented behaviour."
STEPS = [
    "run", "apply", "check", "stage_evidence", "stage_inputs", "post_clean", "post_blocking",
    "teardown",
]
STEPS_SPEC = [
    "criteria", "run", "apply", "check", "stage_evidence", "stage_inputs", "post_clean",
    "post_blocking", "stage_inputs_reject", "post_clean_reject", "post_blocking_reject",
    "teardown",
]
REFUSED = 64


@dataclass
class World:
    env: Env
    host: ReviewHost
    root: Path

    def argv(self, out: Path, *extra: str, repo: str = REPO, role: str = ROLE, base_url=True):
        # The `=` form lets a value that starts with '-' reach the verb's own checks.
        args = ["procedure", "--caller", ROLE, f"--repo={repo}", f"--role={role}", "--out", str(out)]
        platform = self.host.platform_args()
        if not base_url and "--git-host-base-url" in platform:
            platform = platform[:-2]
        return [*args, *platform, *extra]

    def procedure(
        self, out: Path, *extra: str, capsys, caller: str = ROLE, **kwargs
    ):
        argv = self.argv(out, *extra, **kwargs)
        capsys.readouterr()
        code = review_cli.main(
            argv,
            token_provider=self.env.token_provider,
            opener=self.host.opener,
            identity_provider=identity_provider(caller),
            config_root=self.env.cfg,
            run_root=self.env.runs,
        )
        captured = capsys.readouterr()
        objects = [line for line in captured.out.strip().splitlines() if line.startswith("{")]
        return code, (json.loads(objects[-1]) if objects else {}), captured.err

    def execute(self, line: str, capsys):
        """Run one printed line through the entry point of the verb it names."""
        argv = shlex.split(line)
        capsys.readouterr()
        if argv[0] == "loadout-spec":
            code = spec_verb.main(argv[1:], config_root=self.env.cfg)
        else:
            assert argv[0] == "loadout-review", line
            code = review_cli.main(
                argv[1:],
                token_provider=self.env.token_provider,
                opener=self.host.opener,
                identity_provider=identity_provider(ROLE),
                config_root=self.env.cfg,
                run_root=self.env.runs,
            )
        captured = capsys.readouterr()
        objects = [line for line in captured.out.strip().splitlines() if line.startswith("{")]
        return code, (json.loads(objects[-1]) if objects else {}), captured.err

    def seal(self) -> str:
        draft = model.new_draft("planner-role")
        draft["goal"] = "Change a module."
        draft["acceptance_criteria"] = [
            {"id": cid, "given": "g", "when": "w", "then": "t"} for cid in CRITERIA
        ]
        draft["docs_only_justification"] = JUSTIFICATION
        sealed = model.seal(draft, head_sha="c" * 40, sealed_at="2026-01-01T00:00:00Z")
        spec_store.write_sealed(spec_store.specs_root(), sealed)
        return sealed.spec_hash

    def scanner_input(self, *, hit: bool = True, name: str = "scanner-input.json") -> str:
        path = self.root / name
        hits = [{"file": CHANGED, "line": 1, "rule_id": "S1", "message": "a hit"}] if hit else []
        path.write_text(
            json.dumps(
                {
                    "head_sha": self.host.head_sha,
                    "scanners": [
                        {
                            "scanner": "sast-one", "status": "ran",
                            "hits": hits,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return str(path)


@pytest.fixture(params=["github", "forgejo"])
def world(request, tmp_path, monkeypatch) -> World:
    env = Env(tmp_path, seed_profile=False)
    env.configure(carrier_mode="facts_harmless")
    host = ReviewHost(
        request.param,
        diff=make_diff({CHANGED: 1}),
        base_sha=env.base_sha,
        files=[CHANGED],
        base_files={PROFILE_PATH: "class: internal\n"},
        head_files={CHANGED: b"print('head')\n"},
    )
    monkeypatch.setenv("STUB_DIR", str(env.stubs))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path / "user-config")
    monkeypatch.setattr(github_app_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path / "user-config")
    return World(env, host, tmp_path)


def _tokens(payload: dict) -> dict[str, list[str]]:
    return {item["step"]: shlex.split(item["line"]) for item in payload["lines"]}


def _value(tokens: list[str], flag: str) -> str:
    return tokens[tokens.index(flag) + 1]


#: One row per shape of invocation: (repository, spec, scanner input).
ROWS = {
    "plain": (REPO, False, False),
    "spec": (REPO, True, False),
    "scanner": (REPO, False, True),
    "spec-and-scanner": (REPO, True, True),
    # A scanner hit on an added line, kept: the post runs with it under the spec.
    "spec-and-kept-hit": (REPO, True, "hit"),
    "dot-named-repo": (DOT_REPO, False, False),
    "dot-named-repo-spec": (DOT_REPO, True, False),
}


def _records(spec: bool, scanner: bool, *, reject: bool) -> str:
    lines = ["tag 0 in-spec" if spec else "drop 0 not a defect: guarded upstream"]
    if spec:
        lines += [f"cover {cid} met" for cid in CRITERIA]
        if reject:
            lines.append(f"reject {REJECTION}")
    if scanner and not spec:
        # A spec row's scanner reports no hit, so there is nothing to drop there.
        lines.append("drop s1 a test fixture")
    return "\n".join(lines) + "\n"


def _print(world, tmp_path, row, capsys, *extra):
    repo, spec, scanner = ROWS[row]
    args = list(extra)
    spec_hash = world.seal() if spec else None
    if spec:
        args += ["--spec-hash", spec_hash]
    if scanner:
        # A spec review's scanner reports no hit: a hit has no spec tag for `post` to
        # carry, and a dropped hit is matched by `post` under another rule id.
        args += ["--scanner-input", world.scanner_input(hit=scanner == "hit" or not spec)]
    code, payload, err = world.procedure(tmp_path / "review", *args, capsys=capsys, repo=repo)
    assert code == 0, err
    return payload, spec_hash


@pytest.mark.parametrize("row", ROWS)
def test_the_printed_object_pins_the_head_and_the_lines_hold_nothing_to_substitute(
    world, tmp_path, capsys, row
):
    repo, spec, scanner = ROWS[row]
    payload, spec_hash = _print(world, tmp_path, row, capsys)

    out = (tmp_path / "review").resolve()
    manifest = json.loads(Path(payload["manifest"]).read_text(encoding="utf-8"))
    assert payload["result"] == "procedure" and payload["head_sha"] == world.host.head_sha
    assert manifest["head_sha"] == world.host.head_sha and manifest["repo"] == repo
    assert (payload["role"], payload["repo"], payload["pr"]) == (ROLE, repo, world.host.number)
    assert payload["platform"] == world.host.platform and payload["spec_hash"] == spec_hash
    assert Path(payload["manifest"]).parent == out / "head"
    work = out / "work"
    assert payload["work_dir"] == str(work) and work.is_dir()
    assert not (work / "records.txt").exists() and not (work / "hits-records.txt").exists()
    assert payload["files"]["records"] == str(work / "records.txt")
    assert "hits_records" not in payload["files"]
    assert payload["records_input"]["step"] == "apply"
    assert payload["records_input"]["flag"] == "--record"
    assert "append one shell-quoted --record argument" in payload["records_input"]["rule"]
    assert payload["files"]["findings"] == str(work / "run" / "findings.json")
    expected = STEPS_SPEC if spec else STEPS
    steps = [item["step"] for item in payload["lines"]]
    at = expected.index("apply")
    assert steps == expected[:at] + (["hits"] if scanner else []) + expected[at:]
    for item in payload["lines"]:
        line = item["line"]
        assert "\n" not in line and not any(ch in line for ch in "<>$`")
        assert shlex.split(line)[0] in ("loadout-review", "loadout-spec")
    tokens = _tokens(payload)
    assert _value(tokens["apply"], "--records-out") == str(work / "records.txt")
    assert "--records" not in tokens["apply"] and "--record" not in tokens["apply"]
    if scanner:
        assert "--records" not in tokens["hits"] and "--records-out" not in tokens["hits"]
    assert (repo in tokens["run"]) and _value(tokens["post_clean"], "--repo") == repo
    assert _value(tokens["stage_evidence"], "--repo") == repo
    assert "keep" not in steps and "keep-evidence" not in " ".join(
        item["line"] for item in payload["lines"]
    )
    # Staged before the first post step, with the files keep-evidence was given before.
    assert steps.index("stage_evidence") < steps.index("post_clean")
    # The post lines carry no input file: the step before them stages the set they read.
    assert steps.index("stage_inputs") < steps.index("post_clean")
    for step in ("post_clean", "post_blocking"):
        assert not {"--findings", "--dropped", "--scanner-input", "--spec-coverage"} & set(
            tokens[step]
        )
    assert tokens["stage_inputs"][:2] == ["loadout-review", "stage-inputs"]
    assert (_value(tokens["stage_inputs"], "--repo"), _value(tokens["stage_inputs"], "--pr")) == (
        repo, str(world.host.number),
    )
    assert _value(tokens["stage_inputs"], "--findings") == payload["files"]["judged"]
    assert _value(tokens["stage_inputs"], "--dropped") == payload["files"]["dropped"]
    assert _value(tokens["stage_inputs"], "--withheld") == payload["files"]["withheld"]
    assert _value(tokens["apply"], "--withheld-out") == payload["files"]["withheld"]
    staged_files = [
        tokens["stage_evidence"][i + 1]
        for i, token in enumerate(tokens["stage_evidence"]) if token == "--file"
    ]
    files = payload["files"]
    assert staged_files == [
        files["findings"], files["judged"], files["dropped"], files["withheld"], files["records"],
        *([files["coverage"]] if spec else []), *([files["scanner_input"]] if scanner else []),
    ]


#: The reject variants of the post exist under a spec only.
RUN_CASES = [
    (row, reject)
    for row, (_, spec, _) in ROWS.items()
    for reject in (False, True)
    if spec or not reject
]


@pytest.mark.parametrize("row,reject", RUN_CASES)
def test_every_printed_line_runs_as_written_in_order(world, tmp_path, capsys, row, reject):
    repo, spec, scanner = ROWS[row]
    payload, spec_hash = _print(world, tmp_path, row, capsys)
    files = payload["files"]
    skipped = {"stage_inputs_reject", "post_clean_reject", "post_blocking_reject"} if not reject else {
        "stage_inputs", "post_clean", "post_blocking"
    }
    results = {}
    stage_line = None
    posted = False

    for item in payload["lines"]:
        step = item["step"]
        if step in skipped:
            continue
        line = item["line"]
        if step.startswith("stage_inputs"):
            stage_line = line
        if step.startswith("post") and posted:
            # A post that lands consumes its staged inputs, so a second post stages again.
            assert world.execute(stage_line, capsys)[0] == 0
        posted = posted or step.startswith("post")
        if step == "apply":
            # The records are only appended to the printed line, as records_input says.
            line += "".join(
                f" {payload['records_input']['flag']} {shlex.quote(record)}"
                for record in _records(spec, scanner, reject=reject).splitlines()
            )
        code, result, err = world.execute(line, capsys)
        # A kept in-range hit blocks, so the verdict refuses the clean post.
        refused = scanner == "hit" and step.startswith("post_clean")
        assert code == (review_cli.EXIT_FINDINGS_INVALID if refused else 0), (
            step, item["line"], err
        )
        results[step] = result

    assert Path(files["findings"]).is_file()
    assert Path(files["records"]).read_text(encoding="utf-8") == _records(
        spec, scanner, reject=reject
    )
    dropped =json.loads(Path(files["dropped"]).read_text(encoding="utf-8"))
    # A spec review keeps its one finding, tagged; the others drop it, and a non-spec
    # scanner review drops its hit as well.
    assert len(dropped) == (0 if spec else 1 + (1 if scanner else 0))
    assert all(entry["read_at"] == world.host.head_sha for entry in dropped)
    assert results["apply"]["read_at"] == world.host.head_sha
    assert len(results["check"]["drops"]) == len(dropped)
    assert all(d["proven"] for d in results["check"]["drops"])
    if scanner:
        assert [h["id"] for h in results["hits"]["hits"]] == (
            ["s1"] if scanner == "hit" or not spec else []
        )
        assert json.loads(Path(files["hits_judged"]).read_text(encoding="utf-8"))["findings"]
    assert world.host.posted and world.host.head_sha in world.host.last_body
    # The post that lands keeps the staged set under its comment; a post that does not
    # land (a refused clean post) leaves it for the next one.
    posts = {
        step: result for step, result in results.items()
        if step.startswith("post") and "evidence" in result
    }
    reports = [result["evidence"] for result in posts.values()]
    kept_reports = [r for r in reports if r["result"] == "kept"]
    assert len(kept_reports) == 1
    kept_post = next(r for r in posts.values() if r["evidence"]["result"] == "kept")
    assert kept_reports[0]["comment_id"] == str(kept_post["verified_id"])
    expected_names = {
        "findings.json", "judged.json", "dropped.json", "withheld.json", "records.txt",
        *(["coverage.json"] if spec else []),
        *(["scanner-input.json"] if scanner else []),
    }
    assert {entry["name"] for entry in kept_reports[0]["files"]} == expected_names
    assert {p.name for p in Path(kept_reports[0]["directory"]).iterdir()} == expected_names
    assert all(r["result"] in ("kept", "none_staged") for r in reports)
    if reject:
        assert REJECTION in world.host.last_body
    assert not Path(payload["manifest"]).parent.exists()
    assert Path(files["work_dir"]).is_dir()


def test_the_spec_lines_carry_the_spec_and_the_reject_variants_name_the_reason_file(
    world, tmp_path, capsys
):
    payload, spec_hash = _print(world, tmp_path, "spec-and-scanner", capsys)

    tokens = _tokens(payload)
    files = payload["files"]
    assert payload["lines"][0]["step"] == "criteria"
    assert tokens["criteria"] == ["loadout-spec", "show", spec_hash, "--field", "acceptance_criteria"]
    assert _value(tokens["run"], "--spec-hash") == spec_hash
    assert _value(tokens["apply"], "--coverage-out") == files["coverage"]
    assert _value(tokens["apply"], "--reject-reason-out") == files["reject_reason"]
    for step in ("post_clean", "post_blocking", "post_clean_reject", "post_blocking_reject"):
        assert _value(tokens[step], "--spec-hash") == spec_hash
    for step in ("stage_inputs", "stage_inputs_reject"):
        assert _value(tokens[step], "--spec-coverage") == files["coverage"]
        assert _value(tokens[step], "--scanner-input") == files["scanner_input"]
    assert tokens["stage_inputs_reject"] == [
        *tokens["stage_inputs"], "--reject-justification-file", files["reject_reason"]
    ]
    assert "--reject-justification-file" not in tokens["stage_inputs"]
    for plain, reject in (("post_clean", "post_clean_reject"), ("post_blocking", "post_blocking_reject")):
        assert tokens[reject] == tokens[plain]
    assert _value(tokens["stage_evidence"], "--file") == files["findings"]
    assert files["coverage"] in tokens["stage_evidence"]
    assert files["scanner_input"] in tokens["stage_evidence"]


def test_the_scanner_step_lists_hits_without_touching_the_judged_or_dropped_files(
    world, tmp_path, capsys
):
    payload, _ = _print(world, tmp_path, "scanner", capsys)

    tokens = _tokens(payload)
    files = payload["files"]
    assert "--records" not in tokens["hits"] and "--record" not in tokens["hits"]
    assert {_value(tokens["hits"], f) for f in ("--judged-out", "--dropped-out")} == {
        files["hits_judged"], files["hits_dropped"],
    }
    assert files["judged"] not in tokens["hits"] and files["dropped"] not in tokens["hits"]
    for step in ("apply", "stage_inputs"):
        assert _value(tokens[step], "--scanner-input") == files["scanner_input"]
    assert files["scanner_input"] in tokens["stage_evidence"]


def test_the_role_binds_the_lines_and_the_caller_binds_the_host_read(world, tmp_path, capsys):
    code, payload, _ = world.procedure(
        tmp_path / "review", capsys=capsys, role="invented-role"
    )

    assert code == 0
    tokens = _tokens(payload)
    for step in ("run", "stage_inputs", "post_clean", "post_blocking"):
        assert _value(tokens[step], "--caller") == "invented-role"
    assert tokens["stage_evidence"][:3] == ["loadout-review", "stage-evidence", "--caller"]
    assert _value(tokens["stage_evidence"], "--caller") == "invented-role"
    assert all("reviewer" not in item["line"].split() for item in payload["lines"])


def test_a_caller_that_is_not_the_attested_identity_is_refused_before_any_io(
    world, tmp_path, capsys
):
    code, payload, err = world.procedure(tmp_path / "review", capsys=capsys, caller="someone-else")

    assert code == review_cli.EXIT_CALLER_INVOKER_MISMATCH and payload == {}
    assert world.host.requests == [] and not (tmp_path / "review").exists()


def test_the_base_url_is_carried_by_a_forgejo_procedure_only_when_given(
    world, tmp_path, capsys, monkeypatch
):
    given = ["--git-host-base-url", FORGEJO_BASE_URL] if world.host.platform == "github" else []
    code, payload, err = world.procedure(tmp_path / "with", *given, capsys=capsys, base_url=True)
    assert code == 0, err
    carried = {
        step for step, tokens in _tokens(payload).items() if "--git-host-base-url" in tokens
    }
    if world.host.platform == "forgejo":
        assert carried == {"run", "post_clean", "post_blocking"}
        assert _value(_tokens(payload)["run"], "--git-host-base-url") == FORGEJO_BASE_URL
    else:
        assert carried == set()

    if world.host.platform == "forgejo":
        monkeypatch.setenv(GIT_HOST_BASE_URL_ENV_VAR, FORGEJO_BASE_URL)
        code, payload, _ = world.procedure(tmp_path / "without", capsys=capsys, base_url=False)
        assert code == 0 and not any(
            "--git-host-base-url" in line["line"] for line in payload["lines"]
        )


def test_a_staging_gap_is_carried_and_never_changes_the_exit_code(world, tmp_path, capsys):
    world.host.pull["changed_files"] = 5

    code, payload, err = world.procedure(tmp_path / "review", capsys=capsys)

    assert code == 0 and payload["staging_gap"]["host"] == 5
    assert "staging gap" in err


def _refusal(world, tmp_path, capsys, case):
    out = tmp_path / "review"
    extra: list[str] = []
    if case == "out-not-empty":
        out.mkdir()
        (out / "keep.txt").write_text("mine", encoding="utf-8")
    elif case == "malformed-hash":
        extra = ["--spec-hash", "XYZ"]
    elif case == "unknown-hash":
        extra = ["--spec-hash", "e" * 64]
    elif case == "scanner-name-clash":
        extra = ["--scanner-input", str(tmp_path / "elsewhere" / "findings.json")]
    elif case == "scanner-path-alias":
        extra = ["--scanner-input", str(out / "work" / "hits-judged.json")]
    elif case == "newline-in-role":
        return out, world.procedure(out, capsys=capsys, role="two\nlines")
    elif case == "role-starts-with-dash":
        return out, world.procedure(out, capsys=capsys, role="-x")
    elif case == "repo-starts-with-dash":
        return out, world.procedure(out, capsys=capsys, repo="-o/name")
    return out, world.procedure(out, *extra, capsys=capsys)


@pytest.mark.parametrize(
    "case,expected,needle",
    [
        ("out-not-empty", REFUSED, "review"),
        ("malformed-hash", 1, "XYZ"),
        ("unknown-hash", review_cli.EXIT_SPEC_UNAVAILABLE, "e" * 64),
        ("scanner-name-clash", 1, "findings.json"),
        ("scanner-path-alias", 1, "hits_judged"),
        ("newline-in-role", 1, "two"),
        ("role-starts-with-dash", 1, "'-x' starts with"),
        ("repo-starts-with-dash", 1, "'-o/name' starts with"),
    ],
)
def test_an_unusable_input_is_refused_naming_it_before_the_host_is_read(
    world, tmp_path, capsys, case, expected, needle
):
    out, (code, payload, err) = _refusal(world, tmp_path, capsys, case)

    assert code == expected and payload == {} and needle in err
    assert world.host.requests == []
    if case == "out-not-empty":
        assert sorted(p.name for p in out.iterdir()) == ["keep.txt"]
    else:
        assert not out.exists()


#: A candidate whose every field occurs nowhere else, so finding any of them in
#: a posted body shows that the body was built from it.
PRIVATE = {
    "file": "zz/quietpath.py", "line": 999983, "rule_id": "ZQRULE",
    "message": "zqmessage of the\ncandidate", "fingerprint": "fp2:7e57c0de7e57c0de",
    "severity": "blocking", "failure_sequence": "zqsequence",
    "defect_class": "zqclass", "class_fix": "zqfix",
    "facts": {**facts(confidentiality="full", integrity="full", availability="full"),
              "evidence": "zqevidence"},
}
PRIVATE_TEXTS = (
    "quietpath", "999983", "ZQRULE", "zqmessage", "zqreason", "7e57c0de7e57c0de", "zqsequence",
    "zqclass", "zqfix", "zqevidence",
)


def _withhold_and_post(world, tmp_path, capsys, row, state, form="inline") -> tuple[dict, Callable]:
    """Run the printed lines up to the post, with PRIVATE added to the run's
    findings everywhere a run states a candidate, and withheld as *state*. The
    stub finding is finding 0, dropped or (under a spec) kept; finding 2 is a
    copy of PRIVATE that is dropped, finding 3 one that is kept, which only the
    post can leave out. In the records-file row the caller's rulings name it too;
    elsewhere they name nothing, so no ruling takes the copy out of the findings."""
    spec = ROWS[row][1]
    payload, _ = _print(world, tmp_path, row, capsys)
    lines = {item["step"]: item["line"] for item in payload["lines"]}
    files = payload["files"]
    assert world.execute(lines["run"], capsys)[0] == 0
    path = Path(files["findings"])
    document = json.loads(path.read_text(encoding="utf-8"))
    named = {key: PRIVATE[key] for key in ("file", "line", "rule_id", "message")}
    document["findings"] += [PRIVATE, dict(PRIVATE), dict(PRIVATE)]
    document["resolved"] = [{**named, "by": "reviewer"}]
    document["stability"] = {
        "passes_total": 2, "stable": False, "seen_in_some_passes": [{**named, "passes_seen": 1}],
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    records = [f"withhold 1 {state} zqreason", "drop 2 zqreason", "drop 0 not a defect"]
    if spec:
        records[2:] = [
            "tag 0 in-spec", "tag 3 in-spec", *(f"cover {cid} met" for cid in CRITERIA),
        ]
    apply = lines["apply"]
    if form == "file":
        written = tmp_path / "given-records.txt"
        written.write_text("\n".join(records) + "\n", encoding="utf-8")
        apply += f" --records {shlex.quote(str(written))}"
    else:
        apply += "".join(f" --record {shlex.quote(record)}" for record in records)
    code, applied, err = world.execute(apply, capsys)
    assert code == 0, err
    assert applied["withheld"][0]["message"] == PRIVATE["message"]
    for step in ("check", "stage_evidence"):
        assert world.execute(lines[step], capsys)[0] == 0
    ruled = tmp_path / "ruled.json"
    refs = ["zz/quietpath.py:999983:ZQRULE"] if form == "file" else []
    ruled.write_text(json.dumps(refs), encoding="utf-8")

    def post(status: str):
        stage = f"{lines['stage_inputs']} --resolved-findings {shlex.quote(str(ruled))}"
        assert world.execute(stage, capsys)[0] == 0
        return world.execute(lines[f"post_{status}"], capsys)

    return payload, post


def _assert_only_the_number(world, result, state) -> str:
    body = world.host.last_body
    assert [text for text in PRIVATE_TEXTS if text in body] == []
    counts = {"dropped": int(state == "dropped"), "open": int(state == "open")}
    line = (
        f"Withheld candidates: 1 ({counts['dropped']} dropped, {counts['open']} open); "
        "not shown here."
    )
    assert line in body and ", 1 withheld" in body.splitlines()[0]
    fence = merge_verdict.parse_verdict_block(body)
    opened = [e["withheld_id"] for e in result["withheld"] if e["state"] == "open"]
    assert fence["withheld"] == {**counts, "open_ids": opened, "settled_ids": []}
    assert fence["fence_schema_version"] == 11
    assert result["withheld_counts"] == counts
    assert result["withheld"][0]["message"] == PRIVATE["message"]
    assert result["withheld"][0]["reason"] == "zqreason"
    # The record every user can read states numbers and ids; the text is in the
    # companion beside it, which its owner alone can read.
    root = review_records_root()
    record = load_review_record(root, str(result["verified_id"]))
    head = record["head_sha"]
    assert record["withheld"] == {**fence["withheld"], "companion": {"written": True}}
    public = (root / head / f"{result['verified_id']}.json").read_text(encoding="utf-8")
    assert [text for text in PRIVATE_TEXTS if text in public] == []
    companion = root / head / f"{result['verified_id']}.private.json"
    assert stat.S_IMODE(companion.stat().st_mode) == 0o600
    assert json.loads(companion.read_text(encoding="utf-8"))["withheld"] == result["withheld"]
    return body


@pytest.mark.parametrize(
    "row,form", [("plain", "inline"), ("plain", "file"), ("spec", "inline")],
    ids=["inline", "records-file", "under-a-spec"],
)
def test_a_candidate_withheld_as_dropped_is_only_a_number_in_the_posted_body(
    world, tmp_path, capsys, row, form
):
    _, post = _withhold_and_post(world, tmp_path, capsys, row, "dropped", form)

    code, result, err = post("clean")

    assert code == 0, err
    assert result["verdict_outcome"] == "CLEAN"
    _assert_only_the_number(world, result, "dropped")


def _merge_at(world, tmp_path, capsys, head: str, *mode: str) -> tuple[int, str]:
    """`loadout-merge` over the comments the review host holds, at *head*. The
    text returned is everything it printed and posted."""
    root = tmp_path / f"gate{len(mode)}"
    root.mkdir(exist_ok=True)
    repo = root / "repo" if (root / "repo").is_dir() else gate_repo(root)
    merge_posts: list[str] = []
    info = {
        "head": {"sha": head}, "title": "feat: x",
        "base": {"ref": "main", "sha": tip(repo), "repo": {"private": True}},
    }
    inner = make_opener(pr_info=info, comments=world.host.comments)

    def opener(req, timeout=15):
        if req.get_method() == "POST" and "/comments" in req.full_url:
            merge_posts.append(json.loads(req.data.decode("utf-8"))["body"])
        return inner(req, timeout)
    argv = base_args(**{
        "--pr": world.host.number, "--required-reviewer": f"{ROLE}:{world.host.login}",
        "--repo-path": str(repo),
    })
    capsys.readouterr()
    code = merge_verb.main(
        [*argv, *mode],
        token_provider=RecordingTokenProvider(),
        authority_provider=AllowingAuthorityProvider(),
        opener=opener,
    )
    captured = capsys.readouterr()
    return code, "\n".join([captured.out, captured.err, *merge_posts])


def test_a_candidate_withheld_as_open_blocks_the_post_and_the_merge(
    world, tmp_path, capsys, monkeypatch
):
    _, post = _withhold_and_post(world, tmp_path, capsys, "plain", "open")

    refused_code, _, refused_err = post("clean")

    assert refused_code == review_cli.EXIT_FINDINGS_INVALID and world.host.posted == []
    assert "1 candidate(s) withheld as open" in refused_err

    code, result, err = post("blocking")

    assert code == 0, err
    assert (result["status"], result["verdict_outcome"]) == ("blocking", "BLOCKED")
    body = _assert_only_the_number(world, result, "open")
    assert "1 candidate(s) withheld as open" in body
    fence = merge_verdict.parse_verdict_block(body)
    assert fence["findings_open"] == [] and fence["evaluated_findings"] == []

    merged, gate_err = _merge_at(world, tmp_path, capsys, world.host.head_sha)

    assert merged == merge_verb.EXIT_GATE_RESULT_BLOCKED
    assert f"comment #{result['verified_id']}" in gate_err and ROLE.upper() in gate_err
    assert "withholds 1 candidate(s) as open" in gate_err
    assert [text for text in PRIVATE_TEXTS if text in gate_err] == []

    # A reader that knows the versions before this one: it refuses the fence, and
    # reading it as an earlier comment it still sees one that holds state.
    schema = json.loads(merge_verdict.verdict_schema_path().read_text(encoding="utf-8"))
    del schema["properties"]["withheld"]
    schema["properties"]["fence_schema_version"]["enum"] = list(range(1, 11))
    older = tmp_path / "older-schema.json"
    older.write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setattr(merge_verdict, "_VERDICT_SCHEMA_PATH", older)
    with pytest.raises(merge_verdict.VerdictMalformedError):
        merge_verdict.parse_verdict_block(body)
    earlier = merge_verdict.classify_earlier_fence(
        world.host.posted[-1], pr_number=world.host.number, reviewer_name=ROLE
    )
    assert earlier.kind == merge_verdict.EARLIER_FENCE_UNREADABLE_STATEFUL


#: Why a withheld candidate is settled; it is private like the candidate.
SETTLE_REASON = "zqsettled by the ruling recorded at zqticket"


@pytest.fixture
def named_world(world, tmp_path) -> World:
    """A world that declares the reviewer's login, which `open` and
    `--settle-withheld` need; a GitHub one is derived from its app slug."""
    if world.host.platform == "github":
        (tmp_path / "user-config").mkdir(exist_ok=True)
        (tmp_path / "user-config" / "config.yaml").write_text(
            "github_app:\n  slugs:\n    reviewer: a-reviewer-app\n", encoding="utf-8"
        )
        world.host.login = "a-reviewer-app[bot]"
    return world


def _open_one(world, tmp_path, capsys):
    """A blocking post that withholds PRIVATE as open, and nothing else open."""
    payload, post = _withhold_and_post(world, tmp_path, capsys, "plain", "open")
    code, result, err = post("blocking")
    assert code == 0, err
    return payload, result, result["withheld"][0]["withheld_id"]


def _later_post(world, tmp_path, capsys, payload, status: str, *settle: tuple[str, str]):
    """A second review at the same head, with nothing to withhold, over the run's
    own findings without the candidate."""
    lines = {item["step"]: item["line"] for item in payload["lines"]}
    path = Path(payload["files"]["findings"])
    document = json.loads(path.read_text(encoding="utf-8"))
    for key in ("resolved", "stability"):
        document.pop(key, None)
    document["findings"] = document["findings"][:1]
    path.write_text(json.dumps(document), encoding="utf-8")
    apply = f"{lines['apply']} --record {shlex.quote('drop 0 not a defect')}"
    for line in (apply, lines["stage_inputs"]):
        code, _, err = world.execute(line, capsys)
        assert code == 0, err
    post = lines[f"post_{status}"]
    for withheld_id, reason in settle:
        post += f" --settle-withheld {shlex.quote(withheld_id)} {shlex.quote(reason)}"
    return world.execute(post, capsys)


def _open_listing(world, capsys) -> list[dict]:
    capsys.readouterr()
    code = review_cli.main(
        ["open", "--caller", ROLE, "--repo", REPO, *world.host.platform_args()],
        token_provider=world.env.token_provider,
        opener=world.host.opener,
        identity_provider=identity_provider(ROLE),
        config_root=world.env.cfg,
    )
    assert code == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1]).get("withheld_open", [])


def test_the_same_reviewer_settles_an_open_one_and_only_numbers_and_ids_show(
    named_world, tmp_path, capsys
):
    world = named_world
    payload, first, withheld_id = _open_one(world, tmp_path, capsys)
    listed = _open_listing(world, capsys)
    assert [(item["id"], item["candidate"]["message"]) for item in listed] == [
        (withheld_id, PRIVATE["message"])
    ]
    companion = review_records_root() / world.host.head_sha / f"{first['verified_id']}.private.json"
    kept = companion.read_bytes()
    os.unlink(companion)
    [gone] = _open_listing(world, capsys)
    assert gone["candidate"] is None and "no private companion" in gone["candidate_unavailable"]
    companion.write_bytes(kept)

    code, result, err = _later_post(
        world, tmp_path, capsys, payload, "clean", (withheld_id, SETTLE_REASON)
    )

    assert code == 0, err
    [settled] = result["settled"]
    assert (settled["id"], settled["reason"]) == (withheld_id, SETTLE_REASON)
    assert settled["candidate"]["message"] == PRIVATE["message"]
    body = world.host.last_body
    private = [*PRIVATE_TEXTS, "zqsettled", "zqticket"]
    assert [text for text in private if text in body] == []
    assert "Settled: 1 candidate(s) withheld as open earlier at this head." in body
    assert merge_verdict.parse_verdict_block(body)["withheld"] == {
        "dropped": 0, "open": 0, "open_ids": [], "settled_ids": [withheld_id],
    }
    root = review_records_root()
    public = (root / world.host.head_sha / f"{result['verified_id']}.json").read_text("utf-8")
    assert [text for text in private if text in public] == [] and withheld_id in public
    held = json.loads(
        (root / world.host.head_sha / f"{result['verified_id']}.private.json").read_text("utf-8")
    )
    assert held["settled"] == result["settled"]
    assert _open_listing(world, capsys) == []

    for mode in (("--report-only",), ()):
        merged, printed = _merge_at(world, tmp_path, capsys, world.host.head_sha, *mode)
        assert merged == merge_verb.EXIT_OK, printed
        assert f"{withheld_id} by comment #{result['verified_id']}" in printed
        assert [text for text in private if text in printed] == []


@pytest.mark.parametrize(
    "earlier",
    [None, "[" + "9" * 5000 + "]", "[" * 100_000],
    ids=["cannot-be-written", "an-earlier-one-with-a-long-number", "an-earlier-one-too-deep"],
)
def test_a_companion_that_cannot_be_written_is_reported_and_the_post_stands(
    world, tmp_path, capsys, monkeypatch, earlier
):
    from clagentic_loadout.verdict_record import companion as companion_module

    def refuse(*args, **kwargs):
        raise OSError("no space")

    if earlier is None:
        monkeypatch.setattr(companion_module, "write_into_head_dir", refuse)
    else:
        # The one the first comment of this host would take.
        kept = review_records_root() / world.host.head_sha / "9000.private.json"
        kept.parent.mkdir(parents=True)
        kept.write_text(earlier, encoding="utf-8")

    _, post = _withhold_and_post(world, tmp_path, capsys, "plain", "open")
    code, result, err = post("blocking")

    assert code == 0, err
    assert result["companion"]["written"] is False and "no private companion" in err
    record = load_review_record(review_records_root(), str(result["verified_id"]))
    assert record["withheld"]["companion"] == result["companion"]
    assert result["withheld"][0]["message"] == PRIVATE["message"]
    if earlier is not None:
        assert result["verified_id"] == 9000 and kept.read_text(encoding="utf-8") == earlier


#: (id, the --settle-withheld arguments given the open id, what the refusal says,
#: whether the id is settled by an earlier post first)
SETTLE_REFUSALS = [
    ("unknown-id", lambda opened: [("wh-000000000000", "r")], "is not a candidate", False),
    ("named-twice", lambda opened: [(opened, "r"), (opened, "s")], "named more than once", False),
    ("blank-reason", lambda opened: [(opened, "  ")], "needs a reason", False),
    ("already-settled", lambda opened: [(opened, "r")], "is not a candidate", True),
]


@pytest.mark.parametrize(
    "given,needle,settled_first",
    [r[1:] for r in SETTLE_REFUSALS], ids=[r[0] for r in SETTLE_REFUSALS],
)
def test_a_settlement_that_does_not_fit_is_refused_before_the_comment(
    named_world, tmp_path, capsys, given, needle, settled_first
):
    world = named_world
    payload, _, withheld_id = _open_one(world, tmp_path, capsys)
    if settled_first:
        assert _later_post(world, tmp_path, capsys, payload, "clean", (withheld_id, "r"))[0] == 0

    code, _, err = _later_post(world, tmp_path, capsys, payload, "clean", *given(withheld_id))

    assert code == review_cli.EXIT_FINDINGS_INVALID and needle in err
    assert f"(open: {'none' if settled_first else withheld_id})" in err
    assert len(world.host.posted) == 1 + settled_first


def test_the_same_candidate_withheld_again_gets_another_id(named_world, tmp_path, capsys):
    world = named_world
    ids = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        _, post = _withhold_and_post(world, tmp_path / name, capsys, "plain", "open")
        code, result, err = post("blocking")
        assert code == 0, err
        ids.append(result["withheld"][0]["withheld_id"])

    assert len(set(ids)) == 2 and all(len(item) == len("wh-") + 12 for item in ids)
    assert [item["id"] for item in _open_listing(world, capsys)] == ids


ADD = (
    f"add {CHANGED}:1 RULE-1 category=correctness,reachable=yes,attacker_precondition=none,"
    "confidentiality=full,integrity=full,availability=full,durability=durable "
    "the total is lost"
)
#: A diff with unchanged lines around an added one.
CONTEXT_DIFF = (
    f"diff --git a/{CHANGED} b/{CHANGED}\nindex 1111111..2222222 100644\n"
    f"--- a/{CHANGED}\n+++ b/{CHANGED}\n@@ -1,2 +1,3 @@\n line one\n+line two\n line three\n"
)


def _add_and_post(world, tmp_path, capsys, *records, form="inline", engine="empty", spec=False,
                  edit=None):
    """Run the printed lines up to the post with *records* on the apply line. The
    run raises nothing unless *engine* says otherwise; *edit* changes the judged
    findings before they are staged. Returns ``(payload, applied, post)``."""
    world.env.configure(carrier_mode=engine)
    payload, _ = _print(world, tmp_path, "spec" if spec else "plain", capsys)
    lines = {item["step"]: item["line"] for item in payload["lines"]}
    assert world.execute(lines["run"], capsys)[0] == 0
    apply = lines["apply"]
    if form == "file":
        given = tmp_path / "given-records.txt"
        given.write_text("\n".join(records) + "\n", encoding="utf-8")
        apply += f" --records {shlex.quote(str(given))}"
    else:
        apply += "".join(f" --record {shlex.quote(record)}" for record in records)
    code, applied, err = world.execute(apply, capsys)
    assert code == 0, err
    if edit is not None:
        path = Path(payload["files"]["judged"])
        document = json.loads(path.read_text(encoding="utf-8"))
        edit(document["findings"])
        path.write_text(json.dumps(document), encoding="utf-8")

    def post(status: str, *extra: str):
        assert world.execute(lines["stage_inputs"], capsys)[0] == 0
        line = lines[f"post_{status}"] + "".join(f" {shlex.quote(word)}" for word in extra)
        return world.execute(line, capsys)

    return payload, applied, post


def _fence(world) -> dict:
    return merge_verdict.parse_verdict_block(world.host.last_body)


@pytest.mark.parametrize("form", ["inline", "file"])
def test_an_added_finding_that_blocks_is_posted_marked_and_refuses_the_merge(
    world, tmp_path, capsys, monkeypatch, form
):
    _, applied, post = _add_and_post(world, tmp_path, capsys, ADD, form=form)
    assert [(item["id"], item["message"]) for item in applied["added"]] == [("a1", "the total is lost")]

    refused, _, err = post("clean")

    assert refused == review_cli.EXIT_FINDINGS_INVALID and world.host.posted == [], err

    code, result, err = post("blocking")

    assert code == 0, err
    assert (result["status"], result["verdict_outcome"]) == ("blocking", "BLOCKED")
    body, fence = world.host.last_body, _fence(world)
    assert "the total is lost" in body and "  added by the reviewer" in body
    [evaluated], [opened] = fence["evaluated_findings"], fence["findings_open"]
    assert evaluated["reviewer_added"] is True and fence["fence_schema_version"] == 12
    assert evaluated["facts"]["category"] == "correctness"
    assert opened["rule_id"] == "RULE-1" and opened["fingerprint"].startswith("fp2:")

    merged, printed = _merge_at(world, tmp_path, capsys, world.host.head_sha)

    assert merged == merge_verb.EXIT_GATE_RESULT_BLOCKED, printed

    # A reader that knows the versions before this one refuses the fence.
    schema = json.loads(merge_verdict.verdict_schema_path().read_text(encoding="utf-8"))
    del schema["properties"]["evaluated_findings"]["items"]["properties"]["reviewer_added"]
    schema["properties"]["fence_schema_version"]["enum"] = list(range(1, 12))
    older = tmp_path / "older-schema.json"
    older.write_text(json.dumps(schema), encoding="utf-8")
    monkeypatch.setattr(merge_verdict, "_VERDICT_SCHEMA_PATH", older)
    with pytest.raises(merge_verdict.VerdictMalformedError):
        merge_verdict.parse_verdict_block(body)


#: (id, the facts field, the outcome a requested status ends in)
ADDED_FACTS = [
    ("no-impact", "category=maintainability,confidentiality=none,integrity=none,availability=none",
     "clean", "CLEAN"),
    ("only-the-category", "category=correctness", "blocking", "BLOCKED"),
]


@pytest.mark.parametrize(
    "stated,status,outcome", [r[1:] for r in ADDED_FACTS], ids=[r[0] for r in ADDED_FACTS]
)
def test_the_verdict_of_an_added_finding_comes_from_its_facts(
    world, tmp_path, capsys, stated, status, outcome
):
    _, _, post = _add_and_post(world, tmp_path, capsys, f"add {CHANGED}:1 RULE-1 {stated} m")

    code, result, err = post(status)

    assert code == 0, err
    assert result["verdict_outcome"] == outcome
    merged, printed = _merge_at(world, tmp_path, capsys, world.host.head_sha)
    assert (merged == merge_verb.EXIT_OK) is (outcome == "CLEAN"), printed


#: (id, where the finding is added, what the refusal says, or None when it is posted)
ADDED_PLACES = [
    ("unchanged-line-in-a-hunk", f"{CHANGED}:1", None),
    ("outside-every-hunk", f"{CHANGED}:9", "outside every hunk"),
    ("file-not-in-the-diff", "src/other.py:1", "does not list the file"),
]


@pytest.mark.parametrize(
    "place,needle", [r[1:] for r in ADDED_PLACES], ids=[r[0] for r in ADDED_PLACES]
)
def test_an_added_finding_is_posted_only_on_a_line_the_diff_shows(
    world, tmp_path, capsys, place, needle
):
    world.host.diff = CONTEXT_DIFF
    _, _, post = _add_and_post(world, tmp_path, capsys, f"add {place} RULE-1 category=other m")

    code, _, err = post("blocking")

    if needle is None:
        assert code == 0, err
        assert [f["line"] for f in _fence(world)["evaluated_findings"]] == [1]
    else:
        assert code == review_cli.EXIT_FINDINGS_INVALID and world.host.posted == []
        assert place in err and needle in err


def test_under_a_spec_an_added_finding_takes_its_tag(world, tmp_path, capsys):
    covers = [f"cover {cid} met" for cid in CRITERIA]
    payload, _, post = _add_and_post(
        world, tmp_path, capsys, ADD, "tag a1 out-of-spec", *covers, spec=True
    )
    apply = next(item["line"] for item in payload["lines"] if item["step"] == "apply")
    untagged = apply + "".join(f" --record {shlex.quote(r)}" for r in (ADD, *covers))
    code, _, err = world.execute(untagged, capsys)
    assert code == REFUSED and "added finding(s) a1" in err

    code, _, err = post("blocking")

    assert code == 0, err
    assert "spec tag: out-of-spec" in world.host.last_body
    assert [t["spec_tag"] for t in _fence(world)["spec_tags"]] == ["out-of-spec"]


#: A private added finding: every field occurs nowhere else.
PRIVATE_ADD = (
    "add zz/quietpath.py:999983 ZQRULE category=secrets_exposure,cwe=CWE-99123 zqmessage",
    "withhold a1 open zqreason",
)


@pytest.mark.parametrize("form", ["inline", "file"])
def test_an_added_finding_withheld_as_open_is_only_a_number_until_it_is_settled(
    named_world, tmp_path, capsys, form
):
    world = named_world
    payload, _, post = _add_and_post(
        world, tmp_path, capsys, "drop 0 not a defect", *PRIVATE_ADD, form=form,
        engine="facts_harmless",
    )
    private = [*PRIVATE_TEXTS, "99123", "secrets_exposure"]

    code, result, err = post("blocking")

    assert code == 0, err
    assert (result["status"], result["verdict_outcome"]) == ("blocking", "BLOCKED")
    body, fence = world.host.last_body, _fence(world)
    assert [text for text in private if text in body] == []
    assert "Withheld candidates: 1 (0 dropped, 1 open)" in body
    assert fence["evaluated_findings"] == [] and fence["fence_schema_version"] == 11
    [full] = result["withheld"]
    assert (full["message"], full["reason"], full["facts"]["cwe"]) == (
        "zqmessage", "zqreason", "CWE-99123",
    )
    companion = review_records_root() / world.host.head_sha / f"{result['verified_id']}.private.json"
    assert json.loads(companion.read_text(encoding="utf-8"))["withheld"] == [full]

    merged, printed = _merge_at(world, tmp_path, capsys, world.host.head_sha)

    assert merged == merge_verb.EXIT_GATE_RESULT_BLOCKED
    assert f"comment #{result['verified_id']}" in printed and full["withheld_id"] in printed
    assert [text for text in private if text in printed] == []

    code, _, err = _later_post(
        world, tmp_path, capsys, payload, "clean", (full["withheld_id"], SETTLE_REASON)
    )

    assert code == 0, err
    merged, printed = _merge_at(world, tmp_path, capsys, world.host.head_sha)
    assert merged == merge_verb.EXIT_OK, printed


@pytest.mark.parametrize("category", ["correctness", "injection"])
@pytest.mark.parametrize("raised_by", ["run", "reviewer"])
def test_an_added_finding_is_cleared_as_one_of_the_run_is(
    named_world, tmp_path, capsys, raised_by, category
):
    """With a base policy that classes a category as process record, a clearance
    by the same reviewer ends a finding of it and not one of a security floor
    category, whoever raised it."""
    world = named_world
    record = ADD.replace("category=correctness", f"category={category}")
    # The base names a category as process record, so a clearance can be enough.
    (tmp_path / "gate0").mkdir()
    commit_files(
        gate_repo(tmp_path / "gate0"),
        {PROFILE_PATH: "class: internal\nreview:\n  clearance:\n"
         "    process_record: {categories: [correctness]}\n"},
        "chore: declare a process record category",
    )
    if raised_by == "reviewer":
        payload, _, post = _add_and_post(world, tmp_path, capsys, record)
    else:
        payload, _, post = _add_and_post(
            world, tmp_path, capsys, record,
            edit=lambda findings: findings[0].pop("reviewer_added"),
        )
    code, result, err = post("blocking")
    assert code == 0, err
    [finding_id] = result["open_finding_ids"]

    lines = {item["step"]: item["line"] for item in payload["lines"]}
    assert world.execute(lines["apply"], capsys)[0] == 0
    code, cleared, err = post("clean", "--clear", finding_id, "guarded by the caller, read at head")
    assert code == 0, err
    merged, printed = _merge_at(world, tmp_path, capsys, world.host.head_sha)

    assert cleared["status"] == "clean"
    # The gate takes the clearance for the named category only, and then also
    # past the records of both posts.
    superseded = "superseded by the reviewer's own clearance" in printed
    assert superseded is (category == "correctness"), printed
    expected = {"correctness": merge_verb.EXIT_OK, "injection": merge_verb.EXIT_GATE_RESULT_BLOCKED}
    assert merged == expected[category], printed


def test_the_same_defect_has_one_id_and_fingerprint_whoever_raised_it(world, tmp_path, capsys):
    seen = []
    for name, records, edit in (
        ("run", (), None),
        # A fingerprint written into the file is not the one posted.
        ("added", ("drop 0 r", f"add {CHANGED}:1 R1 category=correctness other words"),
         lambda findings: findings[0].update(fingerprint="fp2:0000000000000000")),
    ):
        (tmp_path / name).mkdir()
        _, _, post = _add_and_post(
            world, tmp_path / name, capsys, *records, engine="facts_serious", edit=edit
        )
        code, _, err = post("blocking")
        assert code == 0, err
        [opened] = _fence(world)["findings_open"]
        seen.append((opened["id"], opened["fingerprint"]))

    assert seen[0] == seen[1]


def test_two_posts_that_share_a_comment_keep_the_entries_of_both(world, tmp_path, capsys):
    results = []
    for number, message in enumerate(("one reading", "another reading")):
        out = tmp_path / str(number)
        out.mkdir()
        payload, _ = _print(world, out, "plain", capsys)
        lines = {item["step"]: item["line"] for item in payload["lines"]}
        assert world.execute(lines["run"], capsys)[0] == 0
        path = Path(payload["files"]["findings"])
        document = json.loads(path.read_text(encoding="utf-8"))
        document["findings"][0]["message"] = message
        path.write_text(json.dumps(document), encoding="utf-8")
        apply = f"{lines['apply']} --record {shlex.quote('withhold 0 dropped r')}"
        for line in (apply, lines["stage_inputs"], lines["post_clean"]):
            code, result, err = world.execute(line, capsys)
            assert code == 0, err
        results.append(result)

    ids = [result["verified_id"] for result in results]
    # GitHub's backend reuses the comment with the same body; Forgejo posts another.
    assert len(world.host.posted) == len(set(ids)) == (1 if world.host.platform == "github" else 2)
    root = review_records_root() / world.host.head_sha
    companions = [root / f"{number}.private.json" for number in sorted(set(ids))]
    held = [
        entry["message"]
        for path in companions
        for entry in json.loads(path.read_text(encoding="utf-8"))["withheld"]
    ]
    assert held == ["one reading", "another reading"]
    assert {stat.S_IMODE(path.stat().st_mode) for path in companions} == {0o600}


@pytest.mark.parametrize(
    "made_before,kept", [(0o750, 0o750), (None, 0o777)], ids=["out-already-there", "out-made-here"]
)
def test_the_work_directory_is_owner_only_and_out_keeps_its_mode(
    world, tmp_path, capsys, made_before, kept
):
    out = tmp_path / "review"
    if made_before is not None:
        out.mkdir()
        os.chmod(out, made_before)
    umask = os.umask(0)

    code, payload, err = world.procedure(out, capsys=capsys)
    os.umask(umask)

    assert code == 0, err
    assert stat.S_IMODE(Path(payload["work_dir"]).stat().st_mode) == 0o700
    assert stat.S_IMODE(out.stat().st_mode) == kept
