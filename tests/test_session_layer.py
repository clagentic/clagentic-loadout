"""`loadout-session layer`: the built settings layer, through the verb's real entry
point with a synthetic user-level config. Synthetic names (*.test) and RFC 5737
addresses only."""

from __future__ import annotations

import copy
import json
import stat

import pytest
import yaml

from clagentic_loadout.session.verb import (
    EXIT_CONFIG_INVALID,
    EXIT_OK,
    main,
)

LOCAL = "192.0.2.10"
OTHER = "192.0.2.20"
HOSTS = {
    "api.example.test": [LOCAL],
    "git.example.test": [OTHER],
    "twin.example.test": [LOCAL],
    "multi.example.test": [LOCAL, "192.0.2.11"],
}


def _resolver(host: str) -> list[str]:
    if host not in HOSTS:
        raise OSError("name not known")
    return HOSTS[host]


def _is_local(address: str) -> bool:
    return address == LOCAL


def _refusing_local(_address):
    raise AssertionError("must not bind-test an address without interface visibility")


def _unresolvable(_host):
    raise OSError("name not known")


def _refusing_resolver(_host):
    raise AssertionError("must not resolve without interface visibility")


BASE = {
    "scratch_root": "/srv/scratch/{role}",
    "hosts": ["api.example.test:443"],
    "credential_paths": ["/etc/example/shared.env"],
    "mcp_servers": ["notes"],
    "roles": {
        "role-a": {
            "hosts": ["git.example.test:443"],
            "credential_paths": ["/etc/example/role-a.env"],
            "mcp_servers": ["tickets"],
        }
    },
}


def run_layer(
    tmp_path, capsys, section, *extra, role="role-a", resolver=_resolver, review=None, visible=True
):
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    doc = {} if section is None else {"session_profile": section}
    if review is not None:
        doc["review"] = {"profiles": review}
    (cfg / "config.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    rc = main(
        ["layer", "--role", role, *extra],
        config_root=cfg,
        runtime_base=tmp_path / "rt",
        resolver=resolver,
        is_local=_is_local if visible else _refusing_local,
        has_visibility=lambda: visible,
    )
    out = capsys.readouterr()
    return rc, out.out, out.err


def built(tmp_path, capsys, section=None, **kw):
    rc, out, err = run_layer(tmp_path, capsys, copy.deepcopy(BASE if section is None else section), **kw)
    assert rc == EXIT_OK, err
    return json.loads(out), err


