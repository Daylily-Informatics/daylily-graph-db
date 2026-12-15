"""Classify historical core roles in a fenced PostgreSQL 16 writer handoff.

The registered owner of a canonical core prefix and the issuing application
on a native row are distinct. This reads the existing full source evidence.
It never authorizes an allocator or modifies an issuance profile.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from daylily_tapdb.backup.introspect import NATIVE_EUID_TABLES
from daylily_tapdb.backup.manifest import BackupManifest
from daylily_tapdb.backup.source_contract import SOURCE_CONTRACT_VERSION
from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, EUIDConfig
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.identity_inventory import INVENTORY_VERSION, content_hash
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config

_COORDINATES = ("category", "type", "subtype", "version")
_SCOPE = ("domain_code", "owner_repo_name", "schema_name")


def _coordinates(row: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(row[key] for key in _COORDINATES)


def _definitions() -> dict[tuple[str, ...], dict[str, Any]]:
    from daylily_tapdb.templates.loader import (
        find_tapdb_core_config_dir,
        load_template_configs,
    )

    return {
        _coordinates(template): template
        for template in load_template_configs(find_tapdb_core_config_dir())
    }


def _require_template(
    row: Mapping[str, Any], definition: Mapping[str, Any], prefix: str
) -> None:
    """Match the immutable fields persisted by templates.loader._upsert_template."""
    from daylily_tapdb.validation.governance import normalize_validator_ref

    template = row["identity"]
    if (
        definition["instance_prefix"] != prefix
        or template["instance_prefix"] != prefix
        or template["polymorphic_discriminator"]
        != definition["polymorphic_discriminator"]
    ):
        raise ValueError("Template has a different canonical role")
    # These columns are retained only as lookup keys in the source inventory.
    # Lifecycle state (including retirement) is independent of the definition.
    fields = {
        "name": definition["name"],
        "instance_polymorphic_identity": definition.get(
            "instance_polymorphic_identity"
        ),
        "validator_ref": normalize_validator_ref(definition.get("validator_ref")),
        "json_addl": definition["json_addl"],
        "json_addl_schema": definition.get("json_addl_schema"),
        "is_singleton": definition["is_singleton"],
    }
    if any(row["columns"][k] != content_hash(v) for k, v in fields.items()):
        raise ValueError("Template differs from the packaged core definition")


def _historical_row(row: Mapping[str, Any], cfg: Mapping[str, Any]) -> bool:
    # Native SQL NULL binds the historical 1.x contract. The manifest carries
    # the explicit declaration, while the inventory preserves the SQL value.
    return (
        row["domain_code"] == cfg["domain_code"]
        and row["issuer_app_code"] == cfg["owner_repo_name"]
        and row.get("euid_spec_version") is None
        and row.get("euid_site") is None
        and row.get("euid_registry_revision") is None
    )


def historical_roles(
    cfg: Mapping[str, Any],
    profile: IssuanceProfile,
    manifest: BackupManifest,
    source: Mapping[str, Any],
    contract: Mapping[str, Any],
    prefixes: set[str],
) -> dict[str, str]:
    """Resolve each shared prefix against the original table and role evidence."""
    inventory = contract["identity_inventory"]
    if (
        profile.version != 1
        or profile.mode != "canonical"
        or contract["schema_version"] != SOURCE_CONTRACT_VERSION
        or inventory["schema_version"] != INVENTORY_VERSION
        or profile_from_config(source) != profile
        or manifest.governance["issuance_profile"] != profile.to_dict()
        or any(
            cfg[key] != source[key] or cfg[key] != manifest.target_identity[key]
            for key in (*_SCOPE, "client_id", "database_name")
        )
        or any(cfg[key] != inventory["target"][key] for key in _SCOPE)
        or any(
            cfg[key] != manifest.governance[key]
            for key in ("domain_code", "owner_repo_name")
        )
    ):
        raise ValueError("Original canonical profile and full source scope required")
    governance = GovernanceContext.for_config(cfg, profile)
    governance.require_profile(profile)

    roles = EUIDConfig().CORE_PREFIXES
    tables = {
        prefix: role if role in NATIVE_EUID_TABLES else "generic_instance"
        for role, prefix in roles.items()
        if prefix in prefixes
    }
    if tables.keys() != prefixes:
        raise ValueError("Prefix has no native core role")

    pending = set()
    for sample in manifest.representative_objects:
        prefix = sample["euid_prefix"]
        if prefix not in prefixes:
            continue
        if (
            sample["table"] != tables[prefix]
            or sample["euid_spec_version"] != HISTORICAL_SPEC_VERSION
            or sample.get("euid_site") is not None
            or sample.get("euid_registry_revision") is not None
        ):
            raise ValueError("Noncanonical table or historical declaration")
        pending.add((prefix, sample["euid"], sample["euid_seq"]))

    # One pass over the archived identities accounts for mixed uses that the
    # representative rows alone could not distinguish. No database is opened.
    definitions = _definitions() if "generic_instance" in tables.values() else {}
    authenticated: dict[tuple[int, str], tuple[str, ...]] = {}
    for name, table in inventory["tables"].items():
        for entry in table["rows"].values():
            row = entry["identity"]
            prefix = row.get("euid_prefix")
            if prefix not in prefixes:
                continue
            if name != tables[prefix] or not _historical_row(row, cfg):
                raise ValueError("Shared role crosses a table, owner or binding")
            pending.discard((prefix, row["euid"], row["euid_seq"]))
            if name != "generic_instance":
                continue
            # A shared token or coordinate cannot turn an application template
            # into a bundled core definition. Resolve the original foreign key.
            uid = row["template_uid"]
            if (uid, prefix) not in authenticated:
                templates = inventory["tables"]["generic_template"]
                parent = templates["rows"][content_hash([uid])]
                template = parent["identity"]
                coordinates = _coordinates(template)
                if (
                    templates["primary_key"] != ["uid"]
                    or template["uid"] != uid
                    or not _historical_row(template, cfg)
                    or coordinates not in definitions
                ):
                    raise ValueError("Unresolved original core template binding")
                _require_template(parent, definitions[coordinates], prefix)
                authenticated[uid, prefix] = coordinates
            if _coordinates(row) != authenticated[uid, prefix]:
                raise ValueError("Instance and original core template differ")
    if pending:
        raise ValueError("Historical sample absent from the original table")
    return tables
