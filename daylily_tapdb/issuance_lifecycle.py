"""Receipt-bound prospective native allocator transitions for existing issuers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from sqlalchemy import text

from daylily_tapdb import __version__
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.identity_inventory import physical_target
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config
from daylily_tapdb.runtime_principal import (
    RuntimePrincipalError,
    _ident,
    _seal,
    _target,
    _write_receipt,
    build_runtime_principal_binding_plan,
    grant_proven_runtime_sequences,
    operator_connection,
)
from daylily_tapdb.security_context import (
    Attribution,
    TapdbTransactionContext,
    apply_transaction_context,
    assert_operator_role,
)
from daylily_tapdb.sequences import ensure_instance_prefix_sequence

_FORMAT = "tapdb-issuance-transition/v1"
_CHECKS = {"tapdb_issuance_profile_mode_check", "tapdb_issuance_profile_check"}


class IssuanceTransitionError(RuntimePrincipalError):
    """The explicit prospective transition or its reviewed receipt is invalid."""


def _profiles(
    cfg: Mapping[str, Any],
    expected: Mapping[str, Any],
    requested: Mapping[str, Any],
) -> tuple[IssuanceProfile, IssuanceProfile]:
    before, after = (
        IssuanceProfile.from_mapping(expected),
        IssuanceProfile.from_mapping(requested),
    )
    if profile_from_config(cfg) != before:
        raise IssuanceTransitionError(
            "The config must retain the expected old profile until apply succeeds"
        )
    if before.version == 2 and after.version != 2:
        raise IssuanceTransitionError(
            "A Meridian 2 issuer cannot downgrade to historical issuance"
        )
    if after.version == 2:
        if before == after:
            raise IssuanceTransitionError(
                "An issuance transition requires a changed profile"
            )
        return before, after
    if before.role_prefixes is not None or after.role_prefixes is not None:
        base_before, base_after = before.to_dict(), after.to_dict()
        old = base_before.pop("role_prefixes", None)
        new = base_after.pop("role_prefixes", None)
        if old == new or base_before != base_after:
            raise IssuanceTransitionError(
                "Change only the prospective role allocations in this transition"
            )
        return before, after
    canonical_change = before.mode == after.mode == "canonical"
    split_change = (
        before.mode in {"single_prefix", "template_split"}
        and after.mode == "template_split"
    )
    template_change = (
        (canonical_change or split_change)
        and before.prefix == after.prefix
        and (
            after.template_prefix is not None
            and before.template_prefix != after.template_prefix
            and before.external_reference_prefix == after.external_reference_prefix
        )
    )
    reference_change = (
        canonical_change
        and before.template_prefix == after.template_prefix
        and (
            after.external_reference_prefix is not None
            and before.external_reference_prefix != after.external_reference_prefix
        )
    )
    if not (template_change or reference_change):
        raise IssuanceTransitionError(
            "Change exactly one prospective template or canonical external-reference allocator"
        )
    return before, after


def _governance(cfg: Mapping[str, Any], after: IssuanceProfile) -> dict[str, Any]:
    governance = GovernanceContext.for_config(cfg, after)
    governance.require_profile(after)
    owners = {
        entity: (prefix, after.identity_prefix_owner(entity, cfg["owner_repo_name"]))
        for entity, prefix in after.identity_prefixes().items()
    }
    if after.role_prefixes is not None:
        for prefix in after.role_prefixes.prefixes():
            owners[f"role:{prefix}"] = (prefix, cfg["owner_repo_name"])
    elif after.external_reference_prefix:
        owners["external_reference"] = (
            after.external_reference_prefix,
            cfg["owner_repo_name"],
        )
    return {
        "governed_claims": [
            {
                "entity": entity,
                "domain_code": governance.domain_code,
                "site": governance.site,
                "prefix": prefix,
                "owner_repo_name": owner,
            }
            for entity, (prefix, owner) in sorted(owners.items())
        ],
        "issuance_policy": {
            **governance.effective_policy(),
            "wire_version": after.euid_format()["spec_version"],
            "library_version": version("meridian-euid"),
        },
        "effective_roles": (
            after.role_prefixes.effective_policy()
            if after.role_prefixes
            else {
                "identity_prefixes": after.identity_prefixes(),
                "external_reference": after.external_reference_prefix,
            }
        ),
    }


def _displaced_runtime_grants(
    connection: Any,
    target: Mapping[str, Any],
    prefixes: set[str],
) -> list[dict[str, Any]]:
    """Capture the runtime's direct grants on allocators leaving its policy."""
    if not prefixes:
        return []
    rows = connection.execute(
        text("""
        SELECT c.oid::bigint AS oid, c.relname::text AS name,
               pg_catalog.pg_get_userbyid(c.relowner) AS owner,
               pg_catalog.pg_get_userbyid(a.grantor) AS grantor,
               a.privilege_type AS privilege, a.is_grantable AS grantable
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
        JOIN pg_catalog.pg_roles r ON r.oid = a.grantee
        WHERE n.nspname = :schema AND c.relkind = 'S'
          AND c.relname = ANY(:names) AND r.rolname = :runtime
        ORDER BY c.relname, a.privilege_type, a.grantor
    """),
        {
            "schema": target["schema_name"],
            "runtime": target["user"],
            "names": [p.lower() + "_instance_seq" for p in sorted(prefixes)],
        },
    ).mappings()
    grants = []
    for row in rows:
        if (
            row["owner"] != target["operator_user"]
            or row["grantor"] != row["owner"]
            or row["privilege"] not in {"SELECT", "USAGE"}
            or row["grantable"]
        ):
            raise IssuanceTransitionError(
                f"Unexpected existing allocator grant on {row['name']}"
            )
        grants.append(dict(row))
    return grants


