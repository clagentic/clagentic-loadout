"""The issue lookup: the setting, the command's answer, and what the push and
the merge do with it. The command is a small script; the hosts are fakes."""

from __future__ import annotations

import io
import json
import re
import sys
import urllib.error
from pathlib import Path

import pytest
import yaml

from clagentic_loadout import issue_lookup
from clagentic_loadout.merge import issue_link_step
from clagentic_loadout.merge import verb as merge_verb
from clagentic_loadout.push import verb as push_verb
from clagentic_loadout.push.issue_link import RepoRef
from clagentic_loadout.transport import provider_config
from tests._support.fakes import RecordingTokenProvider, json_resp
from tests._support.merge_verb import AllowingAuthorityProvider, base_args
from tests._support.platform_openers import forgejo_opener, github_opener
from tests._support.push_verb import git, repo_with_remote, run_main, use_local_fetch_url  # noqa: F401

SLUG = "some-owner/some-repo"
FORGE = "http://git-host.example.com"
TOKEN = "tok-123"
PLATFORMS = ("forgejo", "github")

SCRIPT = """\
import json, os, sys, time
plan = json.load(open(sys.argv[1]))
with open(plan["log"], "a") as log:
    log.write(json.dumps({"args": sys.argv[2:], "cwd": os.getcwd(),
                          "LEAK": os.environ.get("LEAK"), "KEPT": os.environ.get("KEPT")}) + "\\n")
time.sleep(plan.get("sleep", 0))
sys.stdout.write(plan.get("stdout", ""))
sys.stderr.write("OUTPUT-NOT-TO-SHOW")
sys.exit(plan.get("exit", 0))
"""


def answer(value) -> dict:
    return {"stdout": json.dumps({"item": {"issue": value}})}


