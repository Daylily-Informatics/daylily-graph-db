import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

import daylily_tapdb.migration_identity as migration_identity
from daylily_tapdb.migration_identity import (
    MigrationPreflightError,
    MigrationReceiptMismatchError,
    _migration_assets,
    _sha256,
    _strip_transaction_control,
    _verify_preservation,
    write_json_receipt,
)


def test_migration_hash_matches_prior_canonical_receipt_bytes():
    row = {"columns": {"é": 'quoted"\n'}, "count": 3, "identity": {"uid": 7}}
    inventory = {
        "tables": {"sample": {"rows": {"z": row, "a": row}}, "empty": {"rows": {}}}
    }
    snapshot = {
        "tables": {"sample": {"rows": [row, row]}, "empty": {"rows": []}},
        "identity_inventory": inventory,
        "source_contract": {"identity_inventory": inventory},
        "values": [None, True, False, -1.25],
    }
    for payload in (snapshot, {"postflight": snapshot, "status": "applied"}):
        original = json.dumps(
            payload,
            default=migration_identity._jsonable,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        assert _sha256(payload) == hashlib.sha256(original.encode("utf-8")).hexdigest()


def test_migration_counts_weight_repeated_rows_and_exclude_unknown_deletion_state():
    rows = {
        str(i): {"columns": {"is_deleted": _sha256(value)}, "count": i}
        for i, value in enumerate((False, True, None), 2)
    }
    table = {
        "columns": [],
        "primary_key": [],
        "immutable_columns": [],
        "rows": rows,
        "row_count": 9,
    }
    result = migration_identity._migration_tables({"tables": {"sample": table}})[
        "sample"
    ]
    assert (result["active_count"], result["soft_deleted_count"]) == (2, 3)


def test_adoption_never_acquires_a_fence_from_the_target_or_another_journal(tmp_path):
    from daylily_tapdb.identity_inventory import seal_receipt
    from daylily_tapdb.integrity_lifecycle import adopt_integrity, apply_adoption

    reviewed = tmp_path / "original"
    replacement = tmp_path / "replacement"
    cfg = {"database": "source"}
    plan = seal_receipt(
        {
            "schema_version": "tapdb.integrity-adoption/v2",
            "history": {"receipts_dir": str(reviewed)},
        }
    )
    with pytest.raises(ValueError, match="independent control database"):
        adopt_integrity(cfg, cfg, plan=plan, receipts_dir=reviewed)
    with pytest.raises(ValueError, match="reviewed original receipts_dir"):
        adopt_integrity(
            cfg, {"database": "control"}, plan=plan, receipts_dir=replacement
        )
    with pytest.raises(ValueError, match="reviewed original journal"):
        apply_adoption(
            object(), cfg, plan=plan, receipts_dir=replacement, fence_receipt={}
        )


def test_adoption_requires_the_complete_integrity_template_set(monkeypatch):
    from daylily_tapdb.integrity_lifecycle import _integrity_templates
    from daylily_tapdb.templates import loader

    monkeypatch.setattr(loader, "load_template_configs", lambda root: [])
    with pytest.raises(ValueError, match="exact installed TapDB 11 template"):
        _integrity_templates()


def test_epoch_origin_must_identify_its_owning_workflow():
    from daylily_tapdb.integrity_lifecycle import _establish_epoch

    with pytest.raises(ValueError, match="explicit adoption or restore origin"):
        _establish_epoch(object(), {}, origin="migration")


def test_identity_migration_leaves_existing_values_null():
    migration = (
        Path(__file__).resolve().parents[1]
        / "schema"
        / "migrations"
        / "20260902_010000_natural_identity_and_owner_uniqueness.sql"
    ).read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS identity_key VARCHAR(512)" in migration
    assert "UPDATE generic_instance" not in migration
    assert "issuer_app_code" in migration


def test_legacy_outbox_migration_preserves_uuid_and_records_sha256_mapping():
    migration = (
        Path(__file__).resolve().parents[1]
        / "schema"
        / "migrations"
        / "20260902_010100_legacy_outbox_message_conversion.sql"
    ).read_text(encoding="utf-8")
    assert "legacy_row.event_id" in migration
    assert "machine_uuid" in migration
    assert "old_outbox_id" in migration
    assert "old_event_id" in migration
    assert "sha256" in migration
    assert "set_config('TimeZone', 'UTC', true)" in migration
    assert "legacy_row.created_dt" in migration
    assert "tapdb-allow-column: outbox_event.message_uid" not in migration
    assert "tapdb-transformation: outbox_event.message_uid" in migration


def test_transaction_markers_are_removed_before_guarded_execution():
    source = "BEGIN;\nSELECT 1;\nCOMMIT;\n"
    assert _strip_transaction_control(source).strip() == "SELECT 1;"


@pytest.mark.parametrize(
    "mutation",
    [
        None,
        "missing_marker",
        "wrong_prefix",
        "lost_old_proof",
        "duplicate",
        "ownership_kind",
        "unknown_proof",
    ],
)
def test_prefix_annotation_is_exact_additive_evidence(mutation):
    from copy import deepcopy

    before = {
        "name": "msg_instance_seq",
        "mapping": {
            "kind": "prefix",
            "prefix": "MSG",
            "evidence": [
                {
                    "source": "explicit_source_contract",
                    "evidence": "verified SQL source",
                }
            ],
        },
    }
    after = deepcopy(before)
    annotation = {
        "source": "catalog_annotation",
        "annotation": "tapdb-prefix-binding/v1:MSG",
    }
    after["mapping"]["evidence"].insert(0, annotation)
    preflight = {
        "pending_migrations": [
            {
                "allowed_prefix_annotations": [
                    {"name": "msg_instance_seq", "annotation": annotation["annotation"]}
                ]
            }
        ]
    }
    if mutation == "missing_marker":
        preflight["pending_migrations"] = []
    elif mutation == "wrong_prefix":
        after["mapping"]["prefix"] = "WX"
    elif mutation == "lost_old_proof":
        after["mapping"]["evidence"].pop()
    elif mutation == "duplicate":
        after["mapping"]["evidence"].append(annotation)
    elif mutation == "ownership_kind":
        after["mapping"]["kind"] = "unmapped"
    elif mutation == "unknown_proof":
        after["mapping"]["evidence"].append({"source": "invented"})
    if mutation is None:
        migration_identity._verify_added_prefix_annotation(preflight, before, after)
    else:
        with pytest.raises(MigrationReceiptMismatchError, match="mapping changed"):
            migration_identity._verify_added_prefix_annotation(preflight, before, after)


@pytest.mark.parametrize(
    "mutation",
    [None, "undeclared_rows", "old_row_changed", "wrong_prefix", "unknown_table"],
)
def test_new_rows_may_add_only_true_stored_prefix_evidence(mutation):
    from copy import deepcopy

    before = {
        "name": "msg_instance_seq",
        "mapping": {
            "kind": "prefix",
            "prefix": "MSG",
            "evidence": [
                {
                    "source": "explicit_source_contract",
                    "evidence": "verified SQL source",
                }
            ],
        },
    }
    after = deepcopy(before)
    after["mapping"]["evidence"].insert(
        0, {"source": "stored_rows", "table": "generic_instance"}
    )
    preflight = {
        "pending_migrations": [{"allowed_new_rows": ["generic_instance"]}],
        "identity_inventory": {"tables": {"generic_instance": {"rows": {}}}},
    }
    postflight = {
        "identity_inventory": {
            "tables": {
                "generic_instance": {
                    "rows": {"new-pk-hash": {"identity": {"euid_prefix": "MSG"}}}
                }
            }
        }
    }
    if mutation == "undeclared_rows":
        preflight["pending_migrations"] = []
    elif mutation == "old_row_changed":
        preflight["identity_inventory"]["tables"]["generic_instance"]["rows"] = {
            "new-pk-hash": {"identity": {"euid_prefix": "WX"}}
        }
    elif mutation == "wrong_prefix":
        postflight["identity_inventory"]["tables"]["generic_instance"]["rows"][
            "new-pk-hash"
        ]["identity"]["euid_prefix"] = "WX"
    elif mutation == "unknown_table":
        after["mapping"]["evidence"][0]["table"] = "unrelated_history"
    if mutation is None:
        migration_identity._verify_added_prefix_annotation(
            preflight, before, after, postflight=postflight
        )
    else:
        with pytest.raises(MigrationReceiptMismatchError, match="mapping changed"):
            migration_identity._verify_added_prefix_annotation(
                preflight, before, after, postflight=postflight
            )


def test_table_schema_authority_is_exact_and_bound_to_the_migration_hash(tmp_path):
    migration = tmp_path / "20260910_235958_exact_schema.sql"
    migration.write_text(
        "-- tapdb-allow-schema: generic_instance\n"
        "-- tapdb-allow-new-table: explicit_history_mapping\nSELECT 1;\n",
        encoding="utf-8",
    )
    original = _migration_assets(tmp_path)[0]
    assert original["allowed_schema_tables"] == ["generic_instance"]
    assert original["allowed_new_tables"] == ["explicit_history_mapping"]
    migration.write_text(
        "-- tapdb-allow-schema: generic_template\n"
        "-- tapdb-allow-new-table: explicit_history_mapping\nSELECT 1;\n",
        encoding="utf-8",
    )
    assert _migration_assets(tmp_path)[0]["sha256"] != original["sha256"]


@pytest.mark.parametrize(
    "catalog_field", ["owner", "policies", "triggers", "dependencies"]
)
def test_canonical_table_declarations_do_not_waive_unknown_historical_catalog(
    catalog_field,
):
    from copy import deepcopy

    from daylily_tapdb.identity_inventory import seal_receipt
    from tests.test_identity_inventory import snapshot

    original = snapshot()
    modified = deepcopy(original)
    modified["tables"]["history"][catalog_field] = (
        "different_owner" if catalog_field == "owner" else ["unapproved catalog change"]
    )
    modified = seal_receipt(modified)
    preflight = {
        "identity_inventory": original,
        "pending_migrations": [
            {
                "allowed_schema_tables": ["generic_instance", "generic_template"],
                "allowed_new_tables": [],
            }
        ],
    }
    with pytest.raises(
        MigrationReceiptMismatchError, match="physical identity preservation"
    ):
        migration_identity._verify_physical_preservation(
            preflight, {"identity_inventory": modified}, {}, set()
        )


def test_runner_expands_canonical_rls_and_binds_it_into_asset_fingerprint(
    tmp_path: Path,
):
    schema_root = tmp_path / "schema"
    migrations = schema_root / "migrations"
    migrations.mkdir(parents=True)
    include = schema_root / "rls.sql"
    include.write_text("SELECT 1;\n", encoding="utf-8")
    migration = migrations / "20260902_020000_rls.sql"
    migration.write_text(
        "-- tapdb-allow-column: audit_log.changed_by\n"
        "-- tapdb-transformation: "
        "audit_log.changed_by:null_or_empty_to_pre92_unattributed_v1\n"
        "-- tapdb-include: ../rls.sql\n",
        encoding="utf-8",
    )

    first = _migration_assets(migrations)[0]
    assert first["expanded_source"].endswith("SELECT 1;\n")
    assert "tapdb-include" not in first["expanded_source"]
    assert first["allowed_columns"] == ["audit_log.changed_by"]

    include.write_text("SELECT 2;\n", encoding="utf-8")
    second = _migration_assets(migrations)[0]
    assert second["sha256"] != first["sha256"]


def test_declared_backfills_have_explicit_preservation_allow_markers():
    migrations = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    validator = (
        migrations / "20260612_154200_add_template_validator_ref.sql"
    ).read_text(encoding="utf-8")
    rls = (
        migrations / "20260902_020000_force_rls_and_audit_attribution.sql"
    ).read_text(encoding="utf-8")
    runtime_ddl_guard = (
        migrations / "20260903_031820_runtime_ddl_guard.sql"
    ).read_text(encoding="utf-8")
    tenant_identity = (
        migrations / "20260904_061819_tenant_scoped_natural_identity.sql"
    ).read_text(encoding="utf-8")

    assert "tapdb-allow-column: generic_template.validator_ref" in validator
    assert "tapdb-transformation: generic_template.validator_ref" in validator
    assert "tapdb-allow-column: audit_log.changed_by" in rls
    assert "tapdb-transformation: audit_log.changed_by" in rls
    assert "\\ir" not in rls
    assert "REVOKE CREATE ON SCHEMA %I FROM PUBLIC" in runtime_ddl_guard
    assert "REVOKE CREATE ON SCHEMA %I FROM %I" in runtime_ddl_guard
    assert "pg_catalog.has_schema_privilege" in runtime_ddl_guard
    assert "ON DATABASE" not in runtime_ddl_guard
    assert "tapdb-allow-column:" not in runtime_ddl_guard
    assert "tapdb-allow-new-rows:" not in runtime_ddl_guard
    assert "tapdb-allow-sequence:" not in runtime_ddl_guard
    assert "tapdb-transformation:" not in runtime_ddl_guard
    assert "UPDATE generic_instance" not in tenant_identity
    assert "INSERT INTO" not in tenant_identity
    assert "nextval(" not in tenant_identity
    assert "setval(" not in tenant_identity
    assert "idx_generic_instance_natural_identity_global" in tenant_identity
    assert "idx_generic_instance_natural_identity_tenant" in tenant_identity
    assert "child_subtype = 'opaque'" in tenant_identity
    assert "public_global" in tenant_identity

    assets = {item["filename"]: item for item in _migration_assets(migrations)}
    assert assets["20260612_154200_add_template_validator_ref.sql"][
        "allowed_transformations"
    ] == ["generic_template.validator_ref:null_or_empty_to_universal_pass_v1"]
    assert assets["20260902_020000_force_rls_and_audit_attribution.sql"][
        "allowed_transformations"
    ] == ["audit_log.changed_by:null_or_empty_to_pre92_unattributed_v1"]
    assert assets["20260902_010100_legacy_outbox_message_conversion.sql"][
        "allowed_transformations"
    ] == ["outbox_event.message_uid:null_to_legacy_mapping_v1"]
    guard_asset = assets["20260903_031820_runtime_ddl_guard.sql"]
    assert guard_asset["allowed_columns"] == []
    assert guard_asset["allowed_new_rows"] == []
    assert guard_asset["allowed_sequences"] == []
    assert guard_asset["allowed_transformations"] == []
    tenant_asset = assets["20260904_061819_tenant_scoped_natural_identity.sql"]
    assert tenant_asset["allowed_columns"] == []
    assert tenant_asset["allowed_new_rows"] == []
    assert tenant_asset["allowed_sequences"] == []
    assert tenant_asset["allowed_transformations"] == []


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "-- tapdb-allow-column: generic_instance.euid\n"
            "-- tapdb-transformation: "
            "outbox_event.message_uid:null_to_legacy_mapping_v1\n",
            "immutable columns cannot be allowlisted",
        ),
        (
            "-- tapdb-allow-column: audit_log.changed_by\n",
            "require an exact transformation contract",
        ),
        (
            "-- tapdb-transformation: arbitrary prose\n",
            "unknown migration transformation contract",
        ),
        (
            "-- tapdb-transformation: "
            "audit_log.changed_by:null_or_empty_to_pre92_unattributed_v1\n",
            "unused migration transformation contract",
        ),
    ],
)
def test_migration_assets_reject_unsafe_or_unpaired_transformations(
    tmp_path: Path, source: str, message: str
):
    migration = tmp_path / "20260902_019999_contract.sql"
    migration.write_text(source + "SELECT 1;\n", encoding="utf-8")

    with pytest.raises(MigrationPreflightError, match=message):
        _migration_assets(tmp_path)


