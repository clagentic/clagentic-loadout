"""config show: the effective user config, secret values masked.

One table drives the umbrella CLI entry point against a temp config root; a
second table drives the masking engine per section shape. A guard row fails when
a section loadout reads has no recorded secret-key disposition.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.cli import main as umbrella_main
from clagentic_loadout.config_show import verb as config_verb
from clagentic_loadout.config_show.masking import MASK, mask_section
from clagentic_loadout.config_show.registry import OWNER_MODULES, secret_keys_by_section
from clagentic_loadout.transport import provider_config

PACKAGE = Path(__file__).resolve().parent.parent / "src" / "clagentic_loadout"
FAKE_SECRET = "s3cr3t-fake-value-91"

FULL_CONFIG = f"""\
credentials:
  token_provider_forgejo: command
  token_command_forgejo: my-minter --role builder --key {FAKE_SECRET}
update:
  channel: staging
identity:
  provider: static
  staging_root: /srv/scratch/{{actor_name}}/{{sid}}
mystery:
  note: plain looking text
  nested:
    - {FAKE_SECRET}
"""

ABSENT = None
BAD_YAML = "credentials: [unterminated\n"
LIST_TOP = "- one\n- two\n"
EMPTY = ""

#: (id, file text or None, extra argv, exit code, in stdout, in stderr, absent from both)
CLI_ROWS = [
    (
        "ac1-whole-file",
        FULL_CONFIG,
        [],
        0,
        ["config.yaml", "channel: staging", "/srv/scratch/{actor_name}/{sid}", "credentials.token_command_forgejo",
         "my-minter [MASKED]", "mystery.note", "mystery.nested.0", "token_provider_forgejo: command"],
        [],
        [FAKE_SECRET, "plain looking text"],
    ),
    ("ac3-not-yaml", BAD_YAML, [], 82, [], ["config.yaml", "not valid YAML"], ["{}"]),
    ("ac3-unknown-tag", "credentials: !SECRET_TOKEN value\n", [], 82, [], ["config.yaml", "not valid YAML"], ["SECRET_TOKEN"]),
    ("ac3-top-level-list", LIST_TOP, [], 82, [], ["config.yaml", "not a mapping (found list)"], ["{}"]),
    ("ac3-empty-file", EMPTY, [], 82, [], ["config.yaml", "found empty"], ["{}"]),
    ("ac4-absent", ABSENT, [], 0, ["present: false", "config.yaml"], [], []),
    ("ac5-unknown-section", FULL_CONFIG, ["--section", "nope"], 83, [], ["'nope'", "credentials, update, identity, mystery"], []),
    ("section-of-unowned", FULL_CONFIG, ["--section", "mystery"], 0, ["mystery.note"], [], [FAKE_SECRET, "update"]),
]


def _run(root: Path, text: str | None, extra: list[str], capsys) -> tuple[int, str, str]:
    if text is not None:
        (root / "config.yaml").write_text(text, encoding="utf-8")
    rc = umbrella_main(["config", "show", "--config-root", str(root), *extra])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


@pytest.mark.parametrize("text,extra,code,in_out,in_err,absent", [r[1:] for r in CLI_ROWS], ids=[r[0] for r in CLI_ROWS])
def test_config_show_table(text, extra, code, in_out, in_err, absent, tmp_path, capsys) -> None:
    rc, out, err = _run(tmp_path, text, extra, capsys)
    assert rc == code, (out, err)
    for needle in in_out:
        assert needle in out, f"{needle!r} missing from stdout:\n{out}"
    for needle in in_err:
        assert needle in err, f"{needle!r} missing from stderr:\n{err}"
    for needle in absent:
        assert needle not in out and needle not in err, f"{needle!r} leaked:\n{out}\n{err}"


def test_ac2_json_section_holds_only_that_section(tmp_path, capsys) -> None:
    rc, out, err = _run(tmp_path, FULL_CONFIG, ["--section", "update", "--json"], capsys)
    assert rc == 0, err
    document = json.loads(out)
    assert set(document) == {"path", "path_source", "present", "section", "masked_paths"}
    assert document["section"] == {"update": {"channel": "staging"}}
    assert document["path"] == str(tmp_path / "config.yaml")
    assert document["path_source"] == "--config-root"
    assert document["masked_paths"] == []


def test_json_whole_file_lists_every_masked_path(tmp_path, capsys) -> None:
    rc, out, _ = _run(tmp_path, FULL_CONFIG, ["--json"], capsys)
    assert rc == 0
    document = json.loads(out)
    assert list(document["sections"]) == ["credentials", "update", "identity", "mystery"]
    assert document["masked_paths"] == [
        "credentials.token_command_forgejo",
        "mystery.note",
        "mystery.nested.0",
    ]
    assert FAKE_SECRET not in out


def test_default_root_is_resolved_through_the_shared_resolver(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(provider_config, "DEFAULT_USER_CONFIG_ROOT", tmp_path)
    (tmp_path / "config.yaml").write_text("update:\n  channel: live\n", encoding="utf-8")
    rc = umbrella_main(["config", "show", "--json"])
    document = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert document["path"] == str(provider_config.user_config_path())
    assert document["path_source"] == "default"


def test_yaml_output_keeps_the_files_key_order(tmp_path, capsys) -> None:
    _, out, _ = _run(tmp_path, FULL_CONFIG, [], capsys)
    assert list(yaml.safe_load(out)["sections"]) == ["credentials", "update", "identity", "mystery"]


def test_the_verb_writes_nothing(tmp_path, capsys) -> None:
    (tmp_path / "config.yaml").write_text(FULL_CONFIG, encoding="utf-8")
    before = sorted(p.name for p in tmp_path.iterdir())
    _run(tmp_path, None, [], capsys)
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == FULL_CONFIG


@pytest.mark.parametrize("text", [BAD_YAML, LIST_TOP, EMPTY], ids=["not-yaml", "list", "empty"])
def test_lenient_reader_still_degrades_a_bad_file_to_empty(text, tmp_path) -> None:
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    assert provider_config.load_user_config_section("credentials", config_root=tmp_path) == {}
    with pytest.raises(provider_config.UserConfigError):
        provider_config.load_user_config_strict(tmp_path)


def test_unreadable_path_is_a_user_config_error_exit_82(tmp_path, monkeypatch, capsys) -> None:
    def refuse(self) -> bool:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "exists", refuse)
    rc = umbrella_main(["config", "show", "--config-root", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 82
    assert str(tmp_path / "config.yaml") in err


def test_yaml_error_names_position_not_file_text(tmp_path) -> None:
    (tmp_path / "config.yaml").write_text(f"token: {FAKE_SECRET}\nbad: [oops\n", encoding="utf-8")
    with pytest.raises(provider_config.UserConfigError) as raised:
        provider_config.load_user_config_strict(tmp_path)
    assert FAKE_SECRET not in str(raised.value)
    assert "line" in raised.value.detail


#: (id, section, value, expected masked value, expected masked key paths)
MASK_ROWS = [
    ("unowned-every-leaf", "mystery", {"a": 1, "b": [True, None], "c": {}}, {"a": MASK, "b": [MASK, MASK], "c": {}},
     ["mystery.a", "mystery.b.0", "mystery.b.1"]),
    ("merge-command-string", "merge", {"post_merge_steps": [{"cmd": "deploy --token abc", "description": "d"}]},
     {"post_merge_steps": [{"cmd": f"deploy {MASK}", "description": "d"}]}, ["merge.post_merge_steps.0.cmd"]),
    ("merge-leading-assignment", "merge", {"pre_checks": [{"cmd": "KEY=abc run"}]},
     {"pre_checks": [{"cmd": MASK}]}, ["merge.pre_checks.0.cmd"]),
    ("merge-canary-argv", "merge", {"pre_merge_canary": {"cmd": ["canary", "--key", "abc"], "timeout_seconds": 5}},
     {"pre_merge_canary": {"cmd": ["canary", MASK, MASK], "timeout_seconds": 5}},
     ["merge.pre_merge_canary.cmd.1", "merge.pre_merge_canary.cmd.2"]),
    ("merge-lone-executable", "merge", {"pre_merge_canary": {"cmd": ["canary"]}},
     {"pre_merge_canary": {"cmd": ["canary"]}}, []),
    ("post-merge-env-values", "post_merge_env", {"HOME": "/root", "API": "x"},
     {"HOME": MASK, "API": MASK}, ["post_merge_env.HOME", "post_merge_env.API"]),
    ("push-verify-argv", "push", {"verify": [{"name": "t", "argv": ["pytest", "-k", "x"]}], "contention_check": True},
     {"verify": [{"name": "t", "argv": ["pytest", MASK, MASK]}], "contention_check": True},
     ["push.verify.0.argv.1", "push.verify.0.argv.2"]),
    ("review-carrier", "review", {"profiles": {"r": {"carrier": ["cli", "--k", "v"], "passes": 2}}},
     {"profiles": {"r": {"carrier": ["cli", MASK, MASK], "passes": 2}}},
     ["review.profiles.r.carrier.1", "review.profiles.r.carrier.2"]),
    ("key-name-rule", "identity", {"static": {"api_token": "abc", "actor": "a"}},
     {"static": {"api_token": MASK, "actor": "a"}}, ["identity.static.api_token"]),
    ("key-name-camel-case", "identity",
     {"accessToken": "a", "clientSecret": "b", "dbPassword": "c", "privateKey": "d", "apiKey": "e", "channelName": "f"},
     {"accessToken": MASK, "clientSecret": MASK, "dbPassword": MASK, "privateKey": MASK, "apiKey": MASK,
      "channelName": "f"},
     ["identity.accessToken", "identity.clientSecret", "identity.dbPassword", "identity.privateKey",
      "identity.apiKey"]),
    ("credentials-plain-names", "credentials", {"token_provider_github": "command", "token_command_emits_json_github": True},
     {"token_provider_github": "command", "token_command_emits_json_github": True}, []),
    ("redaction-pass-url", "forgejo", {"base_url": "https://user:hunter2pass@git.example.test/"},
     {"base_url": "https://user:[REDACTED]@git.example.test/"}, ["forgejo.base_url"]),
]


@pytest.mark.parametrize("section,value,expected,paths", [r[1:] for r in MASK_ROWS], ids=[r[0] for r in MASK_ROWS])
def test_mask_table(section, value, expected, paths) -> None:
    owners = secret_keys_by_section()
    masked, masked_paths = mask_section(section, value, owners.get(section))
    assert masked == expected
    assert masked_paths == paths


# ---------------------------------------------------------------------------
# Guard: every section loadout reads has a recorded secret-key disposition.
# ---------------------------------------------------------------------------

_SECTION_NAME_RE = re.compile(r"^(?:[A-Z_]+_)?(?:CONFIG_)?SECTION(?:_[A-Z_]+)?$")
_SECTION_VALUE_RE = re.compile(r"^[a-z][a-z_]*$")


def _assigned(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            yield node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            yield node.target.id, node.value


def sections_read() -> dict[str, str]:
    """Section name -> the first source file naming it, from the section constants and the store kinds."""
    found: dict[str, str] = {}
    for source in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        rel = str(source.relative_to(PACKAGE))
        for name, value in _assigned(tree):
            if (
                _SECTION_NAME_RE.match(name)
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and _SECTION_VALUE_RE.match(value.value)
            ):
                found.setdefault(value.value, rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "section" and isinstance(node.value, ast.Constant):
                found.setdefault(node.value.value, rel)
    return found


def test_every_section_loadout_reads_has_a_recorded_disposition() -> None:
    recorded = secret_keys_by_section()
    missing = {name: src for name, src in sections_read().items() if name not in recorded}
    assert not missing, f"sections read with no CONFIG_SECRET_KEYS disposition: {missing}"


def test_the_guard_finds_the_known_sections() -> None:
    assert {"credentials", "update", "merge", "post_merge_env", "checks", "session_profile"} <= set(sections_read())


def test_every_declaring_module_is_listed_as_an_owner() -> None:
    declaring = set()
    for source in PACKAGE.rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        if any(name == "CONFIG_SECRET_KEYS" for name, _ in _assigned(tree)):
            declaring.add(".".join(source.relative_to(PACKAGE).with_suffix("").parts))
    assert declaring == set(OWNER_MODULES)


def test_every_recorded_disposition_gives_a_reason() -> None:
    for name, keys in secret_keys_by_section().items():
        assert keys.reason.strip(), name


def test_help_and_version_reach_the_verb(capsys) -> None:
    assert config_verb.main(["--help"]) == 0
    assert "show" in capsys.readouterr().out
    assert config_verb.main(["show", "--help"]) == 0
    assert "--section" in capsys.readouterr().out