def require_identity_bindings(
    connection: Any, target: Mapping[str, Any], profile: IssuanceProfile
) -> list[dict[str, Any]]:
    """Require the stored core allocator bindings of the selected issuer."""
    schema = _ident(target["schema_name"])
    bindings = [
        dict(row)
        for row in connection.execute(
            text(f"""
        SELECT entity, prefix FROM {schema}.tapdb_identity_prefix_config
        WHERE domain_code=:domain AND issuer_app_code=:owner ORDER BY entity
    """),
            {"domain": target["domain_code"], "owner": target["owner_repo_name"]},
        ).mappings()
    ]
    if {
        row["entity"]: row["prefix"] for row in bindings
    } != profile.identity_prefixes():
        raise IssuanceTransitionError(
            "Persisted native identity bindings do not match the exact old profile"
        )
    return bindings


def _plan(
    connection: Any,
    cfg: Mapping[str, Any],
    before: IssuanceProfile,
    after: IssuanceProfile,
    attribution: Attribution,
) -> dict[str, Any]:
    target = _target(cfg)
    assert_operator_role(
        connection,
        schema_name=target["schema_name"],
        operator_user=target["operator_user"],
    )
    apply_transaction_context(
        connection,
        TapdbTransactionContext(
            config_identity=target["config_path"],
            schema_name=target["schema_name"],
            domain_code=target["domain_code"],
            owner_repo_name=target["owner_repo_name"],
            tenant_id=target["tenant_id"] or None,
            actor=attribution.actor_subject,
            allow_global_rows=target["allow_global_claims"],
            additional_tenant_ids=tuple(target["additional_tenant_ids"]),
            attribution=attribution,
        ),
        assert_runtime_role=False,
    )
    schema = _ident(target["schema_name"])
    controls = [
        dict(row)
        for row in connection.execute(
            text("""
        SELECT c.oid::bigint AS oid, c.relname AS name, c.relkind AS kind,
               pg_catalog.pg_get_userbyid(c.relowner) AS owner,
               pg_catalog.pg_get_userbyid(n.nspowner) AS schema_owner
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=:schema
          AND c.relname IN ('tapdb_issuance_profile', 'tapdb_identity_prefix_config')
        ORDER BY c.relname
    """),
            {"schema": target["schema_name"]},
        ).mappings()
    ]
    if len(controls) != 2 or any(
        row["kind"] != "r"
        or row["owner"] != target["operator_user"]
        or row["schema_owner"] != target["operator_user"]
        for row in controls
    ):
        raise IssuanceTransitionError(
            "Both native issuance control tables must have the exact configured operator owner"
        )
    profile = connection.execute(
        text(f"""
        SELECT pg_catalog.to_jsonb(p) FROM {schema}.tapdb_issuance_profile p
        WHERE domain_code=:domain AND issuer_app_code=:owner
    """),
        {"domain": target["domain_code"], "owner": target["owner_repo_name"]},
    ).scalar_one_or_none()
    expected_fields = before.native_fields()
    if profile is None or any(
        profile.get(key) != value for key, value in expected_fields.items()
    ):
        raise IssuanceTransitionError(
            "Persisted issuance profile does not match the exact expected old profile"
        )
    if not expected_fields.keys() <= profile.keys():
        raise IssuanceTransitionError(
            "Apply the TapDB 15 versioned issuance migration before changing a profile"
        )
    profile_oid = next(
        row["oid"] for row in controls if row["name"] == "tapdb_issuance_profile"
    )
    constraints = [
        dict(row)
        for row in connection.execute(
            text("""
        SELECT conname AS name, pg_catalog.pg_get_constraintdef(oid) AS definition
        FROM pg_catalog.pg_constraint WHERE conrelid=:oid AND contype='c' ORDER BY conname
    """),
            {"oid": profile_oid},
        ).mappings()
    ]
    if not _CHECKS <= {row["name"] for row in constraints}:
        raise IssuanceTransitionError(
            "The profile table lacks the native profile constraints required for this upgrade"
        )
    bindings = require_identity_bindings(connection, target, before)
    reference_change = (
        before.external_reference_prefix != after.external_reference_prefix
    )
    role_change = after.version == 2 or before.role_prefixes != after.role_prefixes
    if role_change:
        allocators = set(after.identity_prefixes().values())
        if after.role_prefixes is not None:
            allocators.update(after.role_prefixes.prefixes())
        elif after.external_reference_prefix:
            allocators.add(after.external_reference_prefix)
        operation = "role-prefix-transition"
        changes = [
            "Provision the configured role allocators through native per-prefix sequences",
            "Update the issuer's role policy and core identity bindings in the same transaction",
        ]
    else:
        allocator = (
            after.external_reference_prefix
            if reference_change
            else after.template_prefix
        )
        allocators = {allocator}
        operation = (
            "external-reference-prefix-transition"
            if reference_change
            else "template-prefix-transition"
        )
        changes = [
            f"Provision {allocator} through the native sequence service",
            "Replace the prospective allocator for the selected native identity",
        ]
    sequences = connection.execute(
        text("""
        SELECT c.oid::bigint AS oid, c.relname AS name, c.relkind AS kind,
               pg_catalog.pg_get_userbyid(c.relowner) AS owner,
               pg_catalog.obj_description(c.oid, 'pg_class') AS annotation
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=:schema AND c.relname=ANY(:names)
    """),
        {
            "schema": target["schema_name"],
            "names": [
                prefix.lower() + "_instance_seq" for prefix in sorted(allocators)
            ],
        },
    ).mappings()
    by_name = {row["name"]: dict(row) for row in sequences}
    catalog = [
        {
            "prefix": prefix,
            "previous_catalog_entry": by_name.get(prefix.lower() + "_instance_seq"),
        }
        for prefix in sorted(allocators)
    ]
    details = (
        {"role_allocators": catalog}
        if role_change
        else {
            (
                "external_reference_allocator"
                if reference_change
                else "template_allocator"
            ): catalog[0]
        }
    )
    if role_change:
        # Historical runtimes can also hold template, stored-row and annotated
        # allocator grants. The native binding policy owns their classification.
        previous = {
            sequence["mapping"]["prefix"]
            for sequence in build_runtime_principal_binding_plan(connection, cfg)[
                "sequence_bindings"
            ].values()
            if sequence["mapping"]["kind"] == "prefix"
        }
        displaced = previous - allocators
        if after.prefix:
            displaced.discard(after.prefix)
        details["displaced_runtime_grants"] = _displaced_runtime_grants(
            connection, target, displaced
        )
        changes.append(
            "Release the recorded direct grants on displaced allocators and regrant those still in use"
        )
    return _seal(
        {
            "format": _FORMAT,
            "operation": operation,
            "status": "planned",
            "native_version": __version__,
            "target": target,
            "physical_target": physical_target(connection, target),
            "operator": target["operator_user"],
            "attribution": asdict(attribution),
            "expected_profile": before.to_dict(),
            "euid_format": {
                "current": before.euid_format(),
                "proposed": after.euid_format(),
                "changes": before.version != after.version,
                "requires_acceptance": after.spec_version
                if before.version != after.version
                else None,
                "warning": (
                    "Breaking change for newly issued EUIDs. The check character "
                    "moves from its own field to the end of the body. Readers "
                    "must handle both stored formats before apply. Existing IDs "
                    "will not be rewritten."
                    if before.version != after.version
                    else None
                ),
            },
            "new_profile": after.to_dict(),
            **_governance(cfg, after),
            "controls": controls,
            "profile_row": profile,
            "identity_bindings": bindings,
            "profile_constraints": constraints,
            **details,
            "changes": [
                *changes,
                "Grant proven native allocator usage to the existing constrained runtime",
            ],
            "preserved": [
                "all persisted EUIDs",
                "all template definitions",
                "all object rows and history",
                "base allocator and its sequence position",
                "domain and owner",
                "runtime scope and producer",
            ],
        }
    )