class Lookup:
    """The user config of one test and the script its lookup runs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config.yaml"
        self.log = root / "calls.log"
        self.script = root / "work_items.py"
        self.script.write_text(SCRIPT)
        self.plan = root / "plan.json"

    def section(self, **overrides) -> dict:
        section = {
            "command": [sys.executable, str(self.script), str(self.plan), "{task_id}", "--HIDDEN-ARGUMENT"],
            "field": "item.issue",
        }
        section.update(overrides)
        return section

    def answers(self, plan: dict | None, **overrides) -> None:
        """Turn the lookup on with *plan*; None leaves it off."""
        if plan is None:
            return
        self.plan.write_text(json.dumps({**plan, "log": str(self.log)}))
        self.config.write_text(yaml.safe_dump({"issue_lookup": self.section(**overrides)}))

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def lookup(tmp_path, monkeypatch) -> Lookup:
    root = tmp_path / "lookup-config"
    root.mkdir()
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", root)
    monkeypatch.setattr(issue_link_step, "LOOKUP_PAUSE_SECONDS", 0)
    return Lookup(root)


# -- the command and its answer ---------------------------------------------

ANSWERS = [
    ("number", answer(12), "issue", 12),
    ("hash", answer("#12"), "issue", 12),
    ("slug", answer(f"{SLUG}#12"), "issue", 12),
    ("prefix", answer("forgejo:12"), "issue", 12),
    ("prefix-slug", answer(f"forgejo:{SLUG}#12"), "issue", 12),
    ("address", answer(f"{FORGE}/{SLUG}/issues/12"), "issue", 12),
    ("null", answer(None), "no_issue", None),
    ("empty", answer(""), "no_issue", None),
    ("other-repository", answer("other-owner/other-repo#3"), "other_repository", None),
    ("other-platform", answer("github:3"), "other_repository", None),
    ("other-host", answer(f"https://elsewhere.example.com/{SLUG}/issues/3"), "other_repository", None),
    ("exit", {"exit": 3}, "lookup_failed", "exited 3"),
    ("timeout", {"sleep": 30}, "lookup_failed", "did not finish"),
    ("not-json", {"stdout": "OUTPUT-NOT-TO-SHOW"}, "lookup_failed", "no JSON object"),
    ("not-an-object", {"stdout": "[12]"}, "lookup_failed", "no JSON object"),
    ("no-field", {"stdout": '{"item": {}}'}, "lookup_failed", "no field 'item.issue'"),
    ("word", answer("soon"), "lookup_failed", "holds no issue"),
    ("boolean", answer(True), "lookup_failed", "holds no issue"),
    ("zero", answer(0), "lookup_failed", "holds no issue"),
    ("too-long", answer(10**12), "lookup_failed", "holds no issue"),
    ("too-long-text", answer("#1000000000000"), "lookup_failed", "holds no issue"),
]


@pytest.mark.parametrize("name, plan, status, detail", ANSWERS, ids=[row[0] for row in ANSWERS])
def test_the_answer(lookup, name, plan, status, detail):
    lookup.answers(plan, **({"timeout_seconds": 0.5} if name == "timeout" else {}))
    repo = RepoRef("forgejo", "some-owner", "some-repo", FORGE)

    found = issue_lookup.find_issue(issue_lookup.load_settings(), "WI-7", repo)

    assert found.status == status
    if status == "lookup_failed":
        assert detail in found.reason
        assert not any(text in found.reason for text in ("HIDDEN-ARGUMENT", "OUTPUT-NOT-TO-SHOW", "WI-7"))
    else:
        assert found.issue == detail


def test_the_command_runs_outside_the_checkout_and_never_sees_the_token(lookup, monkeypatch, tmp_path):
    monkeypatch.setenv("LEAK", f"Bearer {TOKEN}")
    monkeypatch.setenv("KEPT", "own-setting")
    monkeypatch.chdir(tmp_path)
    lookup.answers(answer(1))

    issue_lookup.find_issue(
        issue_lookup.load_settings(), "WI-7", RepoRef("forgejo", "some-owner", "some-repo", FORGE),
        hidden=(TOKEN,),
    )

    (call,) = lookup.calls()
    assert call["args"] == ["WI-7", "--HIDDEN-ARGUMENT"]
    assert (call["LEAK"], call["KEPT"]) == (None, "own-setting")
    assert Path(call["cwd"]) != tmp_path


COMMAND = ["work-items", "show", "{task_id}"]
SETTINGS = [
    ("no-file", None, None),
    ("empty-file", "", None),
    ("no-section", "other: {}\n", None),
    ("null", "issue_lookup: null\n", None),
    ("empty-mapping", "issue_lookup: {}\n", None),
    ("word", "issue_lookup: 'off'\n", "must be a mapping"),
    ("does-not-parse", "issue_lookup: [\n", "not valid YAML"),
    ("no-such-date", "issue_lookup: {field: 2026-02-30}\n", "a value in it cannot be read"),
    ("broken-quoted", "'issue_lookup': [\n", "not valid YAML"),
    ("broken-without-section", "other: [\n", None),
    ("broken-only-mentions-it", "# issue_lookup\nother: [\n", None),
    ("no-such-date-without-section", "other: 2026-02-30\n", None),
    ("not-text", b"issue_lookup: \xff\n", None),
    ("unknown-key", {"command": COMMAND, "field": "a", "fields": "a"}, "unknown keys"),
    ("command-string", {"command": "work-items {task_id}", "field": "a"}, "issue_lookup.command"),
    ("no-placeholder", {"command": ["work-items"], "field": "a"}, "issue_lookup.command"),
    ("placeholder-first", {"command": ["{task_id}"], "field": "a"}, "issue_lookup.command"),
    ("no-field", {"command": COMMAND}, "issue_lookup.field"),
    ("too-long", {"command": COMMAND, "field": "a", "timeout_seconds": 61}, "issue_lookup.timeout_seconds"),
]


@pytest.mark.parametrize("name, content, refused", SETTINGS, ids=[row[0] for row in SETTINGS])
def test_the_setting(lookup, name, content, refused):
    if isinstance(content, dict):
        content = yaml.safe_dump({"issue_lookup": content})
    if isinstance(content, bytes):
        lookup.config.write_bytes(content)
    elif content is not None:
        lookup.config.write_text(content)

    if refused is None:
        assert issue_lookup.load_settings() is None
    else:
        with pytest.raises(issue_lookup.LookupFailed, match=re.escape(refused)):
            issue_lookup.load_settings()


WORK_ITEMS = [
    (("WI-7", "WI-8"), "Task: WI-9\n", "WI-7"),
    ((None, "WI-8"), "Task: WI-9\n", "WI-8"),
    ((None, None), "text\nTASK: WI-9\n", "WI-9"),
    ((None, None), "no line", None),
    (("-flag", "WI-8"), "", None),
    (("two words", None), "", None),
    (("a;b", None), "", None),
    (("x" * 129, None), "", None),
    (("owner/repo#4_a.b", None), "", "owner/repo#4_a.b"),
]


@pytest.mark.parametrize("sources, body, expected", WORK_ITEMS)
def test_the_work_item(sources, body, expected):
    assert issue_lookup.choose_work_item(*sources, body=body) == expected


def test_a_repository_config_the_parser_cannot_build_is_passed_over(tmp_path):
    config = tmp_path / ".clagentic" / "loadout" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("issue_lookup: 2026-02-30\n")

    assert issue_lookup.repo_config_warnings(tmp_path) == []


@pytest.mark.parametrize("build_parser", [push_verb._build_arg_parser, merge_verb._build_arg_parser])
@pytest.mark.parametrize("number", ["0", "1000000000000", "#5"])
def test_issue_takes_only_a_number_that_is_read_back(build_parser, number):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--platform", "github", "--repo", "o/r", "--pr", "1", f"--issue={number}"])


# -- loadout-push -------------------------------------------------------------


class PushHost:
    """One pull request of either platform: create, list, read and update."""

    def __init__(self, *, body: str | None = None) -> None:
        self.body = body
        self.writes: list[str] = []
        self.calls: list[str] = []

    def __call__(self, req, timeout=15):
        method, url = req.get_method(), req.full_url
        self.calls.append(f"{method} {url}")
        sent = json.loads(req.data) if req.data else {}
        if method == "POST" and url.endswith("/pulls"):
            self.body = sent["body"]
            return json_resp(201, {"number": 7})
        if method == "GET" and "/pulls?" in url:
            return json_resp(200, [{
                "number": 7,
                "head": {"ref": "feature", "repo": {"full_name": SLUG}},
                "base": {"ref": "main"},
            }])
        if method == "GET" and url.endswith("/pulls/7"):
            return json_resp(200, {"number": 7, "body": self.body, "head": {"sha": "a" * 40}})
        if method == "PATCH" and url.endswith("/pulls/7"):
            if "body" in sent:
                self.body = sent["body"]
                self.writes.append(sent["body"])
            return json_resp(200 if "api.github.com" in url else 201, {"number": 7})
        raise AssertionError(f"unexpected: {method} {url}")


LINKED = "What changed.\n\nCloses #12\n"

#: (name, argv after the common part, body sent, body on the host before,
#:  lookup plan, body on the host after, issue_link status)
PUSHES = [
    ("opened", ["--title", "feat: x", "--issue-task", "WI-7"], "What changed.", None,
     answer(12), LINKED, "added"),
    ("opened-by-task-id", ["--title", "feat: x", "--task-id", "WI-7"], "What changed.", None,
     answer(12), "What changed.\n\nTask: WI-7\n\nCloses #12\n", "added"),
    ("linked-already", ["--title", "feat: x", "--issue-task", "WI-7"], "fixes: " + SLUG + "#12", None,
     answer(12), "fixes: " + SLUG + "#12", "present"),
    ("no-issue", ["--title", "feat: x", "--issue-task", "WI-7"], "What changed.", None,
     answer(None), "What changed.", "no_issue"),
    ("failed", ["--title", "feat: x", "--issue-task", "WI-7"], "What changed.", None,
     {"exit": 3}, "What changed.", "lookup_failed"),
    ("not-named", ["--title", "feat: x"], "What changed.", None,
     answer(12), "What changed.", "no_work_item"),
    ("off", ["--title", "feat: x", "--issue-task", "WI-7"], "What changed.", None,
     None, "What changed.", None),
    ("by-number", ["--title", "feat: x", "--issue", "12"], "Resolves #12", None,
     {"exit": 3}, "Resolves #12", "present"),
    ("pushed-onto", ["--issue-task", "WI-7"], None, "What changed.\n",
     answer(12), LINKED, "added"),
    ("by-number-unusable", ["--issue", "12"], None, "What changed.\n",
     "issue_lookup: {command: []}\n", LINKED, "added"),
    ("pushed-onto-off", ["--issue-task", "WI-7"], None, "What changed.\n",
     None, "What changed.\n", None),
    ("title-changed", ["--update-pr", "--pr", "7", "--title", "feat: y"], None, "What changed.\n\nTask: WI-7\n",
     answer(12), "What changed.\n\nTask: WI-7\n\nCloses #12\n", "added"),
    ("body-replaced", ["--update-pr", "--pr", "7", "--replace-body", "--issue-task", "WI-7"], "What changed.",
     "Old.", answer(12), LINKED, "added"),
    ("body-appended", ["--update-pr", "--pr", "7", "--append-body", "--issue-task", "WI-7"], "More.",
     "Closes #12", answer(12), "Closes #12\n\nMore.", "present"),
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize(
    "name, argv, sent, before, plan, after, status", PUSHES, ids=[row[0] for row in PUSHES]
)
def test_push(
    lookup, repo_with_remote, monkeypatch, capsys, platform,  # noqa: F811
    name, argv, sent, before, plan, after, status,
):
    repo, remote = repo_with_remote
    if isinstance(plan, str):
        lookup.config.write_text(plan)
    else:
        lookup.answers(plan)
    common = ["--caller", "builder", "--platform", platform, "--repo-path", str(repo), "--repo", SLUG]
    if platform == "github":
        use_local_fetch_url(repo, remote)
    if sent is not None:
        common.append("--body-stdin")
    host = PushHost(body=before)

    code = run_main(
        [*common, *argv], token_provider=RecordingTokenProvider(), opener=host, monkeypatch=monkeypatch,
        stdin_text=json.dumps({"body": sent}) if sent is not None else None,
    )

    out, err = capsys.readouterr()
    assert code == 0, err
    assert host.body == after
    result = json.loads(out.strip().splitlines()[-1])
    assert result.get("issue_link", {}).get("status") == status
    assert "WI-7" not in host.body or "Task: WI-7" in host.body
    assert "WI-7" not in git(["log", "--all", "--format=%B"], repo).stdout
    assert "HIDDEN-ARGUMENT" not in out + err and "OUTPUT-NOT-TO-SHOW" not in out + err
    if status is None:
        assert not any(text in err for text in ("issue lookup", "closing link", "work item"))
    if status is None or name == "by-number":
        assert not lookup.calls()
    if status == "added":
        assert result["issue_link"]["issue"] == 12


def test_a_repositorys_own_section_is_warned_about_and_never_run(
    lookup, repo_with_remote, monkeypatch, capsys  # noqa: F811
):
    repo, _remote = repo_with_remote
    config = repo / ".clagentic" / "loadout" / "config.yaml"
    config.parent.mkdir(parents=True)
    lookup.plan.write_text(json.dumps({**answer(12), "log": str(lookup.log)}))
    config.write_text(yaml.safe_dump({"issue_lookup": lookup.section()}))
    host = PushHost()

    code = run_main(
        ["--caller", "builder", "--platform", "forgejo", "--repo-path", str(repo), "--title", "feat: x",
         "--body-stdin", "--issue-task", "WI-7"],
        token_provider=RecordingTokenProvider(), opener=host, monkeypatch=monkeypatch,
        stdin_text=json.dumps({"body": "What changed."}),
    )

    err = capsys.readouterr().err
    assert code == 0, err
    assert "only the user-level config is." in err
    assert not lookup.calls() and host.body == "What changed."


# -- loadout-merge --------------------------------------------------------------


class MergeHost:
    """A platform's fake host, with a pull request body that can be rewritten."""

    def __init__(self, platform: str, body: str, *, refuse_write: bool = False, moved=None):
        pr_info = {"head": {"sha": "a" * 40}, "title": "feat: a change"}
        self.inner = (forgejo_opener if platform == "forgejo" else github_opener)(pr_info=pr_info)
        self.body = body
        self.refuse_write = refuse_write
        #: A predicate of this host: true once the head has moved.
        self.moved = moved
        self.writes = 0
        self.merged = False
        self.comments: list[str] = []

    def __call__(self, req, timeout=30):
        method, url = req.get_method(), req.full_url
        if method == "PATCH":
            if self.refuse_write:
                raise urllib.error.HTTPError(url, 403, "err", {}, io.BytesIO(b'{"message": "no"}'))
            self.body = json.loads(req.data)["body"]
            self.writes += 1
            return json_resp(200 if "api.github.com" in url else 201, {})
        if method in ("POST", "PUT") and url.endswith("/merge"):
            self.merged = True
        if method == "POST" and url.endswith("/comments"):
            self.comments.append(json.loads(req.data)["body"])
        response = self.inner(req, timeout=timeout)
        if method == "GET" and re.search(r"/pulls/1$", url):
            payload = {**json.loads(response.read()), "body": self.body}
            if self.moved and self.moved(self):
                payload["head"] = {"sha": "c" * 40}
            return json_resp(200, payload)
        return response


