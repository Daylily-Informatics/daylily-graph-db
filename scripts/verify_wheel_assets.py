"""Verify release metadata and the runtime assets shipped in one wheel."""

from __future__ import annotations

import argparse
import email
import zipfile
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-version", default=None)
    parser.add_argument("--dist-dir", type=Path, default=Path("dist"))
    return parser


def main() -> None:
    args = _parser().parse_args()
    wheels = sorted(args.dist_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit(
            f"expected exactly one wheel in {args.dist_dir}, found {len(wheels)}"
        )
    with zipfile.ZipFile(wheels[0]) as wheel:
        names = set(wheel.namelist())
        metadata_names = [
            name for name in names if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_names) != 1:
            raise SystemExit(
                f"expected one wheel METADATA file, found {len(metadata_names)}"
            )
        metadata = email.message_from_bytes(wheel.read(metadata_names[0]))

    if metadata.get("Name") != "daylily-tapdb":
        raise SystemExit(f"unexpected package name: {metadata.get('Name')!r}")
    version = str(metadata.get("Version") or "")
    if args.expected_version and version != args.expected_version:
        raise SystemExit(
            f"wheel version {version!r} does not match {args.expected_version!r}"
        )
    requirements = metadata.get_all("Requires-Dist") or []
    if "meridian-euid==2.0.1" not in requirements:
        raise SystemExit("wheel does not require exact meridian-euid==2.0.1")

    required = (
        "daylily_tapdb/advisory_locks.py",
        "daylily_tapdb/external_reference_audit.py",
        "daylily_tapdb/external_references.py",
        "daylily_tapdb/federation.py",
        "daylily_tapdb/gui/auth_routes.py",
        "daylily_tapdb/gui/router.py",
        "daylily_tapdb/gui/static/js/tapdb-graph.js",
        "daylily_tapdb/gui/templates/graph.html",
        "daylily_tapdb/migration_identity.py",
        "daylily_tapdb/identity_inventory.py",
        "daylily_tapdb/principal_census.py",
        "daylily_tapdb/cli/census.py",
        "daylily_tapdb/sequences.py",
        "daylily_tapdb/sequence_fence.py",
        "daylily_tapdb/runtime_principal.py",
        "daylily_tapdb/runtime_catalog_contract.py",
        "daylily_tapdb/backup/source_contract.py",
        "daylily_tapdb/backup/recovery.py",
        "daylily_tapdb/cli/identity.py",
        "daylily_tapdb/cli/sequences.py",
        "daylily_tapdb/cli/runtime_principal.py",
        "daylily_tapdb/runtime_info.py",
        "daylily_tapdb/security_context.py",
        "daylily_tapdb/services/object_operations.py",
        "daylily_tapdb/templates/repository.py",
        "daylily_tapdb/web/dag_v2.py",
        "daylily_tapdb/core_config/system/external_identifier.json",
        "daylily_tapdb/core_config/system/external_reference.json",
        "docs/consumer-discoverability-guide.md",
        "docs/external-references-and-federation.md",
        "docs/service-readiness.md",
        "schema/tapdb_schema.sql",
        "schema/rls.sql",
        "schema/allocator_functions.sql",
        "schema/runtime_identity_authorization.sql",
        "schema/object_reference_access.sql",
        "schema/pre_adoption_10_1_11/allocator_functions.sql",
        "schema/pre_adoption_10_1_11/rls.sql",
        "schema/pre_adoption_10_1_11/runtime_identity_authorization.sql",
        "daylily_tapdb/core_config/system/external_reference_base23.json",
        "docs/upgrading-to-15.md",
        "schema/migrations/20261213_150000_versioned_meridian_issuance.sql",
        "schema/migrations/20260902_010000_natural_identity_and_owner_uniqueness.sql",
        "schema/migrations/20260902_010100_legacy_outbox_message_conversion.sql",
        "schema/migrations/20260902_020000_force_rls_and_audit_attribution.sql",
        "schema/migrations/20260903_031820_runtime_ddl_guard.sql",
        "schema/migrations/20260904_061819_tenant_scoped_natural_identity.sql",
        "schema/migrations/20260910_203200_aurora_operator_principals.sql",
        "schema/migrations/20260910_220000_sequence_prefix_bindings.sql",
        "schema/migrations/20260910_233000_pin_managed_allocator_resolution.sql",
    )
    missing = [
        item for item in required if not any(name.endswith(item) for name in names)
    ]
    if missing:
        raise SystemExit("wheel missing: " + ", ".join(missing))

    forbidden = (
        "admin/main.py",
        "daylily_tapdb/web/dag.py",
        "daylily_tapdb/web/factory.py",
        "daylily_tapdb/gui/templates/external_link.html",
    )
    surviving = [
        item for item in forbidden if any(name.endswith(item) for name in names)
    ]
    if surviving:
        raise SystemExit("wheel retains removed web assets: " + ", ".join(surviving))
    print(f"verified {wheels[0].name}: version={version}, meridian-euid==2.0.1")


if __name__ == "__main__":
    main()
