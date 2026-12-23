"""Staged review inputs: `loadout-review stage-inputs` copies the files a `post` is built
from under fixed names, and `post` reads them only from that set, checked against its
manifest. Run through the real entry points of both verbs, with no stub of either.

Every test here calls each verb as given (`no_post_input_autostage`): the rest of the
suite stages the files a `post` argv names before the post, as the printed review
procedure does."""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from clagentic_loadout.gate_verbs import is_gate_verb
from clagentic_loadout.review import cli as review_cli
from clagentic_loadout.review import staged_inputs
from clagentic_loadout.review.policy_source import PROFILE_PATH
from clagentic_loadout.spec import model
from clagentic_loadout.spec import store as spec_store
from clagentic_loadout.transport import provider_config
from tests._review_cli_support import Env, identity_provider, make_diff
from tests._review_evaluate_support import commit_files, facts
from tests._support.review_host import ReviewHost

pytestmark = pytest.mark.no_post_input_autostage

REPO = "some-owner/some-repo"
CRITERIA = ("ac-1", "ac-2")
JUSTIFICATION = "Only wording in the guide changed; no behaviour is touched."
#: One distinct line per input, so a test can tell which file a posted word came from.
STAGED_REASON = "The guide change alters documented behaviour, staged."
OTHER_TEXT = "text of a file that was never staged"
BLOCKING = facts(confidentiality="full", integrity="full", availability="full")
DOCS_PROFILE = """\
class: internal
review:
  docs_only:
    paths: ["docs/**/*.md", "README.md"]
    depended_on: ["docs/README.md"]
"""


@dataclass
class World:
    env: Env
    host: ReviewHost
    root: Path
    spec_hash: str

    @property
    def staged(self) -> Path:
        """The directory the set for this caller, repository and pull request is staged in."""
        return staged_inputs.staged_inputs_dir("reviewer", REPO, self.host.number)

    def write(self, name: str, document, *, text: bool = False) -> str:
        path = self.root / name
        path.write_text(document if text else json.dumps(document), encoding="utf-8")
        return str(path)

    def inputs(self, reason: str = STAGED_REASON) -> dict[str, tuple[str, str]]:
        """Each staged input: (flag, a valid file for it)."""
        document = {
            "owner": "some-owner", "repo": "some-repo", "pr_number": self.host.number,
            "head_sha": self.host.head_sha,
            "findings": [{
                "file": "docs/guide.md", "line": 3, "rule_id": "R1", "message": "a claim is wrong",
                "spec_tag": "in-spec", "facts": BLOCKING,
            }],
        }
        return {
            "findings": ("--findings", self.write("findings.json", document)),
            # The empty documents differ in their bytes, so each input can be told apart.
            "dropped": ("--dropped", self.write("dropped.json", "[]\n", text=True)),
            "scanner_input": (
                "--scanner-input",
                self.write("scanners.json", {
                    "head_sha": self.host.head_sha,
                    "scanners": [{"scanner": "sast-one", "status": "ran"}],
                }),
            ),
            "spec_coverage": (
                "--spec-coverage",
                self.write("coverage.json", [{"criterion": c, "status": "met"} for c in CRITERIA]),
            ),
            "reject_justification": (
                "--reject-justification-file", self.write("reason.txt", reason + "\n", text=True),
            ),
            "state": ("--state-file", self.write("state.json", "{}\n\n", text=True)),
            "resolved_findings": (
                "--resolved-findings", self.write("resolved.json", "[]\n\n\n", text=True),
            ),
            "withheld": ("--withheld", self.write("withheld.json", "[]\n\n\n\n", text=True)),
        }

    def _main(self, argv, capsys):
        capsys.readouterr()
        code = review_cli.main(
            argv,
            token_provider=self.env.token_provider,
            opener=self.host.opener,
            identity_provider=identity_provider("reviewer"),
            config_root=self.env.cfg,
            run_root=self.env.runs,
        )
        captured = capsys.readouterr()
        lines = [line for line in captured.out.strip().splitlines() if line.startswith("{")]
        return code, (json.loads(lines[-1]) if lines else {}), captured.err

    def stage(self, files: dict[str, tuple[str, str]], capsys, *, only=None):
        flags = [
            part for name, (flag, path) in files.items()
            if only is None or name in only for part in (flag, path)
        ]
        return self._main(
            ["stage-inputs", "--caller", "reviewer", "--repo", REPO, "--pr", str(self.host.number),
             *flags],
            capsys,
        )

    def post(self, capsys, *extra: str):
        return self._main(
            ["post", "--caller", "reviewer", "--repo", REPO, *self.host.platform_args(),
             *self.host.repo_path_args("post", self.env.repo), "--spec-hash", self.spec_hash, *extra],
            capsys,
        )


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    env = Env(tmp_path, seed_profile=False)
    env.base_sha = commit_files(
        env.repo,
        {PROFILE_PATH: DOCS_PROFILE, "docs/guide.md": "guide\n", "docs/README.md": "index\n"},
    )
    host = ReviewHost(
        "github", diff=make_diff({"docs/guide.md": 3}), base_sha=env.base_sha, files=["docs/guide.md"],
    )
    monkeypatch.setenv("STUB_DIR", str(env.stubs))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path / "user-config")
    draft = model.new_draft("planner-role")
    draft["goal"] = "Fix the guide."
    draft["acceptance_criteria"] = [
        {"id": cid, "given": "g", "when": "w", "then": "t"} for cid in CRITERIA
    ]
    draft["docs_only_justification"] = JUSTIFICATION
    sealed = model.seal(draft, head_sha="c" * 40, sealed_at="2026-01-01T00:00:00Z")
    spec_store.write_sealed(spec_store.specs_root(), sealed)
    return World(env, host, tmp_path, sealed.spec_hash)