def transition_issuance_profile(
    cfg: Mapping[str, Any],
    *,
    expected_profile: Mapping[str, Any],
    new_profile: Mapping[str, Any],
    attribution: Attribution,
    receipt_path: Path,
    apply: bool = False,
    preview_only: bool = False,
    accept_euid_format_change: str | None = None,
) -> dict[str, Any]:
    """Plan/apply a prospective split, retaining all previously issued objects.

    Apply consumes its unchanged plan receipt. The database changes and grants
    commit together; configuration is deliberately updated separately afterward.
    """
    if preview_only and apply:
        raise IssuanceTransitionError("A preview cannot change an issuance profile")
    if not isinstance(attribution, Attribution):
        raise IssuanceTransitionError("Explicit operator Attribution is required")
    before, after = _profiles(cfg, expected_profile, new_profile)
    changes_format = before.version != after.version
    if accept_euid_format_change is not None and not (apply and changes_format):
        raise IssuanceTransitionError(
            "Only supply --accept-euid-format-change on apply of a format change"
        )
    if apply and changes_format and accept_euid_format_change != after.spec_version:
        raise IssuanceTransitionError(
            "New EUIDs will use two hyphens instead of three. Existing IDs retain "
            "their original format. Review reader compatibility and explicitly "
            f"accept the change with --accept-euid-format-change {after.spec_version}"
        )
    target = _target(cfg)
    receipt_path = Path(receipt_path)
    if not receipt_path.is_absolute():
        raise IssuanceTransitionError("receipt_path must be absolute")
    result_path = receipt_path.with_name(receipt_path.stem + ".result.json")
    reviewed = None
    if apply:
        reviewed = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(reviewed, dict) or reviewed != _seal(reviewed):
            raise IssuanceTransitionError(
                "Issuance transition receipt has an invalid native digest"
            )
        if result_path.exists():
            raise IssuanceTransitionError(
                "Issuance transition result already exists; do not replay"
            )
    elif not preview_only and (receipt_path.exists() or result_path.exists()):
        raise IssuanceTransitionError("Issuance transition receipt path must be unused")
    with operator_connection(
        cfg, isolation_level="SERIALIZABLE", read_only=not apply
    ) as connection:
        if apply:
            # Acquire native identity-table locks before the profile locks,
            # matching the INSERT -> allocator lookup order of runtime writes.
            schema = _ident(target["schema_name"])
            connection.execute(
                text(
                    "LOCK TABLE "
                    + ", ".join(
                        f"{schema}.{_ident(name)}"
                        for name in (
                            "generic_template",
                            "generic_instance",
                            "generic_instance_lineage",
                            "audit_log",
                            "tapdb_issuance_profile",
                            "tapdb_identity_prefix_config",
                        )
                    )
                    + " IN ACCESS EXCLUSIVE MODE"
                )
            )
        plan = _plan(connection, cfg, before, after, attribution)
        if not apply:
            if not preview_only:
                _write_receipt(receipt_path, plan)
            return plan
        if reviewed != plan:
            raise IssuanceTransitionError(
                "Issuance transition receipt is stale or does not match the exact request"
            )
        params = {
            "domain": target["domain_code"],
            "owner": target["owner_repo_name"],
            "mode": after.mode,
            "version": after.version,
            "spec_version": after.spec_version,
            "site": after.site,
            "registry_revision": after.registry_revision,
            "prefix": after.prefix,
            "template_prefix": after.template_prefix,
            "reference_prefix": after.external_reference_prefix,
            "roles": json.dumps(after.role_prefixes.to_dict())
            if after.role_prefixes
            else None,
        }
        if plan["operation"] == "role-prefix-transition":
            for item in plan["role_allocators"]:
                ensure_instance_prefix_sequence(connection, item["prefix"])
            connection.execute(
                text(f"""
                UPDATE {schema}.tapdb_identity_prefix_config SET prefix=:new_prefix, updated_dt=CURRENT_TIMESTAMP
                WHERE entity=:entity AND domain_code=:domain AND issuer_app_code=:owner
            """),
                [
                    {**params, "entity": entity, "new_prefix": prefix}
                    for entity, prefix in after.identity_prefixes().items()
                ],
            )
        elif plan["operation"] == "external-reference-prefix-transition":
            ensure_instance_prefix_sequence(connection, after.external_reference_prefix)
        else:
            ensure_instance_prefix_sequence(connection, after.template_prefix)
            connection.execute(
                text(f"""
                UPDATE {schema}.tapdb_identity_prefix_config SET prefix=:template_prefix, updated_dt=CURRENT_TIMESTAMP
                WHERE entity='generic_template' AND domain_code=:domain AND issuer_app_code=:owner
            """),
                params,
            )
        connection.execute(
            text(f"""
            UPDATE {schema}.tapdb_issuance_profile
              SET version=:version, spec_version=:spec_version, site=:site,
                  registry_revision=:registry_revision, prefix=:prefix, mode=:mode,
                  template_prefix=:template_prefix, external_reference_prefix=:reference_prefix,
                  role_prefixes=CAST(:roles AS jsonb)
            WHERE domain_code=:domain AND issuer_app_code=:owner
        """),
            params,
        )
        # Some old allocators have no stored rows or other active bindings. Drop
        # only their reviewed direct grants before the normal classifier runs.
        # It restores every still-proven grant and enforces the existing limits.
        for previous in plan.get("displaced_runtime_grants", []):
            sequence = f"{schema}.{_ident(previous['name'])}"
            runtime = _ident(target["user"])
            connection.execute(
                text(
                    f"REVOKE {previous['privilege']} ON SEQUENCE {sequence} FROM {runtime} RESTRICT"
                )
            )
        grants = grant_proven_runtime_sequences(
            connection, {**cfg, "issuance_profile": after.to_dict()}
        )
    retained = {grant["name"] for grant in grants}
    result = _seal(
        {
            "format": _FORMAT,
            "operation": plan["operation"],
            "status": "applied",
            "native_version": __version__,
            "plan_sha256": plan["sha256"],
            "target": target,
            "physical_target": plan["physical_target"],
            "operator": target["operator_user"],
            "attribution": asdict(attribution),
            "previous_profile": before.to_dict(),
            "euid_format": plan["euid_format"],
            "accepted_euid_spec_version": accept_euid_format_change,
            "new_profile": after.to_dict(),
            "governed_claims": plan["governed_claims"],
            "issuance_policy": plan["issuance_policy"],
            "retired_runtime_grants": [
                grant
                for grant in plan.get("displaced_runtime_grants", [])
                if grant["name"] not in retained
            ],
            "grants": grants,
            "preserved": plan["preserved"],
            "applied_at": datetime.now(UTC).isoformat(),
            "next_action": "Use db-config update --issuance-profile-json with new_profile, then restart consumers",
        }
    )
    _write_receipt(result_path, result)
    return result