def _row(*, key: int, identity: dict, hashes: dict) -> dict:
    return {
        "key": [key],
        "identity": identity,
        "column_sha256": hashes,
    }


def _preservation_receipt(*, pending: dict, tables: dict) -> dict:
    return {"pending_migrations": [pending], "tables": tables, "sequences": []}


def test_declared_literal_transformation_enforces_exact_old_and_new_values():
    marker = "generic_template.validator_ref:null_or_empty_to_universal_pass_v1"
    pending = {
        "allowed_columns": ["generic_template.validator_ref"],
        "allowed_transformations": [marker],
        "allowed_new_rows": [],
        "allowed_sequences": [],
    }
    before = _preservation_receipt(
        pending=pending,
        tables={
            "generic_template": {
                "rows": [
                    _row(
                        key=1,
                        identity={"uid": 1},
                        hashes={"uid": _sha256(1), "validator_ref": _sha256(None)},
                    )
                ]
            }
        },
    )
    after = _preservation_receipt(
        pending=pending,
        tables={
            "generic_template": {
                "rows": [
                    _row(
                        key=1,
                        identity={"uid": 1},
                        hashes={
                            "uid": _sha256(1),
                            "validator_ref": _sha256("UNIVERSAL_PASS@1"),
                        },
                    )
                ]
            }
        },
    )
    _verify_preservation(before, after)

    after["tables"]["generic_template"]["rows"][0]["column_sha256"]["validator_ref"] = (
        _sha256("UNIVERSAL_PASS@2")
    )
    with pytest.raises(MigrationReceiptMismatchError, match="invalid declared"):
        _verify_preservation(before, after)

    after["tables"]["generic_template"]["rows"][0]["column_sha256"]["validator_ref"] = (
        _sha256(None)
    )
    with pytest.raises(MigrationReceiptMismatchError, match="invalid declared"):
        _verify_preservation(before, after)


