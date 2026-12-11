"""session.layer -- build one role's complete settings layer.

The sandbox bounds shell commands only; the native file and web tools are
bounded by permission rules. Each credential path and each host is therefore
written twice, from ONE resolved list through ONE function, so the sandbox key
and the matching rule cannot drift apart:

  credential_paths -> sandbox.filesystem.denyRead, Read(//<path>), Edit(//<path>)
  tool_only_paths  -> Read(//<path>), Edit(//<path>) only (shell commands can read it)
  hosts            -> sandbox.network.allowedDomains, WebFetch(domain:<hostname>)

The hosts and state roots a role's review engines declare (review profile keys
``<engine>_hosts`` and ``<engine>_state_roots``) join the host list and
permissions.additionalDirectories through the same two paths.

Sandboxed commands are auto-allowed by the runtime and the sandbox is the bound;
there is no command allow list as a bound. The one exception is the list of verbs
that write a store a gate reads (``gate_verbs``): every layer, whatever the role,
lists exactly those argv prefixes in ``sandbox.excludedCommands`` and as exact-prefix
``Bash`` allow rules, so the verb runs outside the shell sandbox with no prompt.
The verb runs the repository's own command inside a sandbox of its own
(``child_sandbox``) and writes its record from fixed code; no write root on the gate
stores is granted for it.

The optional ``socket_commands`` list (shared plus the role's) adds the same two
entries for each prefix it names, after the gate verbs: the sandbox refuses AF_UNIX
socket creation on some runtimes, so a verb that needs a local socket runs outside it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from clagentic_loadout import gate_verbs
from clagentic_loadout.review.profile_config import ReviewProfileError, load_engine_access
from clagentic_loadout.session.config import (
    CONFIG_SECTION,
    KEY_CREDENTIAL_PATHS,
    KEY_SCRATCH_ROOT,
    KEY_TOOL_ONLY_PATHS,
    RoleLists,
    SessionConfigError,
    SessionProfile,
)
from clagentic_loadout.session.pin import (
    LocalCheck,
    Resolver,
    VisibilityCheck,
    pin_record_path,
    pins_for_layer,
    split_host_port,
    system_has_visibility,
    system_is_local,
    system_resolver,
)
from clagentic_loadout.session.state_roots import state_roots_for

ROLE_PLACEHOLDER = "{role}"


@dataclass(frozen=True)
class BuiltLayer:
    layer: dict[str, Any]
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _merged(*lists: Sequence[str]) -> list[str]:
    out: list[str] = []
    for items in lists:
        for item in items:
            if item not in out:
                out.append(item)
    return out


def path_rules(paths: Sequence[str]) -> list[str]:
    """permissions.deny Read/Edit rules for the native file tools, the one
    rendering both path lists share. An absolute path takes the runtime's ``//``
    form inside a rule. An entry ending in '/' is a directory and renders both the
    bare and the ``/**`` form, because which one the runtime applies to a file
    under the directory is measured separately."""
    rules: list[str] = []
    for path in paths:
        # Config validation guarantees one leading '/' and at most one trailing '/'.
        bare = path[:-1] if path.endswith("/") else path
        forms = [bare, f"{bare}/**"] if path.endswith("/") else [bare]
        for tool in ("Read", "Edit"):
            rules.extend(f"{tool}(/{form})" for form in forms)
    return rules


def credential_rules(paths: Sequence[str]) -> tuple[list[str], list[str]]:
    """(sandbox denyRead entries, permissions.deny rules) from one path list.
    Entries go to denyRead as written."""
    return list(paths), path_rules(paths)


def host_rules(hosts: Sequence[str]) -> tuple[list[str], list[str]]:
    """(sandbox allowedDomains entries, permissions.allow rules) from one host
    list. The entries are kept exactly as written; the web-fetch rule takes the
    hostname without its port."""
    allowed = list(hosts)
    web_rules: list[str] = []
    for entry in hosts:
        rule = f"WebFetch(domain:{split_host_port(entry)[0]})"
        if rule not in web_rules:
            web_rules.append(rule)
    return allowed, web_rules


def credential_paths_for(profile: SessionProfile, role: str | None = None) -> list[str]:
    """The resolved credential path list: the shared entries plus those of *role*.
    With no *role* it is the shared entries plus those of every role, the
    role-independent set a caller that does not know its role masks."""
    if role is not None:
        role_lists = profile.roles.get(role) or RoleLists()
        return _merged(profile.shared.credential_paths, role_lists.credential_paths)
    return _merged(profile.shared.credential_paths, *(r.credential_paths for r in profile.roles.values()))


def resolve_scratch_root(template: str, role: str) -> str:
    resolved = template.replace(ROLE_PLACEHOLDER, role)
    if not os.path.isabs(resolved):
        raise SessionConfigError(
            f"{CONFIG_SECTION}.{KEY_SCRATCH_ROOT} must be an absolute path after "
            f"{ROLE_PLACEHOLDER} substitution, got {resolved!r}"
        )
    return resolved


def engine_access_for(
    role: str, review_profiles: Sequence[str] | None, *, config_root: str | Path | None
) -> tuple[list[str], list[str], list[str]]:
    """(hosts, state roots, warnings) the review engines a role's layer carries
    declare. Only an explicit *review_profiles* list grants anything: None (key
    unset) or an empty list gives the role no engine access and no warning. An engine that declares no host or no root is named in a warning
    and nothing is guessed for it."""
    names = list(review_profiles or ())
    hosts: list[str] = []
    roots: list[str] = []
    warnings: list[str] = []
    for name in names:
        try:
            access = load_engine_access(name, config_root=config_root)
        except ReviewProfileError as exc:
            raise SessionConfigError(str(exc)) from exc
        if access is None:
            warnings.append(
                f"review profile {name!r} listed for role {role!r} is not defined under "
                f"review.profiles; no engine host or root was added"
            )
            continue
        for engine in access:
            missing = [
                label
                for label, declared in (("hosts", engine.hosts), ("state roots", engine.state_roots))
                if not declared
            ]
            if missing:
                warnings.append(
                    f"review profile {name!r} engine {engine.engine!r} declares no "
                    f"{' and no '.join(missing)} ({engine.engine}_hosts, "
                    f"{engine.engine}_state_roots); none was added for it"
                )
            hosts = _merged(hosts, engine.hosts)
            roots = _merged(roots, engine.state_roots)
    return hosts, roots, warnings


def build_layer(
    profile: SessionProfile,
    role: str,
    *,
    resolver: Resolver | None = None,
    is_local: LocalCheck | None = None,
    has_visibility: VisibilityCheck | None = None,
    config_root: str | Path | None = None,
) -> BuiltLayer:
    warnings: list[str] = []
    role_lists = profile.roles.get(role)
    if role_lists is None:
        warnings.append(
            f"role {role!r} has no entry under {CONFIG_SECTION}.roles; the shared lists apply"
        )
        role_lists = RoleLists()
    engine_hosts, engine_roots, engine_warnings = engine_access_for(
        role, role_lists.review_profiles, config_root=config_root
    )
    warnings.extend(engine_warnings)
    hosts = _merged(profile.shared.hosts, role_lists.hosts, engine_hosts)
    paths = credential_paths_for(profile, role)
    servers = _merged(profile.shared.mcp_servers, role_lists.mcp_servers)
    socket_commands = _merged(profile.shared.socket_commands, role_lists.socket_commands)
    excluded = _merged(
        gate_verbs.excluded_commands(), [gate_verbs.excluded_entry(c) for c in socket_commands]
    )
    bash_allow = _merged(
        gate_verbs.allow_rules(), [gate_verbs.allow_rule(c) for c in socket_commands]
    )

    allowed, web_rules = host_rules(hosts)
    if profile.pin_same_host:
        extra, pin_warnings = pins_for_layer(
            hosts,
            resolver or system_resolver,
            is_local or system_is_local,
            record_path=pin_record_path(config_root=config_root),
            has_visibility=has_visibility or system_has_visibility,
        )
        warnings.extend(pin_warnings)
        allowed = _merged(allowed, extra)
    tool_only = _merged(profile.shared.tool_only_paths, role_lists.tool_only_paths)
    deny_read, cred_rules = credential_rules(paths)
    both = [path for path in tool_only if path in paths]
    for path in both:
        warnings.append(
            f"{path} is in both {KEY_CREDENTIAL_PATHS} and {KEY_TOOL_ONLY_PATHS}; "
            "it keeps both bounds (sandbox denyRead and the file-tool deny rules)"
        )
    deny_rules = _merged(cred_rules, path_rules(tool_only))
    scratch = resolve_scratch_root(profile.scratch_root, role)

    layer = {
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "failIfUnavailable": True,
            "enableWeakerNestedSandbox": profile.weaker_nested_sandbox,
            "network": {"allowedDomains": allowed},
            "filesystem": {"denyRead": deny_read},
            "excludedCommands": excluded,
        },
        "permissions": {
            "defaultMode": profile.default_mode,
            "additionalDirectories": _merged(
                [scratch], state_roots_for(role, config_root=config_root), engine_roots
            ),
            "allow": [*web_rules, *(f"mcp__{name}" for name in servers), *bash_allow],
            "deny": deny_rules,
        },
    }
    return BuiltLayer(layer=layer, warnings=tuple(warnings))