TASKED = "What changed.\n\nTask: WI-7\n"
CLOSED = TASKED + "\nCloses #12\n"

#: (name, body, extra argv, lookup plan, exit, body afterwards, lookups made, text)
MERGES = [
    ("added", TASKED, [], answer(12), 0, CLOSED, 1, "closing link was added"),
    ("present", CLOSED, [], answer(12), 0, CLOSED, 1, "holds the closing link"),
    ("named-by-option", "Text.", ["--issue-task", "WI-7"], answer(12), 0, "Text.\n\nCloses #12\n", 1, "#12"),
    ("no-issue", TASKED, [], answer(None), 0, TASKED, 1, "has no issue"),
    ("other-repository", TASKED, [], answer("o/r#3"), 0, TASKED, 1, "another repository"),
    ("lookup-fails", TASKED, [], {"exit": 3}, 41, TASKED, 3, "--issue"),
    ("not-named", "Text.", [], answer(12), 41, "Text.", 0, "--issue-task <id>, or with --issue none"),
    ("refused-shape", TASKED, ["--issue-task", "two words"], answer(12), 41, TASKED, 0, "--issue none"),
    ("by-hand", "Text.", ["--issue", "12"], {"exit": 3}, 0, "Text.\n\nCloses #12\n", 0, "--issue 12"),
    ("by-hand-off", "Text.", ["--issue", "12"], None, 0, "Text.\n\nCloses #12\n", 0, "--issue 12"),
    ("by-hand-none", "Text.", ["--issue", "none"], {"exit": 3}, 0, "Text.", 0, "--issue none"),
    ("report-only", TASKED, ["--report-only"], answer(12), 0, TASKED, 1, "would add 'Closes #12'"),
    ("report-only-fails", TASKED, ["--report-only"], {"exit": 3}, 41, TASKED, 3, "can be run again"),
    ("off", "Text.", [], None, 0, "Text.", 0, ""),
]