def test_declared_literal_transformation_checks_newly_added_column_values():
    marker = "generic_template.validator_ref:null_or_empty_to_universal_pass_v1"
    pending = {
        "allowed_columns": ["generic_template.validator_ref"],
        "allowed_transformations": [marker],
        "allowed_new_rows": [],
        "allowed_sequences": [],
    }
    before = _preservation_receipt(
        pending=pending,
        tables={
            "generic_template": {
                "rows": [
                    _row(
                        key=1,
                        identity={"uid": 1},
                        hashes={"uid": _sha256(1)},
                    )
                ]
            }
        },
    )
    after = _preservation_receipt(
        pending=pending,
        tables={
            "generic_template": {
                "rows": [
                    _row(
                        key=1,
                        identity={"uid": 1},
                        hashes={
                            "uid": _sha256(1),
                            "validator_ref": _sha256("UNIVERSAL_PASS@1"),
                        },
                    )
                ]
            }
        },
    )
    _verify_preservation(before, after)

    after["tables"]["generic_template"]["rows"][0]["column_sha256"]["validator_ref"] = (
        _sha256("WRONG@1")
    )
    with pytest.raises(MigrationReceiptMismatchError, match="newly added"):
        _verify_preservation(before, after)


def test_outbox_transition_is_exact_and_preserves_existing_nonnull_linkage():
    marker = "outbox_event.message_uid:null_to_legacy_mapping_v1"
    pending = {
        "allowed_columns": [],
        "allowed_transformations": [marker],
        "allowed_new_rows": ["generic_instance", "tapdb_legacy_outbox_mapping"],
        "allowed_sequences": [],
    }
    before = _preservation_receipt(
        pending=pending,
        tables={
            "outbox_event": {
                "rows": [
                    _row(
                        key=1,
                        identity={"id": 1, "message_uid": None},
                        hashes={"id": _sha256(1), "message_uid": _sha256(None)},
                    ),
                    _row(
                        key=2,
                        identity={"id": 2, "message_uid": 77},
                        hashes={"id": _sha256(2), "message_uid": _sha256(77)},
                    ),
                ]
            }
        },
    )
    after = _preservation_receipt(
        pending=pending,
        tables={
            "outbox_event": {
                "rows": [
                    _row(
                        key=1,
                        identity={"id": 1, "message_uid": 88},
                        hashes={"id": _sha256(1), "message_uid": _sha256(88)},
                    ),
                    _row(
                        key=2,
                        identity={"id": 2, "message_uid": 77},
                        hashes={"id": _sha256(2), "message_uid": _sha256(77)},
                    ),
                ]
            },
            "tapdb_legacy_outbox_mapping": {
                "rows": [
                    _row(
                        key=1,
                        identity={"old_outbox_id": 1, "message_uid": 88},
                        hashes={},
                    )
                ]
            },
        },
    )
    _verify_preservation(before, after)

    after["tables"]["outbox_event"]["rows"][1]["identity"]["message_uid"] = 99
    after["tables"]["outbox_event"]["rows"][1]["column_sha256"]["message_uid"] = (
        _sha256(99)
    )
    with pytest.raises(MigrationReceiptMismatchError, match="pre-existing.*changed"):
        _verify_preservation(before, after)


