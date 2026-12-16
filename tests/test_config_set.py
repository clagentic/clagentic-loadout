"""`clagentic-loadout config set`: key-level writes of the user config file.

Every row drives the real entry point (config_show.verb.main) against a tmp
--config-root; one table covers the success, no-op, check, creation, invalid-file,
bad-pair, identity and secret paths, a second table covers injected faults.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from clagentic_loadout.config_show import set_verb
from clagentic_loadout.config_show import verb as config_verb
from clagentic_loadout.config_show.exits import (
    EXIT_CHECK_CHANGED,
    EXIT_CONFIG_INVALID,
    EXIT_IDENTITY_INVALID,
    EXIT_WRITE_FAILED,
)

SENTINEL = "s3ntinel-not-a-real-value-77"
INITIAL = "credentials:\n  token_command_forgejo: helper --flag\n# kept only in the backup\nwait:\n  patterns: [a, b]\n"
IDENTITY_PAIRS = [
    "identity.provider=environment",
    "identity.environment.agent_var=A",
    "identity.environment.agent_id_var=B",
    "identity.environment.session_id_var=C",
    "identity.environment.roles={agent-a: [builder]}",
]
IDENTITY_KEYS = [pair.split("=", 1)[0] for pair in IDENTITY_PAIRS]


def _identity_with(pair: str) -> list[str]:
    """IDENTITY_PAIRS with the pair for *pair*'s key replaced (a repeated key is refused)."""
    key = pair.split("=", 1)[0]
    return [p for p in IDENTITY_PAIRS if p.split("=", 1)[0] != key] + [pair]


IDENTITY_DOC = {
    "provider": "environment",
    "environment": {"agent_var": "A", "agent_id_var": "B", "session_id_var": "C", "roles": {"agent-a": ["builder"]}},
}
EXPECTED_AFTER_IDENTITY = {
    "credentials": {"token_command_forgejo": "helper --flag"},
    "wait": {"patterns": ["a", "b"]},
    "identity": IDENTITY_DOC,
}
BAD_YAML = "credentials: [unterminated\n"
LIST_TOP = "- one\n- two\n"


def _config(root: Path) -> Path:
    return root / "config.yaml"


def _backup(root: Path) -> Path:
    return root / "config.yaml.bak"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _load(root: Path):
    return yaml.safe_load(_config(root).read_text())


def _snapshot(root: Path):
    out = {}
    for path in (_config(root), _backup(root)):
        out[path.name] = (path.read_bytes(), path.stat().st_mtime_ns) if path.exists() else None
    return out


def _final_identity(root, outs):
    assert _load(root) == EXPECTED_AFTER_IDENTITY
    assert _backup(root).read_bytes() == INITIAL.encode()
    assert _mode(_backup(root)) == 0o600 and _mode(_config(root)) == 0o600
    assert sorted(p.name for p in root.iterdir()) == ["config.yaml", "config.yaml.bak"]


def _final_noop_keeps_backup(root, outs):
    assert _load(root) == EXPECTED_AFTER_IDENTITY
    assert _backup(root).read_bytes() == INITIAL.encode()


def _final_created(root, outs):
    assert _load(root) == {"identity": IDENTITY_DOC}
    assert not _backup(root).exists()
    assert _mode(_config(root)) == 0o600 and _mode(root) == 0o700 and _mode(root.parent) == 0o700


def _final_json(root, outs):
    doc = json.loads(outs[0])
    assert doc == {
        "path": str(_config(root)),
        "path_source": "--config-root",
        "changed": ["wait.patterns", "new.key"],
        "written": True,
        "check": False,
        "backup": str(_backup(root)),
    }


def _final_untouched(root, outs):
    return None


def _final_types(root, outs):
    assert _load(root)["wait"] == {"patterns": ["a", "b"], "flag": True, "count": 3, "text": "true"}


def _final_bool_key(root, outs):
    keys = list(_load(root)["m"])
    assert keys == [True] and type(keys[0]) is bool


