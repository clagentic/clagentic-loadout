"""config_show.registry -- the recorded secret-key disposition of every owned section.

The modules that read a section of the user-level config file each declare a
``CONFIG_SECRET_KEYS`` (see config_secrets). This lists those modules and gathers
their declarations into one table keyed by section name. A module that starts
reading a new section must declare it and be listed here; the guard test fails
on a section that is read and not recorded.
"""

from __future__ import annotations

import importlib

from clagentic_loadout.config_secrets import SecretKeys

#: Modules (relative to the package) that own at least one user-config section.
OWNER_MODULES: tuple[str, ...] = (
    "child_sandbox",
    "guard.dispatch_config",
    "identity.config",
    "issue_lookup",
    "merge.post_merge_config",
    "provisioning.model_routing",
    "provisioning.roles",
    "push.host_guard",
    "push.identity_config",
    "push.private_repo",
    "push.verify_config",
    "repo_checks.store",
    "repo_test.store",
    "review.profile_config",
    "review.ruling_provider",
    "role_vocabulary",
    "rules.groups",
    "session.config",
    "session.pin",
    "spec.store",
    "transport.attestation",
    "transport.git_host_api",
    "transport.github_app_config",
    "transport.provider_config",
    "transport.read_host_guard",
    "unshipped.config",
    "update.channel",
    "verdict_record.review_evidence",
    "verdict_record.review_record",
    "verdict_record.store",
    "wait.config",
    "workfile.config",
)


def secret_keys_by_section() -> dict[str, SecretKeys]:
    """Section name -> its recorded disposition. A section declared twice is an error."""
    table: dict[str, SecretKeys] = {}
    owner_of: dict[str, str] = {}
    for module_name in OWNER_MODULES:
        module = importlib.import_module(f"clagentic_loadout.{module_name}")
        declared = getattr(module, "CONFIG_SECRET_KEYS", None)
        if declared is None:
            raise ValueError(f"{module_name} is listed as a config section owner but declares no CONFIG_SECRET_KEYS")
        for declaration in declared:
            keys = SecretKeys.from_declaration(declaration)
            if keys.section in table:
                raise ValueError(
                    f"config section {keys.section!r} is declared by both {owner_of[keys.section]} and {module_name}"
                )
            table[keys.section] = keys
            owner_of[keys.section] = module_name
    return table