def test_layer_holds_every_emitted_key(tmp_path, capsys):
    layer, _ = built(tmp_path, capsys)
    sandbox, perms = layer["sandbox"], layer["permissions"]
    assert sandbox["enabled"] is True
    assert sandbox["autoAllowBashIfSandboxed"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["enableWeakerNestedSandbox"] is False
    assert sandbox["network"]["allowedDomains"] == [
        "api.example.test:443",
        "git.example.test:443",
        f"{LOCAL}:443",
    ]
    assert sandbox["filesystem"]["denyRead"] == ["/etc/example/shared.env", "/etc/example/role-a.env"]
    assert perms["defaultMode"] == "acceptEdits"
    assert perms["additionalDirectories"] == ["/srv/scratch/role-a"]
    assert sandbox["excludedCommands"] == GATE_EXCLUDED
    assert perms["allow"] == [
        "WebFetch(domain:api.example.test)",
        "WebFetch(domain:git.example.test)",
        "mcp__notes",
        "mcp__tickets",
        *GATE_ALLOW,
    ]
    assert perms["deny"] == [
        "Read(//etc/example/shared.env)",
        "Edit(//etc/example/shared.env)",
        "Read(//etc/example/role-a.env)",
        "Edit(//etc/example/role-a.env)",
    ]


GATE_PREFIXES = [
    "clagentic-loadout test run",
    "clagentic-loadout lint run",
    "clagentic-loadout build run",
    "clagentic-loadout push",
    "loadout-push",
    "loadout-review post",
    "loadout-review-post",
]
GATE_EXCLUDED = [f"{prefix} *" for prefix in GATE_PREFIXES]
GATE_ALLOW = [f"Bash({prefix} *)" for prefix in GATE_PREFIXES]


@pytest.mark.parametrize("role", ["role-a", "builder", "project-orchestrator", "reviewer", "unlisted-role"])
def test_every_layer_excludes_and_allows_exactly_the_gate_store_verbs(tmp_path, capsys, role):
    layer, _ = built(tmp_path, capsys, role=role)
    # Role-independent and exact: the only Bash allow rules are the gate-store verbs,
    # and no role-keyed or other command is excluded.
    assert layer["sandbox"]["excludedCommands"] == GATE_EXCLUDED
    assert [r for r in layer["permissions"]["allow"] if r.startswith("Bash")] == GATE_ALLOW


@pytest.mark.parametrize(
    "shared,role_list,role,prefixes",
    [
        (["tool-a ipc"], ["tool-b"], "role-a", ["tool-a ipc", "tool-b"]),
        (["tool-a ipc"], ["tool-b"], "role-z", ["tool-a ipc"]),
        (None, None, "role-a", []),
        (["tool-a ipc", "tool-a ipc"], ["tool-a ipc", "loadout-push"], "role-a", ["tool-a ipc"]),
    ],
    ids=["shared-and-role", "other-role-shared-only", "absent-key", "duplicates"],
)
def test_socket_commands_join_the_gate_verbs_in_both_lists(
    tmp_path, capsys, shared, role_list, role, prefixes
):
    section = copy.deepcopy(BASE)
    if shared is not None:
        section["socket_commands"] = shared
        section["roles"]["role-a"]["socket_commands"] = role_list
    layer, _ = built(tmp_path, capsys, section, role=role)
    assert layer["sandbox"]["excludedCommands"] == GATE_EXCLUDED + [f"{p} *" for p in prefixes]
    bash = [r for r in layer["permissions"]["allow"] if r.startswith("Bash")]
    assert bash == GATE_ALLOW + [f"Bash({p} *)" for p in prefixes]


@pytest.mark.parametrize("role", ["builder", "project-orchestrator", "planner"])
def test_no_layer_grants_the_gate_stores_or_the_sandbox_output_root(tmp_path, capsys, role):
    layer, _ = built(tmp_path, capsys, role=role)
    cfg = tmp_path / "cfg"
    forbidden = [
        cfg / "state" / "test-reports",
        cfg / "state" / "check-reports",
        cfg / "state" / "verdict-records",
        cfg / "state" / "review-records",
        cfg / "state" / "review-evidence",
        cfg / "state" / "sandbox-runs",
    ]
    granted = layer["permissions"]["additionalDirectories"]
    for root in forbidden:
        assert not any(d == str(root) or d.startswith(f"{root}/") for d in granted), (root, granted)


def _credential_forms(layer):
    deny_read = layer["sandbox"]["filesystem"]["denyRead"]
    deny = layer["permissions"]["deny"]
    reads = [r[len("Read(/") : -1] for r in deny if r.startswith("Read(")]
    edits = [r[len("Edit(/") : -1] for r in deny if r.startswith("Edit(")]
    return deny_read, reads, edits


def _host_forms(layer):
    allowed = layer["sandbox"]["network"]["allowedDomains"]
    fetched = [
        r[len("WebFetch(domain:") : -1]
        for r in layer["permissions"]["allow"]
        if r.startswith("WebFetch(")
    ]
    return allowed, fetched


@pytest.mark.parametrize("extra", ["/etc/example/added.env", "/var/lib/example/key.pem"])
def test_credential_path_added_to_config_reaches_all_three_forms(tmp_path, capsys, extra):
    section = copy.deepcopy(BASE)
    section["credential_paths"].append(extra)
    layer, _ = built(tmp_path, capsys, section)
    deny_read, reads, edits = _credential_forms(layer)
    assert extra in deny_read
    assert f"Read(/{extra})" in layer["permissions"]["deny"]
    assert f"Edit(/{extra})" in layer["permissions"]["deny"]
    assert set(deny_read) == set(reads) == set(edits)


TOOL_ONLY = "/etc/example/tool-only.env"
TOOL_ONLY_ROLE = "/etc/example/role-tool-only.env"


def _pair(path):
    return [f"Read(/{path})", f"Edit(/{path})"]


def test_tool_only_shared_and_per_role_deny_the_file_tools_only(tmp_path, capsys):
    section = copy.deepcopy(BASE)
    section["tool_only_paths"] = [TOOL_ONLY]
    section["roles"]["role-a"]["tool_only_paths"] = [TOOL_ONLY_ROLE]
    layer, err = built(tmp_path, capsys, section)
    assert layer["sandbox"]["filesystem"]["denyRead"] == ["/etc/example/shared.env", "/etc/example/role-a.env"]
    assert layer["permissions"]["deny"] == [
        *_pair("/etc/example/shared.env"),
        *_pair("/etc/example/role-a.env"),
        *_pair(TOOL_ONLY),
        *_pair(TOOL_ONLY_ROLE),
    ]
    assert "warning" not in err


@pytest.mark.parametrize(
    "credential,tool_only,deny_read",
    [
        (["/etc/example/dir/"], [], ["/etc/example/dir/"]),
        ([], ["/etc/example/dir/"], []),
    ],
    ids=["credential-directory", "tool-only-directory"],
)
def test_directory_entry_renders_both_rule_forms(tmp_path, capsys, credential, tool_only, deny_read):
    section = {"scratch_root": "/srv/scratch/{role}", "credential_paths": credential, "tool_only_paths": tool_only}
    layer, _ = built(tmp_path, capsys, section)
    assert layer["sandbox"]["filesystem"]["denyRead"] == deny_read
    assert layer["permissions"]["deny"] == [
        "Read(//etc/example/dir)",
        "Read(//etc/example/dir/**)",
        "Edit(//etc/example/dir)",
        "Edit(//etc/example/dir/**)",
    ]


def test_path_in_both_lists_keeps_both_bounds_once_with_a_warning(tmp_path, capsys):
    section = copy.deepcopy(BASE)
    section["tool_only_paths"] = ["/etc/example/shared.env"]
    layer, err = built(tmp_path, capsys, section)
    assert layer["sandbox"]["filesystem"]["denyRead"].count("/etc/example/shared.env") == 1
    assert layer["permissions"]["deny"].count("Read(//etc/example/shared.env)") == 1
    assert layer["permissions"]["deny"].count("Edit(//etc/example/shared.env)") == 1
    assert "warning" in err and "/etc/example/shared.env" in err and "keeps both bounds" in err


def test_mixed_lists_build_the_documented_layer(tmp_path, capsys):
    section = {
        "scratch_root": "/srv/scratch/{role}",
        "credential_paths": ["/etc/example/cred.env", "/etc/example/both.env"],
        "tool_only_paths": ["/etc/example/tool.env", "/etc/example/tool-dir/", "/etc/example/both.env"],
    }
    layer, _ = built(tmp_path, capsys, section)
    assert layer["sandbox"]["filesystem"]["denyRead"] == ["/etc/example/cred.env", "/etc/example/both.env"]
    assert layer["permissions"]["deny"] == [
        "Read(//etc/example/cred.env)",
        "Edit(//etc/example/cred.env)",
        "Read(//etc/example/both.env)",
        "Edit(//etc/example/both.env)",
        "Read(//etc/example/tool.env)",
        "Edit(//etc/example/tool.env)",
        "Read(//etc/example/tool-dir)",
        "Read(//etc/example/tool-dir/**)",
        "Edit(//etc/example/tool-dir)",
        "Edit(//etc/example/tool-dir/**)",
    ]


def test_list_membership_changes_only_deny_read(tmp_path, capsys):
    # Both lists render their rules through one function: moving a path between
    # them leaves permissions.deny unchanged and only toggles its denyRead entry.
    as_credential = {"scratch_root": "/srv/scratch/{role}", "credential_paths": [TOOL_ONLY]}
    as_tool_only = {"scratch_root": "/srv/scratch/{role}", "tool_only_paths": [TOOL_ONLY]}
    cred_layer, _ = built(tmp_path, capsys, as_credential)
    tool_layer, _ = built(tmp_path, capsys, as_tool_only)
    assert cred_layer["permissions"]["deny"] == tool_layer["permissions"]["deny"] == _pair(TOOL_ONLY)
    assert cred_layer["sandbox"]["filesystem"]["denyRead"] == [TOOL_ONLY]
    assert tool_layer["sandbox"]["filesystem"]["denyRead"] == []


@pytest.mark.parametrize("extra", ["new.example.test:8443", "plain.example.test"])
def test_host_added_to_config_reaches_both_forms(tmp_path, capsys, extra):
    section = copy.deepcopy(BASE)
    section["hosts"].append(extra)
    layer, _ = built(tmp_path, capsys, section)
    allowed, fetched = _host_forms(layer)
    assert extra in allowed
    assert extra.split(":")[0] in fetched
    # every listed entry's hostname is a fetch rule; address entries are the only extras.
    listed = [e for e in allowed if not e.startswith("192.0.2.")]
    assert {e.split(":")[0] for e in listed} == set(fetched)


@pytest.mark.parametrize(
    "hosts,expected_extra,warn_fragment",
    [
        (["api.example.test:443"], [f"{LOCAL}:443"], None),
        (["api.example.test:443", "twin.example.test:443"], [f"{LOCAL}:443"], None),
        (["multi.example.test:443"], [f"{LOCAL}:443"], None),
        (["api.example.test"], [], "would admit every port"),
        (["git.example.test:443"], [], None),
        (["gone.invalid:443"], [], "does not resolve"),
        (["*.example.test:443"], [], None),
    ],
    ids=["local-port", "duplicate-address", "one-local-of-two", "local-no-port", "not-local", "unresolvable", "wildcard"],
)
def test_same_host_pin_rows(tmp_path, capsys, hosts, expected_extra, warn_fragment):
    section = copy.deepcopy(BASE)
    section["hosts"] = hosts
    section["roles"] = {"role-a": {}}
    layer, err = built(tmp_path, capsys, section)
    allowed = layer["sandbox"]["network"]["allowedDomains"]
    assert allowed == [*hosts, *expected_extra]
    if warn_fragment:
        assert warn_fragment in err
        assert hosts[0] in err
    else:
        assert "warning" not in err
    # the web-fetch rule never carries an address entry
    assert not [r for r in layer["permissions"]["allow"] if "192.0.2." in r]


def test_pin_same_host_false_emits_no_address_entry_and_no_resolution(tmp_path, capsys):
    section = copy.deepcopy(BASE)
    section["pin_same_host"] = False

    def refusing(_host):
        raise AssertionError("must not resolve when pinning is off")

    layer, err = built(tmp_path, capsys, section, resolver=refusing)
    assert layer["sandbox"]["network"]["allowedDomains"] == ["api.example.test:443", "git.example.test:443"]
    assert "warning" not in err


API, GIT, TWIN = "api.example.test:443", "git.example.test:443", "twin.example.test:8443"


@pytest.mark.parametrize(
    "pin,unwritable,steps",
    [
        # visible build records; a blind build reads it, resolving nothing, with the same layer
        (True, False, [(True, [API], [f"{LOCAL}:443"], None), (False, [API], [f"{LOCAL}:443"], "pins.json")]),
        # a blind build with no record: no pin, a warning naming host and cause
        (True, False, [(False, [API], [], "no record exists")]),
        # a visible build keeps the record entries of hosts it did not compute
        (
            True,
            False,
            [
                (True, [API], [f"{LOCAL}:443"], None),
                (True, [GIT], [], None),
                (False, [API, GIT], [f"{LOCAL}:443"], "pins.json"),
            ],
        ),
        # two sequential visible builds with disjoint host sets both keep their entries
        (
            True,
            False,
            [
                (True, [API], [f"{LOCAL}:443"], None),
                (True, [TWIN], [f"{LOCAL}:8443"], None),
                (False, [API, TWIN], [f"{LOCAL}:443", f"{LOCAL}:8443"], "pins.json"),
            ],
        ),
        # pin_same_host false: nothing resolved, read or written, visible or not
        (False, False, [(True, [API], [], None), (False, [API], [], None)]),
        # a record directory that cannot be made: the layer is as when it is written
        (True, True, [(True, [API], [f"{LOCAL}:443"], "could not be written")]),
        # a visible build that cannot resolve a host records no pin for it, so a later blind build emits none
        (
            True,
            False,
            [
                (True, [API], [f"{LOCAL}:443"], None),
                (True, [API], [], "does not resolve", _unresolvable),
                (False, [API], [], "pins.json"),
            ],
        ),
    ],
    ids=[
        "record-then-blind",
        "blind-no-record",
        "record-keeps-other-hosts",
        "disjoint-visible-builds",
        "pin-off",
        "unwritable-record",
        "unresolved-host-clears-record",
    ],
)
def test_pin_record_rows(tmp_path, capsys, monkeypatch, pin, unwritable, steps):
    if unwritable:
        blocker = tmp_path / "blocker"
        blocker.write_text("a file where the record directory belongs", encoding="utf-8")
        monkeypatch.setenv("CLAGENTIC_LOADOUT_SESSION_PINS_DIR", str(blocker / "pins"))
    last_visible = None
    for visible, hosts, expected_extra, fragment, *override in steps:
        section = copy.deepcopy(BASE)
        section.update(hosts=hosts, roles={"role-a": {}}, pin_same_host=pin)
        resolver = override[0] if override else _resolver if visible and pin else _refusing_resolver
        layer, err = built(tmp_path, capsys, section, visible=visible, resolver=resolver)
        assert layer["sandbox"]["network"]["allowedDomains"] == [*hosts, *expected_extra]
        if fragment:
            assert fragment in err
        # the record mirrors the last visible build, so a blind build of the same hosts emits its layer
        if not visible and last_visible and last_visible[0] == hosts:
            assert layer == last_visible[1]
        if visible:
            last_visible = (hosts, layer)
    if not pin:
        assert not (tmp_path / "cfg" / "state").exists()


@pytest.mark.parametrize(
    "key,value,block,emitted,expected",
    [
        ("weaker_nested_sandbox", None, "sandbox", "enableWeakerNestedSandbox", False),
        ("weaker_nested_sandbox", True, "sandbox", "enableWeakerNestedSandbox", True),
        ("weaker_nested_sandbox", False, "sandbox", "enableWeakerNestedSandbox", False),
        ("default_mode", None, "permissions", "defaultMode", "acceptEdits"),
        ("default_mode", "plan", "permissions", "defaultMode", "plan"),
    ],
    ids=["nested-default", "nested-true", "nested-false", "mode-default", "mode-set"],
)
def test_setting_default_and_set(tmp_path, capsys, key, value, block, emitted, expected):
    section = copy.deepcopy(BASE)
    if value is not None:
        section[key] = value
    layer, _ = built(tmp_path, capsys, section)
    assert layer[block][emitted] == expected


def test_role_without_entry_gets_shared_lists_and_a_note(tmp_path, capsys):
    layer, err = built(tmp_path, capsys, role="role-z")
    assert layer["sandbox"]["filesystem"]["denyRead"] == ["/etc/example/shared.env"]
    assert layer["permissions"]["additionalDirectories"] == ["/srv/scratch/role-z"]
    assert "role-z" in err


@pytest.mark.parametrize(
    "section,fragment",
    [
        (None, "session_profile"),
        ({"unrelated": 1}, "session_profile"),
        ({"hosts": ["api.example.test:443"]}, "scratch_root"),
    ],
    ids=["empty-file", "no-section", "missing-required-key"],
)
def test_missing_config_is_reported_and_exits_ok_without_a_layer(tmp_path, capsys, section, fragment):
    rc, out, err = run_layer(tmp_path, capsys, section)
    assert rc == EXIT_OK
    assert out == ""
    assert fragment in err
    assert str(tmp_path / "cfg" / "config.yaml") in err
    assert not (tmp_path / "rt").exists()


def test_missing_config_file_names_the_path_it_read(tmp_path, capsys):
    rc = main(["layer", "--role", "role-a"], config_root=tmp_path / "absent")
    out = capsys.readouterr()
    assert rc == EXIT_OK and out.out == ""
    assert str(tmp_path / "absent" / "config.yaml") in out.err


@pytest.mark.parametrize(
    "patch,fragment",
    [
        ({"scratch_root": "relative/{role}"}, "relative/role-a"),
        ({"weaker_nested_sandbox": "yes"}, "weaker_nested_sandbox"),
        ({"hosts": "api.example.test"}, "hosts"),
        ({"credential_paths": ["relative.env"]}, "relative.env"),
        ({"default_mode": ""}, "session_profile.default_mode"),
        ({"default_mode": 7}, "7"),
        ({"tool_only_paths": ["relative.env"]}, "session_profile.tool_only_paths"),
        ({"tool_only_paths": "/etc/example/tool-only.env"}, "tool_only_paths must be a list"),
        (
            {"roles": {"role-a": {"tool_only_paths": ["rel/role.env"]}}},
            "roles.role-a.tool_only_paths entries must be absolute paths, got 'rel/role.env'",
        ),
        ({"credential_paths": ["/etc/../etc/x"]}, "session_profile.credential_paths entries must be canonical absolute paths"),
        ({"tool_only_paths": ["/etc/example/./x"]}, "session_profile.tool_only_paths entries must be canonical absolute paths"),
        ({"tool_only_paths": ["/etc//example/x"]}, "got '/etc//example/x'"),
        ({"tool_only_paths": ["/etc/example//"]}, "got '/etc/example//'"),
        (
            {"roles": {"role-a": {"credential_paths": ["/etc/a/../x"]}}},
            "roles.role-a.credential_paths entries must be canonical absolute paths",
        ),
        ({"socket_commands": [""]}, "session_profile.socket_commands entries must be a bare command name"),
        ({"socket_commands": ["/usr/bin/tool-a ipc"]}, "got '/usr/bin/tool-a ipc'"),
        ({"socket_commands": ["./tool-a"]}, "got './tool-a'"),
        ({"socket_commands": ["tool-a *"]}, "got 'tool-a *'"),
        ({"socket_commands": ["tool-a; id"]}, "got 'tool-a; id'"),
        ({"socket_commands": ["tool-a $(id)"]}, "got 'tool-a $(id)'"),
        ({"socket_commands": ["tool-a  ipc"]}, "got 'tool-a  ipc'"),
        ({"socket_commands": [" tool-a"]}, "got ' tool-a'"),
        ({"socket_commands": [7]}, "got 7"),
        ({"socket_commands": "tool-a"}, "socket_commands must be a list"),
        (
            {"roles": {"role-a": {"socket_commands": ["tool-b|tee"]}}},
            "roles.role-a.socket_commands entries must be a bare command name",
        ),
        ({"credential_paths": ["//etc/x"]}, "got '//etc/x'"),
        ({"tool_only_paths": ["//etc/x"]}, "got '//etc/x'"),
        ({"credential_paths": ["/"]}, "got '/'"),
        ({"tool_only_paths": ["/"]}, "got '/'"),
        ({"tool_only_paths": ["/a/b//"]}, "got '/a/b//'"),
        ({"tool_only_paths": ["/a/../b/"]}, "got '/a/../b/'"),
        (
            {"roles": {"role-a": {"tool_only_paths": ["//etc/x"]}}},
            "roles.role-a.tool_only_paths entries must be canonical absolute paths",
        ),
    ],
    ids=[
        "relative-scratch",
        "bad-bool",
        "bad-list",
        "relative-credential",
        "empty-mode",
        "non-string-mode",
        "relative-tool-only",
        "non-list-tool-only",
        "relative-role-tool-only",
        "dotdot-credential",
        "dot-tool-only",
        "double-slash-tool-only",
        "double-trailing-slash",
        "dotdot-role-credential",
        "socket-empty",
        "socket-absolute-path",
        "socket-relative-path",
        "socket-wildcard",
        "socket-semicolon",
        "socket-substitution",
        "socket-double-space",
        "socket-leading-space",
        "socket-non-string",
        "socket-non-list",
        "socket-role-pipe",
        "leading-double-slash-credential",
        "leading-double-slash-tool-only",
        "root-credential",
        "root-tool-only",
        "double-trailing-slash-dir",
        "dotdot-directory",
        "leading-double-slash-role-tool-only",
    ],
)
def test_malformed_value_is_a_config_error_naming_key_and_value(tmp_path, capsys, patch, fragment):
    section = {**copy.deepcopy(BASE), **patch}
    rc, out, err = run_layer(tmp_path, capsys, section)
    assert rc == EXIT_CONFIG_INVALID
    assert out == ""
    assert fragment in err


ENGINES = {
    "carrier": ["my-review-cli"],
    "carrier_hosts": ["review.example.test:443"],
    "carrier_state_roots": ["/srv/my-review-cli"],
    "fallback": ["my-other-cli"],
    "fallback_hosts": ["other.example.test:443"],
    "fallback_state_roots": ["/srv/my-other-cli"],
}


def _engine_section(carried):
    section = copy.deepcopy(BASE)
    section["pin_same_host"] = False
    section["roles"]["role-a"]["review_profiles"] = carried
    return section


@pytest.mark.parametrize(
    "review,carried,hosts,roots,warn",
    [
        ({"rev": ENGINES}, ["rev"],
         ["review.example.test:443", "other.example.test:443"],
         ["/srv/my-review-cli", "/srv/my-other-cli"], None),
        ({"role-a": ENGINES}, None, [], [], None),
        ({"rev": ENGINES}, [], [], [], None),
        ({"rev": ENGINES}, None, [], [], None),
        ({"rev": {k: v for k, v in ENGINES.items() if not k.startswith("fallback_")}}, ["rev"],
         ["review.example.test:443"], ["/srv/my-review-cli"], "review profile 'rev' engine 'fallback' declares no hosts and no state roots"),
        ({"rev": {k: v for k, v in ENGINES.items() if k != "carrier_hosts"}}, ["rev"],
         ["other.example.test:443"], ["/srv/my-review-cli", "/srv/my-other-cli"], "review profile 'rev' engine 'carrier' declares no hosts ("),
        ({"rev": ENGINES}, ["absent"], [], [], "review profile 'absent' listed for role 'role-a' is not defined"),
        ({"rev": {**ENGINES, "carrier_state_roots": ["relative/dir"]}}, ["rev"], [], [],
         "!carrier_state_roots"),
    ],
    ids=["listed", "unset-grants-nothing-even-for-a-role-named-profile", "opted-out", "not-carried", "fallback-undeclared",
         "carrier-no-host", "listed-but-undefined", "malformed-declaration"],
)
def test_review_engine_hosts_and_roots_reach_the_layer(tmp_path, capsys, review, carried, hosts, roots, warn):
    plain, _ = built(tmp_path, capsys, _engine_section(None))
    section = _engine_section(carried)
    if carried is None:
        del section["roles"]["role-a"]["review_profiles"]
    if warn and warn.startswith("!"):
        # A malformed declaration is a config error naming the key and the value.
        rc, out, err = run_layer(tmp_path, capsys, section, review=review)
        assert rc == EXIT_CONFIG_INVALID and out == ""
        assert warn[1:] in err and "relative/dir" in err
        return
    layer, err = built(tmp_path, capsys, section, review=review)
    allowed, fetched = _host_forms(layer)
    assert allowed == [*plain["sandbox"]["network"]["allowedDomains"], *hosts]
    assert fetched == [*_host_forms(plain)[1], *[h.split(":")[0] for h in hosts]]
    assert layer["permissions"]["additionalDirectories"] == [
        *plain["permissions"]["additionalDirectories"], *roots
    ]
    if warn:
        assert warn in err
    else:
        assert "warning" not in err
    if not hosts and not roots:
        assert layer == plain


def test_layer_without_write_writes_nothing(tmp_path, capsys):
    built(tmp_path, capsys)
    assert not (tmp_path / "rt").exists()


def test_write_stores_private_file_and_prints_only_the_path(tmp_path, capsys):
    printed, _ = built(tmp_path, capsys)
    rc, out, _err = run_layer(tmp_path, capsys, copy.deepcopy(BASE), "--write")
    assert rc == EXIT_OK
    path = tmp_path / "rt" / "session" / "role-a.json"
    assert out.strip() == str(path)
    assert json.loads(path.read_text(encoding="utf-8")) == printed
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "rt").stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_write_replaces_the_previous_layer(tmp_path, capsys):
    run_layer(tmp_path, capsys, copy.deepcopy(BASE), "--write")
    changed = copy.deepcopy(BASE)
    changed["mcp_servers"] = ["other"]
    run_layer(tmp_path, capsys, changed, "--write")
    stored = json.loads((tmp_path / "rt" / "session" / "role-a.json").read_text(encoding="utf-8"))
    assert "mcp__other" in stored["permissions"]["allow"]
    assert "mcp__notes" not in stored["permissions"]["allow"]


@pytest.mark.parametrize("role", ["../escape", "a/b", ".hidden", "", "role-a\n"])
def test_role_must_be_a_plain_token(tmp_path, capsys, role):
    rc, out, err = run_layer(tmp_path, capsys, copy.deepcopy(BASE), role=role)
    assert rc == 1 and out == ""
    assert repr(role) in err