def test_outbox_transition_rejects_mapping_mismatch():
    marker = "outbox_event.message_uid:null_to_legacy_mapping_v1"
    pending = {
        "allowed_columns": [],
        "allowed_transformations": [marker],
        "allowed_new_rows": ["generic_instance", "tapdb_legacy_outbox_mapping"],
        "allowed_sequences": [],
    }
    before = _preservation_receipt(
        pending=pending,
        tables={
            "outbox_event": {
                "rows": [
                    _row(
                        key=1,
                        identity={"id": 1, "message_uid": None},
                        hashes={"id": _sha256(1), "message_uid": _sha256(None)},
                    )
                ]
            }
        },
    )
    after = _preservation_receipt(
        pending=pending,
        tables={
            "outbox_event": {
                "rows": [
                    _row(
                        key=1,
                        identity={"id": 1, "message_uid": 88},
                        hashes={"id": _sha256(1), "message_uid": _sha256(88)},
                    )
                ]
            },
            "tapdb_legacy_outbox_mapping": {
                "rows": [
                    _row(
                        key=1,
                        identity={"old_outbox_id": 1, "message_uid": 89},
                        hashes={},
                    )
                ]
            },
        },
    )
    with pytest.raises(MigrationReceiptMismatchError, match="does not match"):
        _verify_preservation(before, after)