# (id, initial text or None, steps, final check). A step is
# (argv, exit code, stdout needles, stderr needles, state unchanged by the step).
ROWS = [
    ("first-apply", INITIAL, [(IDENTITY_PAIRS, 0, IDENTITY_KEYS, [], False)], _final_identity),
    (
        "second-apply-is-a-true-noop",
        INITIAL,
        [(IDENTITY_PAIRS, 0, [], [], False), (IDENTITY_PAIRS, 0, ["nothing changed"], [], True)],
        _final_noop_keeps_backup,
    ),
    (
        "check-reports-change-and-writes-nothing",
        INITIAL,
        [(["--check", *IDENTITY_PAIRS], EXIT_CHECK_CHANGED, IDENTITY_KEYS, [], True)],
        _final_untouched,
    ),
    (
        "check-with-no-difference-exits-zero",
        INITIAL,
        [(IDENTITY_PAIRS, 0, [], [], False), (["--check", *IDENTITY_PAIRS], 0, ["nothing changed"], [], True)],
        _final_noop_keeps_backup,
    ),
    ("absent-file-and-directory-created", None, [(IDENTITY_PAIRS, 0, IDENTITY_KEYS, [], False)], _final_created),
    (
        "json-output",
        INITIAL,
        [(["--json", "wait.patterns=[a, c]", "new.key=1"], 0, [], [], False)],
        None,
    ),
    (
        "yaml-typed-values",
        INITIAL,
        [(["wait.flag=true", "wait.count=3", "wait.text='true'"], 0, ["wait.flag", "wait.count", "wait.text"], [], False)],
        _final_types,
    ),
    ("equal-value-is-a-noop", INITIAL, [(["wait.patterns=[a, b]"], 0, ["nothing changed"], [], True)], _final_untouched),
    ("int-key-vs-bool-key-is-a-change", "m:\n  1: x\n", [(["m={true: x}"], 0, ["m"], [], False)], _final_bool_key),
    ("unparsable-file", BAD_YAML, [(["a.b=1"], EXIT_CONFIG_INVALID, [], ["config.yaml"], True)], _final_untouched),
    ("non-mapping-file", LIST_TOP, [(["a.b=1"], EXIT_CONFIG_INVALID, [], ["config.yaml"], True)], _final_untouched),
    ("pair-without-equals", INITIAL, [(["a.b"], 1, [], ["no '='"], True)], _final_untouched),
    ("empty-key", INITIAL, [(["=1"], 1, [], ["empty KEY"], True)], _final_untouched),
    ("empty-segment", INITIAL, [(["a..b=1"], 1, [], ["'a..b'"], True)], _final_untouched),
    ("value-not-yaml", INITIAL, [(["a.b={x"], 1, [], ["'a.b'"], True)], _final_untouched),
    ("intermediate-not-a-mapping", INITIAL, [(["wait.patterns.x=1"], 1, [], ["'wait.patterns'"], True)], _final_untouched),
    ("identity-unknown-provider", INITIAL, [(["identity.provider=bogus"], EXIT_IDENTITY_INVALID, [], ["identity.provider"], True)], _final_untouched),
    (
        "identity-environment-missing-var",
        INITIAL,
        [(["identity.provider=environment"], EXIT_IDENTITY_INVALID, [], ["identity.environment.agent_var"], True)],
        _final_untouched,
    ),
    (
        "identity-environment-blank-var",
        INITIAL,
        [(_identity_with("identity.environment.agent_var='  '"), EXIT_IDENTITY_INVALID, [], ["identity.environment.agent_var"], True)],
        _final_untouched,
    ),
    (
        "identity-environment-empty-roles",
        INITIAL,
        [(_identity_with("identity.environment.roles={}"), EXIT_IDENTITY_INVALID, [], ["identity.environment.roles"], True)],
        _final_untouched,
    ),
    (
        "identity-roles-entry-not-a-list",
        INITIAL,
        [(_identity_with("identity.environment.roles={agent-a: builder}"), EXIT_IDENTITY_INVALID, [], ["identity.environment.roles"], True)],
        _final_untouched,
    ),
    ("overlapping-keys-refused", INITIAL, [(["a.b=1", f"a={{c: {SENTINEL}}}"], 1, [], ["'a.b'", "'a'"], True)], _final_untouched),
    ("secret-key-plain", INITIAL, [([f"credentials.token_command_forgejo={SENTINEL}"], 0, ["credentials.token_command_forgejo"], [], False)], _final_untouched),
    ("secret-key-check", INITIAL, [(["--check", f"credentials.token_command_forgejo={SENTINEL}"], EXIT_CHECK_CHANGED, ["credentials.token_command_forgejo"], [], True)], _final_untouched),
    ("secret-key-json", INITIAL, [(["--json", f"credentials.token_command_forgejo={SENTINEL}"], 0, ["credentials.token_command_forgejo"], [], False)], _final_untouched),
    ("secret-unowned-section", INITIAL, [([f"other.token={SENTINEL}", "other..x=1"], 1, [], ["'other..x'"], True)], _final_untouched),
    ("secret-in-rejected-identity-value", INITIAL, [([f"identity.provider={SENTINEL}"], EXIT_IDENTITY_INVALID, [], ["identity.provider"], True)], _final_untouched),
    ("secret-in-rejected-identity-roles", INITIAL, [(_identity_with(f"identity.environment.roles={{{SENTINEL}: x}}"), EXIT_IDENTITY_INVALID, [], ["identity.environment.roles"], True)], _final_untouched),
    ("secret-in-unparsable-value", INITIAL, [([f"a.b={{{SENTINEL}"], 1, [], ["'a.b'"], True)], _final_untouched),
]


