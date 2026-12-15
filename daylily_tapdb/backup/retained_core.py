"""Classify historical core roles in a fenced PostgreSQL 16 writer handoff.

The registered owner of a canonical core prefix and the issuing application
on a native row are distinct. This reads the existing full source evidence.
It never authorizes an allocator or modifies an issuance profile.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from daylily_tapdb.backup.introspect import NATIVE_EUID_TABLES
from daylily_tapdb.backup.manifest import BackupManifest
from daylily_tapdb.backup.source_contract import SOURCE_CONTRACT_VERSION
from daylily_tapdb.euid import (
    EXTERNAL_REFERENCE_PREFIX,
    HISTORICAL_SPEC_VERSION,
    EUIDConfig,
)
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.identity_inventory import INVENTORY_VERSION, content_hash
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config

_COORDINATES = ("category", "type", "subtype", "version")
_SCOPE = ("domain_code", "owner_repo_name", "schema_name")

# Restore evidence only. The source definitions predate the current catalog.
# Each signature covers coordinates, prefix, discriminator and the six column
# digests checked by _require_template. These never enter the template loader.
_ARCHIVED_SIGNATURES = MappingProxyType(
    {
        # 69fdc7ca51da79b4564e4d0eddb1e499418a95d6, actor/actor.json and system/system.json
        ("SYS", "actor", "system_user", "1.0"): (
            "dec96235da75d6cd5fa4779f44e7cdb76722f011d719fd5d62fd16578da09b0f"
        ),
        ("MSG", "message", "webhook_event", "1.0"): (
            "5c11c1e0c373302d1f4a2d8e6ded4eebad4a82ecc8caa8520479bc4c52de0f04"
        ),
        # be0e4b063f78f63f43d21c37070ac61a8450c619, system/external_reference.json
        ("reference", "external_identifier", "tapdb_object", "1.0"): (
            "a21bd4f5303351dd8455abffb6dbb0bcdb9bdfc156c07d637018410593c2b3f2"
        ),
    }
)
# db3d4af827fbda8674ea505034c9e6d4f26a0204, system/external_reference.json.
# 7eccfe1 changed only the version to 2.0. The earlier TapDB-issued template
# above shares the coordinates but has a different name, payload and schema.
_APP_REFERENCE = ("reference", "external_identifier", "tapdb_object", "1.0")
_APP_REFERENCE_SIGNATURE = (
    "c210ce45436441cf9ce35a21e060f66ef7637ffa1b96a2050f2f2ca3bc6ec029"
)
_GOVERNANCE_TEMPLATES = frozenset(
    {
        ("governance", "validator", "definition", "1.0"),
        ("governance", "terminology", "set", "1.0"),
        ("governance", "relationship", "constraint", "1.0"),
        ("governance", "position", "scheme", "1.0"),
    }
)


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


def _template_signature(entry: Mapping[str, Any]) -> str:
    template = entry["identity"]
    columns = {
        key: entry["columns"][key]
        for key in (
            "name",
            "instance_polymorphic_identity",
            "validator_ref",
            "json_addl",
            "json_addl_schema",
            "is_singleton",
        )
    }
    return content_hash(
        [
            _coordinates(template),
            template["instance_prefix"],
            template["polymorphic_discriminator"],
            columns,
        ]
    )


def _require_bundled_template(
    entry: Mapping[str, Any], definitions: Mapping[tuple[str, ...], dict[str, Any]]
) -> None:
    template = entry["identity"]
    coordinates = _coordinates(template)
    prefix = template["instance_prefix"]
    if coordinates in _ARCHIVED_SIGNATURES:
        if _template_signature(entry) != _ARCHIVED_SIGNATURES[coordinates]:
            raise ValueError("Template differs from the archived core definition")
    else:
        _require_template(entry, definitions[coordinates], prefix)


def _require_core_history(
    name: str,
    entry: Mapping[str, Any],
    *,
    owner: str,
    domain: str,
    shared: Mapping[str, str],
    source: Mapping[str, Any],
    definitions: Mapping[tuple[str, ...], dict[str, Any]],
) -> None:
    """Resolve an archived global record using its original role and template."""
    from daylily_tapdb.euid import GOVERNANCE_INSTANCE_PREFIX, SYSTEM_USER_PREFIX

    def original(table: str, uid: int) -> Mapping[str, Any]:
        relation = source[table]
        item: Mapping[str, Any] = relation["rows"][content_hash([uid])]
        row = item["identity"]
        if (
            relation["primary_key"] != ["uid"]
            or row["uid"] != uid
            or shared.get(row["euid_prefix"]) != table
            or row["domain_code"] != domain
            or row["issuer_app_code"] != owner
            or row["tenant_id"] is not None
            or row["euid_spec_version"] is not None
            or row["euid_site"] is not None
            or row["euid_registry_revision"] is not None
        ):
            raise ValueError(f"Missing original global binding for {table} uid {uid}")
        return item

    if original(name, entry["identity"]["uid"]) != entry:
        raise ValueError("Core history conflicts with the archived primary key")
    audit_subject = name == "audit_log"
    if audit_subject:
        audit = entry["identity"]
        name = audit["rel_table_name"]
        if name not in {"generic_template", "generic_instance"}:
            raise ValueError("Core audit is unrelated to bundled history")
        entry = original(name, audit["rel_table_uid_fk"])
        if entry["identity"]["euid"] != audit["rel_table_euid_fk"]:
            raise ValueError("Core audit identifies a different subject")
    if name == "generic_template":
        _require_bundled_template(entry, definitions)
        return
    row = entry["identity"]
    if name != "generic_instance":
        raise ValueError("Unexpected core history table")
    coordinates = _coordinates(row)
    if (
        row["euid_prefix"] == GOVERNANCE_INSTANCE_PREFIX
        and coordinates in _GOVERNANCE_TEMPLATES
    ):
        discriminator = definitions[coordinates]["instance_polymorphic_identity"]
    elif (
        audit_subject
        and row["euid_prefix"] == SYSTEM_USER_PREFIX
        and coordinates == ("actor", "user", "system", "1.0")
    ):
        # The native user store persists actor_instance. Its template has no
        # factory discriminator hint. Retaining an audit grants no user access.
        discriminator = "actor_instance"
    else:
        raise ValueError("Unsupported core instance or audit subject")
    parent = original("generic_template", row["template_uid"])
    template = parent["identity"]
    if (
        coordinates != _coordinates(template)
        or template["instance_prefix"] != row["euid_prefix"]
        or row["polymorphic_discriminator"] != discriminator
    ):
        raise ValueError("Core instance has a different template binding")
    _require_bundled_template(parent, definitions)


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
    core_owner = profile.core_prefix_owner(cfg["owner_repo_name"])
    # Representative rows need not include the subject of a core audit or
    # its template. Resolve only the original keys, without adding claims.
    lookup_tables = dict(tables)
    related = {}
    if {"audit_log", "generic_instance"}.intersection(tables.values()):
        related[roles["generic_template"]] = "generic_template"
    if "audit_log" in tables.values():
        related[roles["governance_instance"]] = "generic_instance"
        related[roles["system_user_instance"]] = "generic_instance"
    for prefix, relation in related.items():
        if governance.prefix_ownership.get((cfg["domain_code"], prefix)) == core_owner:
            lookup_tables[prefix] = relation
    definitions = (
        _definitions()
        if {"generic_template", "generic_instance"}.intersection(lookup_tables.values())
        else {}
    )
    authenticated: dict[tuple[int, str], tuple[str, ...]] = {}
    for name, table in inventory["tables"].items():
        for entry in table["rows"].values():
            row = entry["identity"]
            prefix = row.get("euid_prefix")
            if prefix not in prefixes:
                continue
            if name != tables[prefix]:
                raise ValueError(f"Shared role {prefix} crosses a native table")
            if row["issuer_app_code"] == core_owner:
                try:
                    _require_core_history(
                        name,
                        entry,
                        owner=core_owner,
                        domain=cfg["domain_code"],
                        shared=lookup_tables,
                        source=inventory["tables"],
                        definitions=definitions,
                    )
                except KeyError as exc:
                    raise ValueError(
                        f"Missing source evidence for {prefix} in {name}"
                    ) from exc
                except ValueError as exc:
                    raise ValueError(f"{prefix} in {name} failed. {exc}") from exc
                pending.discard((prefix, row["euid"], row["euid_seq"]))
                continue
            if not _historical_row(row, cfg):
                raise ValueError(
                    f"{prefix} in {name} has a different domain, issuer or binding"
                )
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
                ):
                    raise ValueError(
                        f"{prefix} has no original application template at uid {uid}"
                    )
                if coordinates == _APP_REFERENCE:
                    if (
                        prefix != EXTERNAL_REFERENCE_PREFIX
                        or template["tenant_id"] is not None
                        or governance.prefix_ownership.get(
                            (cfg["domain_code"], template["euid_prefix"])
                        )
                        != cfg["owner_repo_name"]
                        or _template_signature(parent) != _APP_REFERENCE_SIGNATURE
                    ):
                        raise ValueError(
                            "Unrecognized archived application reference template"
                        )
                elif coordinates in definitions:
                    _require_template(parent, definitions[coordinates], prefix)
                else:
                    raise ValueError(
                        f"{prefix} has an unknown original template at uid {uid}"
                    )
                authenticated[uid, prefix] = coordinates
            if _coordinates(row) != authenticated[uid, prefix]:
                raise ValueError("Instance and original core template differ")
            if (
                authenticated[uid, prefix] == _APP_REFERENCE
                and row["polymorphic_discriminator"] != "generic_instance"
            ):
                raise ValueError("Archived reference has a different instance type")
    if pending:
        raise ValueError("Historical sample absent from the original table")
    return tables