def test_verifier_rejects_forged_immutable_allowance_even_without_asset_parsing():
    pending = {
        "allowed_columns": ["generic_instance.euid"],
        "allowed_transformations": [],
        "allowed_new_rows": [],
        "allowed_sequences": [],
    }
    receipt = _preservation_receipt(
        pending=pending,
        tables={"generic_instance": {"rows": []}},
    )
    with pytest.raises(MigrationPreflightError, match="immutable columns"):
        migration_identity._verify_preservation(receipt, receipt)


def test_verifier_rejects_populated_new_columns_on_preexisting_rows():
    pending = {
        "allowed_columns": [],
        "allowed_transformations": [],
        "allowed_new_rows": [],
        "allowed_sequences": [],
    }
    before = _preservation_receipt(
        pending=pending,
        tables={
            "generic_instance": {
                "rows": [
                    _row(
                        key=1,
                        identity={"uid": 1},
                        hashes={"uid": _sha256(1)},
                    )
                ]
            }
        },
    )
    after = _preservation_receipt(
        pending=pending,
        tables={
            "generic_instance": {
                "rows": [
                    _row(
                        key=1,
                        identity={"uid": 1, "identity_key": "forbidden:claim"},
                        hashes={
                            "uid": _sha256(1),
                            "identity_key": _sha256("forbidden:claim"),
                        },
                    )
                ]
            }
        },
    )
    with pytest.raises(MigrationReceiptMismatchError, match="identity_key.*NULL"):
        _verify_preservation(before, after)

    after_row = after["tables"]["generic_instance"]["rows"][0]
    after_row["identity"]["identity_key"] = None
    after_row["column_sha256"]["identity_key"] = _sha256(None)
    after_row["column_sha256"]["new_nonidentity"] = _sha256("backfilled")
    with pytest.raises(
        MigrationReceiptMismatchError, match="new_nonidentity.*without.*contract"
    ):
        _verify_preservation(before, after)

    after_row["column_sha256"]["new_nonidentity"] = _sha256(None)
    _verify_preservation(before, after)