@pytest.mark.parametrize("row_id,initial,steps,final", ROWS, ids=[r[0] for r in ROWS])
def test_config_set_table(row_id, initial, steps, final, tmp_path, capsys) -> None:
    root = tmp_path / "outer" / "root"
    if initial is not None:
        root.mkdir(parents=True, mode=0o700)
        _config(root).write_text(initial)
        os.chmod(_config(root), 0o644)
    outs = []
    for argv, code, out_needles, err_needles, unchanged in steps:
        before = _snapshot(root) if root.exists() else None
        rc = config_verb.main(["set", *argv, "--config-root", str(root)])
        captured = capsys.readouterr()
        outs.append(captured.out)
        assert rc == code, (rc, captured.err)
        for needle in out_needles:
            assert needle in captured.out
        for needle in err_needles:
            assert needle in captured.err
        if any(SENTINEL in arg for arg in argv):
            assert SENTINEL not in captured.out + captured.err
        if unchanged:
            assert _snapshot(root) == before
    if final is not None:
        final(root, outs)
    else:
        _final_json(root, outs)


# (id, patch target, expected message fragment, file expectation after the failure)
FAULT_ROWS = [
    ("rename-fails", "replace", "write failed", "prior"),
    ("candidate-does-not-parse-to-intent", "candidate", "candidate file", "prior"),
    ("read-back-differs", "readback", "read back", "prior"),
]


@pytest.mark.parametrize("initial", [INITIAL, None], ids=["existing", "absent"])
@pytest.mark.parametrize("row_id,target,fragment,expect", FAULT_ROWS, ids=[r[0] for r in FAULT_ROWS])
def test_config_set_faults(row_id, target, fragment, expect, initial, tmp_path, monkeypatch, capsys) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    if initial is not None:
        _config(root).write_text(initial)
    if target == "replace":
        def refuse(src, dst):
            raise OSError("injected")
        monkeypatch.setattr(set_verb.os, "replace", refuse)
    elif target == "candidate":
        monkeypatch.setattr(set_verb, "load_config_file_strict", lambda path: {"unexpected": 1})
    else:
        real = set_verb.load_user_config_strict
        calls = []

        def differing(config_root=None):
            calls.append(1)
            return real(config_root) if len(calls) == 1 else {"unexpected": 1}
        monkeypatch.setattr(set_verb, "load_user_config_strict", differing)
    rc = config_verb.main(["set", f"wait.token={SENTINEL}", "--config-root", str(root)])
    captured = capsys.readouterr()
    assert rc == EXIT_WRITE_FAILED
    assert fragment in captured.err and str(_config(root)) in captured.err
    assert SENTINEL not in captured.out + captured.err
    if initial is None:
        assert not _config(root).exists()
    else:
        assert _config(root).read_text() == initial
    assert not [p for p in root.iterdir() if p.name.endswith(".tmp")]


def test_help_through_the_installed_entry_point() -> None:
    # `config --version` is refused by the grouped-verb dispatcher before the
    # config parser sees it, so only --help is reachable through the entry point.
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    env = {**os.environ, "PYTHONPATH": src_dir}
    result = subprocess.run(
        [sys.executable, "-m", "clagentic_loadout", "config", "set", "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "KEY=VALUE" in result.stdout