#: The inputs, each by the flag `post` no longer takes a path for.
INPUT_NAMES = [item.name for item in staged_inputs.INPUTS]


#: Row names that say more than the input's own name.
ROW_IDS = {"reject_justification": "a reject reason is read only from the staged input"}


class TestAPathNamedToPost:
    """A path given to `post` for any staged input is not read and is refused."""

    @pytest.mark.parametrize("name", INPUT_NAMES, ids=lambda name: ROW_IDS.get(name, name))
    def test_a_named_input_is_refused_naming_the_staging_step_and_posts_nothing(
        self, world, capsys, name
    ):
        files = world.inputs()
        # The shape every caller used before inputs were staged: one path per input.
        argv = [part for flag, path in files.values() for part in (flag, path)]
        flag = files[name][0]

        code, _, err = world.post(capsys, *argv)

        assert code == review_cli.EXIT_USAGE
        assert flag in err and staged_inputs.STAGE_COMMAND in err
        assert world.host.requests == [] and world.host.posted == []


#: Where `_record_open` collects (path, bytes) pairs; None while nothing is being watched.
_opened: list[tuple[str, bytes | None]] | None = None


def _record_open(event, args):
    """Audit hook: every file opened by any route (`open`, `os.open`, pathlib)."""
    global _opened
    if event != "open" or _opened is None or isinstance(args[0], int):
        return
    watched, _opened = _opened, None  # the read below opens the file too
    try:
        path = os.fsdecode(args[0])
        data = None
        if os.path.exists(path) and stat.S_ISREG(os.stat(path).st_mode):
            data = Path(path).read_bytes()
        watched.append((path, data))
    finally:
        _opened = watched


sys.addaudithook(_record_open)


class TestPostKeepsTheVerifiedBytesInMemory:
    """Inputs are parsed from the verified bytes: once the staged set is loaded, `post`
    opens no file for any of them, neither the staged one nor a copy."""

    @pytest.mark.parametrize("name", INPUT_NAMES)
    def test_no_file_is_opened_for_an_input_after_the_set_is_loaded(
        self, world, capsys, monkeypatch, name
    ):
        files = world.inputs()
        assert world.stage(files, capsys)[0] == 0
        source = Path(files[name][1])
        data = source.read_bytes()
        load = staged_inputs.load_staged_inputs
        opened: list[tuple[str, bytes | None]] = []

        def load_then_watch(*args, **kwargs):
            global _opened
            inputs = load(*args, **kwargs)
            _opened = opened
            return inputs

        monkeypatch.setattr(staged_inputs, "load_staged_inputs", load_then_watch)
        try:
            code, _, err = world.post(capsys)
        finally:
            global _opened
            _opened = None

        assert code == 0, err
        assert opened, "the watch saw no open at all"
        assert [
            path for path, seen in opened
            if Path(path).name in (name, source.name) or seen == data
        ] == []


class TestStagedInputsArePosted:
    def test_a_staged_set_is_read_from_the_fixed_root_and_posts_as_before(self, world, capsys):
        code, staged, err = world.stage(world.inputs(), capsys)

        assert code == 0, err
        assert staged["result"] == "staged" and Path(staged["directory"]) == world.staged
        assert {entry["name"] for entry in staged["files"]} == set(INPUT_NAMES)
        manifest = json.loads((world.staged / staged_inputs.MANIFEST_NAME).read_text("utf-8"))
        assert set(manifest["files"]) == set(INPUT_NAMES)
        assert (world.staged.stat().st_mode & 0o777) == 0o700
        assert {
            p.stat().st_mode & 0o777 for p in world.staged.iterdir()
        } == {0o600}

        code, result, err = world.post(capsys)

        assert code == 0, err
        assert result["result"] == "posted" and STAGED_REASON in world.host.last_body
        # Consumed like the staged review body: the next post cannot read this one's inputs.
        assert not world.staged.exists()

    def test_the_staged_copy_is_what_is_read_not_the_file_staged_from(self, world, capsys):
        files = world.inputs()
        assert world.stage(files, capsys)[0] == 0
        Path(files["reject_justification"][1]).write_text(OTHER_TEXT + "\n", encoding="utf-8")

        code, _, err = world.post(capsys)

        assert code == 0, err
        assert STAGED_REASON in world.host.last_body and OTHER_TEXT not in world.host.last_body