def test_receipt_publish_is_exclusive_fsynced_readonly_and_symlink_safe(
    tmp_path: Path,
):
    receipt = {"receipt_version": "test/v1", "stable": [2, 1]}
    published = (tmp_path / "published.json").resolve()
    write_json_receipt(published, receipt)

    assert published.read_text(encoding="utf-8") == (
        '{\n  "receipt_version": "test/v1",\n  "stable": [\n    2,\n    1\n  ]\n}\n'
    )
    assert stat.S_IMODE(published.stat().st_mode) == 0o444
    with pytest.raises(MigrationPreflightError, match="already exists"):
        write_json_receipt(published, {"different": True})
    assert '"different"' not in published.read_text(encoding="utf-8")

    referent = tmp_path / "referent.json"
    referent.write_text("preserve-me\n", encoding="utf-8")
    symlink = tmp_path / "symlink.json"
    os.symlink(referent, symlink)
    with pytest.raises(MigrationPreflightError, match="already exists"):
        write_json_receipt(symlink, {"different": True})
    assert referent.read_text(encoding="utf-8") == "preserve-me\n"


def test_operator_context_requires_exact_config_identity_without_schema_fallback():
    class RecordingConnection:
        def __init__(self):
            self.settings = []

        def in_transaction(self):
            return True

        def execute(self, _statement, parameters):
            self.settings.append(parameters)

    connection = RecordingConnection()
    with pytest.raises(
        MigrationPreflightError,
        match="missing session.current_config_identity",
    ):
        migration_identity._apply_operator_context(
            connection,
            {
                "schema_name": "same_schema_is_not_config_identity",
                "domain_code": "Z",
                "owner_repo_name": "daylily-tapdb",
            },
        )

    assert not any(
        item.get("name") == "session.current_config_identity"
        and item.get("value") == "same_schema_is_not_config_identity"
        for item in connection.settings
    )


@pytest.mark.parametrize("missing", ["tapdb_history_epoch", "tapdb_history_baseline"])
def test_partial_history_cannot_route_through_pre_adoption_assets(missing):
    migrations = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    native = {"tapdb_history_epoch": {}, "tapdb_history_baseline": {}}
    del native[missing]
    with pytest.raises(MigrationPreflightError, match="Incomplete"):
        migration_identity._requires_adoption(migrations, {"tables": native})