def _merge(platform: str, host: MergeHost, argv: list[str]) -> int:
    return merge_verb.main(
        [*base_args(**{"--platform": platform}), *argv],
        token_provider=RecordingTokenProvider(),
        authority_provider=AllowingAuthorityProvider(),
        opener=host,
    )


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize(
    "name, body, argv, plan, exit_code, after, lookups, text", MERGES, ids=[row[0] for row in MERGES]
)
def test_merge(lookup, capsys, platform, name, body, argv, plan, exit_code, after, lookups, text):
    lookup.answers(plan)
    host = MergeHost(platform, body)

    code = _merge(platform, host, argv)

    out, err = capsys.readouterr()
    said = out + err + "".join(host.comments)
    assert code == exit_code, err
    assert host.body == after
    assert host.merged is (exit_code == 0 and "--report-only" not in argv)
    assert len(lookup.calls()) == lookups
    assert text in said
    assert "two words" not in "".join(host.comments) and "HIDDEN-ARGUMENT" not in said
    if "WI-7" in argv:
        assert "WI-7" not in host.body + "".join(host.comments)
    if name == "off":
        assert "closing link" not in said and "Issue" not in said
    if name.startswith("by-hand"):
        assert "Issue given by hand" in host.comments[0]


def _written(host: MergeHost, lookup: Lookup) -> bool:
    return bool(host.writes)