def _tamper_symlink(world, name):
    target = world.root / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    path = world.staged / name
    path.unlink()
    path.symlink_to(target)


def _tamper_hard_link(world, name):
    other = world.root / "other-copy"
    other.write_bytes((world.staged / name).read_bytes())
    path = world.staged / name
    path.unlink()
    os.link(other, path)


def _tamper_modify(world, name):
    path = world.staged / name
    path.write_bytes(path.read_bytes() + b" ")


def _tamper_remove(world, name):
    (world.staged / name).unlink()


#: How a staged file can change between the stage and the post.
TAMPERS = {
    "symlink": _tamper_symlink,
    "hard-link": _tamper_hard_link,
    "modified": _tamper_modify,
    "removed": _tamper_remove,
}


class TestAStagedSetThatChanged:
    @pytest.mark.parametrize("name", INPUT_NAMES)
    @pytest.mark.parametrize("tamper", TAMPERS)
    def test_it_is_refused_before_posting_naming_the_input(self, world, capsys, name, tamper):
        assert world.stage(world.inputs(), capsys)[0] == 0
        TAMPERS[tamper](world, name)

        code, _, err = world.post(capsys)

        assert code == review_cli.EXIT_INPUT_NOT_STAGED
        assert repr(name) in err and staged_inputs.STAGE_COMMAND in err
        assert world.host.requests == [] and world.host.posted == []

    def test_a_withheld_input_that_is_not_a_list_of_candidates_is_refused(self, world, capsys):
        files = world.inputs()
        files["withheld"] = ("--withheld", world.write("bad.json", [{"file": "a.py"}]))
        assert world.stage(files, capsys)[0] == 0

        code, _, err = world.post(capsys)

        assert code == review_cli.EXIT_FINDINGS_INVALID and "'withheld'" in err
        assert world.host.posted == []

    def test_an_input_that_is_not_listed_in_the_manifest_is_refused(self, world, capsys):
        assert world.stage(world.inputs(), capsys)[0] == 0
        (world.staged / "extra").write_text("{}", encoding="utf-8")

        code, _, err = world.post(capsys)

        assert code == review_cli.EXIT_INPUT_NOT_STAGED and "'extra'" in err
        assert world.host.posted == []

    def test_nothing_staged_is_refused_naming_the_staging_step(self, world, capsys):
        code, _, err = world.post(capsys)

        assert code == review_cli.EXIT_INPUT_NOT_STAGED and staged_inputs.STAGE_COMMAND in err
        assert world.host.requests == [] and world.host.posted == []

    def test_a_set_staged_for_another_pull_request_is_not_read(self, world, capsys):
        assert world.stage(world.inputs(), capsys)[0] == 0
        manifest = world.staged / staged_inputs.MANIFEST_NAME
        data = json.loads(manifest.read_text("utf-8"))
        data["pr"] += 1
        manifest.write_text(json.dumps(data), encoding="utf-8")

        code, _, err = world.post(capsys)

        assert code == review_cli.EXIT_INPUT_NOT_STAGED and "another" in err
        assert world.host.posted == []


def _fifo(world) -> str:
    path = world.root / "pipe"
    os.mkfifo(path)
    return str(path)


#: What cannot be staged: (input, how to make the path named for it).
UNSTAGEABLE = {
    "missing": ("dropped", lambda world: str(world.root / "missing.json")),
    "directory": ("state", lambda world: str(world.root)),
    "fifo": ("dropped", _fifo),
}


class _Blocked(BaseException):
    """Raised by the alarm; not an Exception, so no handler in the verb absorbs it."""


@pytest.fixture
def bounded():
    """Fail, rather than hang the suite, when a verb blocks on a file it opened."""

    def expire(signum, frame):
        raise _Blocked("the verb blocked on a named file")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


class TestStageInputs:
    @pytest.mark.parametrize("row", UNSTAGEABLE)
    def test_a_path_that_cannot_be_staged_stages_nothing(self, world, capsys, bounded, row):
        name, make = UNSTAGEABLE[row]
        files = world.inputs()
        flag = files[name][0]
        files[name] = (flag, make(world))

        code, _, err = world.stage(files, capsys)

        assert code == review_cli.EXIT_REFUSED and flag in err
        assert not world.staged.exists()

    def test_the_findings_are_required(self, world, capsys):
        code, _, err = world.stage(world.inputs(), capsys, only={"dropped"})

        assert code == review_cli.EXIT_REFUSED and "--findings" in err
        assert not world.staged.exists()

    def test_staging_again_replaces_the_whole_set(self, world, capsys):
        assert world.stage(world.inputs(), capsys)[0] == 0
        assert world.stage(world.inputs(), capsys, only={"findings"})[0] == 0

        assert {p.name for p in world.staged.iterdir()} == {
            "findings", staged_inputs.MANIFEST_NAME,
        }

    def test_staging_is_not_a_gate_verb_and_post_is(self):
        assert is_gate_verb(["loadout-review", "post"])
        assert not is_gate_verb(["loadout-review", "stage-inputs"])