@pytest.mark.parametrize(
    "column",
    [
        None,
        {
            "name": "lineage_parent_uid",
            "generated": "",
            "data_type": "text",
            "identity": "",
        },
        {
            "name": "lineage_parent_uid",
            "generated": "s",
            "data_type": "text",
            "identity": "",
            "default": "(json_addl ->> 'unrelated'::text)",
        },
    ],
)
def test_generated_endpoint_marker_is_not_general_backfill_authority(column):
    pending = {
        "allowed_transformations": [
            "audit_log.lineage_parent_uid:generated_endpoint_v1"
        ]
    }
    before = _preservation_receipt(pending=pending, tables={})
    after = dict(
        _preservation_receipt(pending={}, tables={}),
        identity_inventory={
            "tables": {"audit_log": {"columns": [column] if column else []}}
        },
    )
    with pytest.raises(
        MigrationReceiptMismatchError, match="stored endpoint projection"
    ):
        _verify_preservation(before, after)


@pytest.mark.parametrize(
    ("changed", "allowed", "advance", "error"),
    [
        ({"cache_size": 3}, True, None, "definition changed"),
        ({"owner": "other"}, True, None, "ownership"),
        ({"dependencies": ["other"]}, True, None, "ownership"),
        ({"assigned_floor": 8}, False, None, None),
        ({"last_value": 11}, False, None, "undeclared"),
        ({"last_value": 5}, True, None, "invalid identity"),
        ({"last_value": 11}, True, None, None),
        ({"last_value": 11}, False, 14, None),
        ({"last_value": 11}, False, 17, "differs from reviewed"),
    ],
)
def test_recovery_preserves_native_sequence_definition_and_exact_approved_next_value(
    changed, allowed, advance, error
):
    from tests.test_sequence_protection import state

    old = state()
    name = old["name"]
    before = dict(
        _preservation_receipt(
            pending={"allowed_sequences": [name] if allowed else []}, tables={}
        ),
        sequences=[old],
    )
    after = {"tables": {}, "sequences": [state(**changed)]}
    policy = {name: advance} if advance else {}
    if error:
        with pytest.raises(MigrationReceiptMismatchError, match=error):
            _verify_preservation(before, after, recovery_sequence_advances=policy)
    else:
        _verify_preservation(before, after, recovery_sequence_advances=policy)


@pytest.mark.parametrize(
    ("pending", "actual", "error"),
    [
        ([], 14, "undeclared sequence advance"),
        ([{"name": "object_uid_seq", "next_value": 14}], 17, "differs from reviewed"),
    ],
)
def test_unreviewed_allocator_advance_stops_before_mutation(
    tmp_path, monkeypatch, pending, actual, error
):
    from daylily_tapdb import sequences
    from tests.test_sequence_protection import inventory

    evidence = inventory()
    before = {
        "sequences": evidence["sequences"],
        "sequence_inventory": evidence,
        "pending_migrations": [{"allowed_sequences": []}],
        "allocator_recovery": {"plan": {"advances": pending}},
    }
    monkeypatch.setattr(
        sequences,
        "apply_sequence_advance_plan",
        lambda *args, **kwargs: pytest.fail(
            "unreviewed sequence change reached the allocator"
        ),
    )
    with pytest.raises(MigrationReceiptMismatchError, match=error):
        migration_identity._advance_permitted_identity_sequences(
            None,
            preflight=before,
            interim=before,
            schema_name="objects",
            writer_fence={},
            receipts_dir=tmp_path,
            retained_floors=[
                {"name": "object_uid_seq", "value": actual - 1, "source": "retained"}
            ],
        )


def test_preflight_checks_explicit_transaction_schema_and_family_directory(tmp_path):
    from types import SimpleNamespace

    connection = SimpleNamespace(in_transaction=lambda: False)
    with pytest.raises(MigrationPreflightError, match="active transaction"):
        migration_identity._apply_operator_context(connection, {})
    with pytest.raises(MigrationPreflightError, match="active transaction"):
        migration_identity.apply_migration_preflight(
            connection, migrations_dir=tmp_path, target={}, preflight={}
        )
    with pytest.raises(MigrationPreflightError, match="requires explicit receipts_dir"):
        migration_identity.build_migration_preflight(
            connection, migrations_dir=tmp_path, target={}, recovery_family={}
        )
    with pytest.raises(MigrationPreflightError, match="schema_name is required"):
        migration_identity.build_migration_preflight(
            connection, migrations_dir=tmp_path, target={}
        )