def _looked_up(host: MergeHost, lookup: Lookup) -> bool:
    return bool(lookup.calls())


#: (name, lookup plan or config text, refuse the write, when the head moves,
#:  exit, writes, text)
STOPS = [
    ("write-refused", answer(12), True, None, 41, 0, "could not be written"),
    ("head-moved-by-the-write", answer(12), False, _written, 23, 1, "the gates judged"),
    ("head-moved-before-the-write", answer(12), False, _looked_up, 23, 0, "the gates judged"),
    ("head-moved-no-issue", answer(None), False, _looked_up, 23, 0, "the gates judged"),
    ("head-moved-other-repository", answer("o/r#3"), False, _looked_up, 23, 0, "the gates judged"),
    ("unusable-setting", "issue_lookup: {command: []}\n", False, None, 41, 0, "issue_lookup.command"),
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize(
    "name, plan, refuse_write, moves, exit_code, writes, text", STOPS, ids=[row[0] for row in STOPS]
)
def test_merge_stops(lookup, capsys, platform, name, plan, refuse_write, moves, exit_code, writes, text):
    if isinstance(plan, str):
        lookup.config.write_text(plan)
    else:
        lookup.answers(plan)
    host = MergeHost(
        platform, TASKED, refuse_write=refuse_write,
        moved=(lambda host: moves(host, lookup)) if moves else None,
    )

    code = _merge(platform, host, [])

    err = capsys.readouterr().err
    assert code == exit_code, err
    assert not host.merged and host.writes == writes and text in err