def test_migration_apply_cannot_change_the_reviewed_external_journal(tmp_path):
    from types import SimpleNamespace

    connection = SimpleNamespace(
        in_transaction=lambda: True, execute=lambda *args: None
    )
    params = {
        "migrations_dir": tmp_path,
        "target": {"database": "objects", "schema_name": "objects"},
        "preflight": {
            "identity_inventory": {},
            "allocator_recovery": {"receipts_dir": str(tmp_path)},
        },
    }
    with pytest.raises(MigrationPreflightError, match="verified writer_fence"):
        migration_identity.apply_migration_preflight(connection, **params)
    with pytest.raises(
        MigrationReceiptMismatchError, match="exact external receipts_dir"
    ):
        migration_identity.apply_migration_preflight(
            connection, writer_fence={}, receipts_dir=tmp_path / "other", **params
        )


@pytest.mark.parametrize(
    ("contents", "error"),
    [
        (None, "existing absolute file"),
        ("[]", "JSON object"),
        ('{"receipt_version":"foreign"}', "unsupported"),
        (
            '{"receipt_version":"tapdb-migration-receipt/v1","evidence_sha256":"invalid"}',
            "hash mismatch",
        ),
    ],
)
def test_unusable_migration_receipts_are_never_applied(tmp_path, contents, error):
    path = tmp_path / "preflight.json"
    if contents is not None:
        path.write_text(contents)
    with pytest.raises(MigrationPreflightError, match=error):
        migration_identity.load_json_receipt(path)


@pytest.mark.parametrize("published", [False, True])
def test_migration_receipt_publication_failure_reports_actual_link_state(
    tmp_path, monkeypatch, published
):
    directory_sync = os.fsync

    def fail_selected_write(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) is published:
            raise OSError("unavailable storage")
        directory_sync(fd)

    path = tmp_path / "receipt.json"
    monkeypatch.setattr(os, "fsync", fail_selected_write)
    phase = "published" if published else "not published"
    with pytest.raises(MigrationPreflightError, match=rf"failed \({phase}\)"):
        write_json_receipt(
            path, {"receipt_version": migration_identity.RECEIPT_VERSION}
        )
    assert path.exists() is published
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize(
    ("include", "message"),
    [
        ("attempt.sql", "cyclic"),
        ("../../outside.sql", "escapes schema root"),
        ("/absolute.sql", "absolute migration include"),
        ("missing.sql", "not a SQL file"),
    ],
)
def test_nested_migration_include_must_be_within_the_selected_bundle(
    tmp_path, include, message
):
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "attempt.sql").write_text(f"-- tapdb-include: {include}\n")
    with pytest.raises(MigrationPreflightError, match=message):
        _migration_assets(folder)


def test_preflight_identity_receipt_preserves_date_decimal_binary_and_uuid(tmp_path):
    from datetime import UTC, datetime
    from decimal import Decimal
    from uuid import uuid4

    uid = uuid4()
    created = datetime(2026, 12, 13, tzinfo=UTC)
    receipt = {
        "receipt_version": migration_identity.RECEIPT_VERSION,
        "key": [uid, created, created.date(), Decimal("1.2500"), bytes([1, 247])],
    }
    receipt["evidence_sha256"] = _sha256(receipt)
    path = tmp_path / "review.json"
    write_json_receipt(path, receipt)
    decoded = migration_identity.load_json_receipt(path)
    assert decoded["key"] == [
        str(uid),
        created.isoformat(),
        "2026-12-13",
        "1.2500",
        "01f7",
    ]


@pytest.mark.parametrize("column", ["domain_code", "issuer_app_code"])
def test_row_without_required_operating_scope_is_ineligible_for_migration(column):
    row = _row(key=17, identity={column: " "}, hashes={})
    with pytest.raises(MigrationPreflightError, match=f"missing {column}"):
        migration_identity._validate_scope_and_sequences(
            {"tables": {"generic_instance": {"rows": [row]}}}, validate_generators=False
        )


def test_preservation_requires_original_rows_even_when_inserts_are_allowed():
    before = _preservation_receipt(
        pending={"allowed_new_rows": ["history"]},
        tables={"history": {"rows": [_row(key=1, identity={}, hashes={})]}},
    )
    after = _preservation_receipt(pending={}, tables={})
    with pytest.raises(MigrationReceiptMismatchError, match="table disappeared"):
        _verify_preservation(before, after)
    after["tables"]["history"] = {"rows": [_row(key=2, identity={}, hashes={})]}
    with pytest.raises(MigrationReceiptMismatchError, match="rows disappeared"):
        _verify_preservation(before, after)
    before["pending_migrations"] = []
    with pytest.raises(MigrationReceiptMismatchError, match="row keys changed"):
        _verify_preservation(before, after)
