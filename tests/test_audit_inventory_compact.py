"""Small pure contract checks; no database, network or container dependency."""

import json
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from daylily_tapdb import audit_inventory as audit
from daylily_tapdb.identity_inventory import (
    IdentityInventoryError,
    InventoryLimitExceededError,
    InventoryLimits,
    canonical_json,
    seal_receipt,
    verify_identity_inventory,
    with_inventory_limits,
)
from daylily_tapdb.migration_identity import (
    _migration_assets,
    _migration_tables,
    _validate_scope_and_sequences,
)


def table(rows, *, final=False):
    digest = audit.AuditDigest()
    for row in rows:
        value = row["changed_by"]
        digest.add(json.dumps(row), value is None or value.strip(" ") == "")
    summary = digest.finish()
    return dict(
        kind="r",
        owner="operator",
        is_partition=False,
        rls_enabled=final,
        rls_forced=final,
        columns=[
            dict(name="uid", data_type="bigint", nullable=False),
            dict(name="changed_by", data_type="text", nullable=not final),
        ],
        constraints=[],
        indexes=[],
        triggers=[],
        dependencies=[],
        primary_key=["uid"],
        immutable_columns=["uid"],
        policies=audit._policies("source_schema", "operator") if final else [],
        audit_digest=summary,
        row_count=summary["row_count"],
        content_sha256=summary["raw_sha256"],
    )


def test_catalog_matches_quoted_schema_in_policy_dependencies():
    schema = "catalog-reader-semantic"
    before = table(rows(), final=False)
    after = table(transformed(rows()), final=True)
    after["policies"] = audit._policies(schema, "operator")
    after["dependencies"] = [
        dict(
            kind="a",
            dependent='policy audit_log_scope_isolation on table "catalog-reader-semantic".audit_log',
            referenced='table "catalog-reader-semantic".audit_log',
        )
    ]
    audit.verify_catalog(before, after, schema=schema, transform=True)
    after["dependencies"][0]["referenced"] = "table catalog_reader_semantic.audit_log"
    with pytest.raises(IdentityInventoryError, match="Compact audit catalog"):
        audit.verify_catalog(before, after, schema=schema, transform=True)


def rows():
    return [
        dict(
            uid=i,
            changed_by=value,
            domain_code="domain",
            issuer_app_code="owner",
            is_deleted=False,
            payload={"unchanged": i},
        )
        for i, value in enumerate((None, "", "   ", "existing actor", "\t"), 1)
    ]


def transformed(source):
    return [
        dict(row, changed_by=audit.REPLACEMENT)
        if row["changed_by"] is None or row["changed_by"].strip(" ") == ""
        else dict(row)
        for row in source
    ]


def receipt(audit_table):
    summary = audit_table["audit_digest"]
    return seal_receipt(
        dict(
            schema_version=audit.VERSION,
            inventory_mode=audit.MODE,
            schema_name="source_schema",
            target={"target": "same"},
            physical_target={"database": "same"},
            limits=asdict(InventoryLimits()),
            usage={
                "rows": summary["row_count"],
                "evidence_bytes": len(canonical_json(summary).encode()),
                "largest_source_row_bytes": summary["largest_source_row_bytes"],
            },
            tables={"audit_log": audit_table},
        )
    )


def test_exact_attribution_digest_preserves_space_tab_and_all_other_values():
    before, after = table(rows()), table(transformed(rows()), final=True)
    audit.compare(before, after, schema="source_schema", transform=True)
    assert before["audit_digest"]["transformed_rows"] == 3
    assert after["audit_digest"]["transformed_rows"] == 0
    for bad in (
        rows(),
        transformed(rows())[:-1],
        transformed(rows()) + [dict(rows()[0], uid=6)],
    ):
        with pytest.raises(IdentityInventoryError):
            audit.compare(
                before, table(bad, final=True), schema="source_schema", transform=True
            )
    bad = transformed(rows())
    bad[3]["payload"] = {"unexpected": "mutation"}
    with pytest.raises(IdentityInventoryError):
        audit.compare(
            before, table(bad, final=True), schema="source_schema", transform=True
        )


def test_digest_order_duplicates_and_unapproved_catalog_changes_fail():
    with pytest.raises(IdentityInventoryError):
        table(list(reversed(rows())))
    with pytest.raises(IdentityInventoryError):
        table([rows()[0], rows()[0]])
    before, after = table(rows()), table(transformed(rows()), final=True)
    for bad in ("owner", "policy_role", "extra_dependency", "column"):
        changed = deepcopy(after)
        if bad == "owner":
            changed["owner"] = "other"
        elif bad == "policy_role":
            changed["policies"][1]["roles"] = ["PUBLIC"]
        elif bad == "extra_dependency":
            changed["dependencies"].append(
                {"kind": "n", "dependent": "unexpected", "referenced": "unexpected"}
            )
        else:
            changed["columns"][0]["nullable"] = True
        with pytest.raises(IdentityInventoryError):
            audit.compare(before, changed, schema="source_schema", transform=True)


def test_native_shared_verifier_and_no_op_mode_propagation():
    before, after = (
        receipt(table(rows())),
        receipt(table(transformed(rows()), final=True)),
    )
    assert verify_identity_inventory(before, before)["ok"]
    conversion = {
        "schema_version": "tapdb-identity-conversion/v1",
        "tables": {"audit_log": {"audit_contract": audit.TRANSFORMATION}},
        "added_tables": [],
    }
    assert verify_identity_inventory(before, after, conversion_manifest=conversion)[
        "ok"
    ]
    with pytest.raises(IdentityInventoryError):
        verify_identity_inventory(before, after)
    retained = with_inventory_limits({}, before)
    assert retained["inventory_mode"] == audit.MODE
    with pytest.raises(IdentityInventoryError):
        with_inventory_limits({"inventory_mode": "other"}, before)
    wrong = seal_receipt(dict(after, inventory_mode=None))
    with pytest.raises(IdentityInventoryError):
        verify_identity_inventory(before, wrong)


def test_migration_projection_retains_scope_checks_without_audit_rows():
    evidence = receipt(table(rows()))
    projected = _migration_tables(evidence)
    assert "rows" not in projected["audit_log"]
    _validate_scope_and_sequences({"tables": projected}, validate_generators=False)
    projected["audit_log"]["audit_digest"]["invalid_scope_rows"] = 1
    with pytest.raises(Exception, match="missing domain/owner"):
        _validate_scope_and_sequences({"tables": projected}, validate_generators=False)


def test_compact_usage_and_evidence_shape_are_checked():
    original = receipt(table(rows()))
    for mutation in ("row_count", "source_bytes", "rows"):
        altered = deepcopy(original)
        if mutation == "rows":
            altered["tables"]["audit_log"]["rows"] = {}
        else:
            altered["tables"]["audit_log"]["audit_digest"][mutation] += 1
        altered = seal_receipt(altered)
        with pytest.raises(IdentityInventoryError):
            verify_identity_inventory(original, altered)


def test_compact_receipts_require_an_explicit_version_limits_and_audit_table():
    before = receipt(table(rows()))
    missing = dict(before)
    del missing["limits"]
    with pytest.raises(IdentityInventoryError, match="lacks limits"):
        verify_identity_inventory(before, seal_receipt(missing))
    other = deepcopy(before)
    other["tables"]["history"] = other["tables"]["audit_log"]
    with pytest.raises(IdentityInventoryError, match="Only audit_log"):
        verify_identity_inventory(before, seal_receipt(other))
    small = deepcopy(before)
    small["limits"]["max_row_bytes"] = 1
    small = seal_receipt(small)
    with pytest.raises(IdentityInventoryError, match="row limit"):
        verify_identity_inventory(small, small)
    wrong = dict(before, inventory_mode="unknown")
    with pytest.raises(IdentityInventoryError, match="Unknown explicit"):
        verify_identity_inventory(wrong, wrong)
    with pytest.raises(IdentityInventoryError, match="Invalid compact"):
        with_inventory_limits({}, wrong)
    with pytest.raises(IdentityInventoryError, match="mode differs"):
        with_inventory_limits({"inventory_mode": audit.MODE}, {})


def test_only_exact_reviewed_expanded_asset_closure_is_admitted():
    assets = _migration_assets(
        Path(__file__).resolve().parents[1] / "schema/migrations", pre_adoption=True
    )
    pending = [a for a in assets if a["filename"] in audit.REVIEWED_ASSETS]
    assert audit.validate_pending(pending)
    assert not audit.validate_pending([])
    with pytest.raises(IdentityInventoryError):
        audit.validate_pending(pending[:-1])
    pending[0]["sha256"] = "0" * 64
    with pytest.raises(IdentityInventoryError):
        audit.validate_pending(pending)


def test_compact_mode_allows_only_the_reviewed_unchanged_asset_sets():
    pending = [
        {"filename": name, "sha256": digest}
        for name, digest in (
            audit.AUDIT_UNCHANGED_RLS_CLOSURE | audit.UNCHANGED_AUDIT_ASSETS
        ).items()
    ]
    assert not audit.validate_pending(pending)
    with pytest.raises(IdentityInventoryError, match="Duplicate"):
        audit.validate_pending([*pending, pending[-1]])
    pending[-1]["sha256"] = "changed"
    with pytest.raises(IdentityInventoryError, match="exact reviewed source"):
        audit.validate_pending(pending)


def test_numeric_json_retains_postgres_scale_and_type_across_digest_versions():
    def raw_hash(token, legacy=False):
        digest = audit.AuditDigest(legacy=legacy)
        digest.add('{"uid":1,"payload":[' + token + "]}", False)
        return digest.finish()["raw_sha256"]

    assert len({raw_hash(token) for token in ("1.50", "1.5", '"1.50"')}) == 3
    assert raw_hash("1.50", legacy=True) == raw_hash('"1.50"', legacy=True)
    assert raw_hash("1.50", legacy=True) != raw_hash("1.50")
    with pytest.raises(IdentityInventoryError, match="SQL boolean"):
        audit.AuditDigest().add('{"uid":1}', 1)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("transformation", "unreviewed", "algorithm"),
        ("transformed_rows", False, "counter"),
        ("source_bytes", -1, "counter"),
        ("expected_sha256", "invalid", "digest"),
        ("raw_sha256", "A" * 64, "digest"),
        ("max_source_bytes", 1, "Inconsistent"),
    ],
)
def test_malformed_digest_is_rejected_before_catalog_comparison(field, value, error):
    source = table(rows())
    source["audit_digest"][field] = value
    with pytest.raises(IdentityInventoryError, match=error):
        audit.validate_summary(source)


def test_compact_catalog_and_counter_preservation_require_the_exact_contract():
    original = table(rows())
    altered = deepcopy(original)
    altered["owner"] = "other"
    with pytest.raises(IdentityInventoryError, match="catalog changed"):
        audit.compare(original, altered, schema="source_schema", transform=False)
    altered = deepcopy(original)
    altered["policies"] = [{"name": "unknown"}]
    with pytest.raises(IdentityInventoryError, match="original audit policies"):
        audit.compare(
            altered,
            table(transformed(rows()), final=True),
            schema="source_schema",
            transform=True,
        )
    archived = transformed(rows())
    archived[0]["is_deleted"] = True
    with pytest.raises(IdentityInventoryError, match="preservation counters"):
        audit.compare(
            original,
            table(archived, final=True),
            schema="source_schema",
            transform=True,
        )


@pytest.mark.parametrize(
    "limit", [None, "max_rows", "max_row_bytes", "max_audit_source_bytes"]
)
def test_compact_capture_closes_stream_at_success_and_exact_limit(limit):
    source = rows()[:2]
    raw = [json.dumps(row) for row in source]
    entry = table(source)
    entry["columns"].extend(
        {"name": field} for field in ("domain_code", "issuer_app_code", "is_deleted")
    )
    closed = []

    def stream():
        try:
            yield from ((value, True) for value in raw)
        finally:
            closed.append(True)

    connection = SimpleNamespace(execute=lambda *args, **kwargs: stream())
    config = {
        "schema": "source_schema",
        "entry": entry,
        "processed_rows": 3,
        "receipt_bytes": 99,
        "limits": InventoryLimits.parse({limit: 1} if limit else None),
    }
    if limit:
        with pytest.raises(InventoryLimitExceededError) as caught:
            audit.capture(connection, **config)
        assert caught.value.diagnostics["limit_name"] == limit
        assert caught.value.diagnostics["processed_rows"] == 3
        assert caught.value.diagnostics["accumulated_bytes"] == 99
        assert "payload" not in str(caught.value)
    else:
        assert audit.capture(connection, **config) == entry["audit_digest"]
    assert closed == [True]
    entry["is_partition"] = True
    with pytest.raises(IdentityInventoryError, match="Unsupported audit catalog"):
        audit.capture(connection, **config)


def test_cli_source_current_postflight_and_recovery_keep_explicit_mode(
    monkeypatch, tmp_path
):
    """Exercise real receipt plumbing; substitute only database/journal IO."""
    from types import SimpleNamespace

    from daylily_tapdb import identity_inventory as identity
    from daylily_tapdb import migration_identity as migration
    from daylily_tapdb import sequences
    from daylily_tapdb.backup import recovery, source_contract
    from daylily_tapdb.cli import identity as cli
    from tests.test_recovery_floor import TARGET
    from tests.test_recovery_floor import inventory as sequence_fixture

    seq = sequence_fixture()
    before = receipt(table(rows()))
    before = seal_receipt(
        dict(
            before,
            target=TARGET,
            schema_name=TARGET["schema_name"],
            physical_target=seq["physical_target"],
        )
    )
    after_table = table(transformed(rows()), final=True)
    after_table["policies"] = audit._policies(TARGET["schema_name"], "operator")
    after = seal_receipt(
        dict(
            receipt(after_table),
            target=TARGET,
            schema_name=TARGET["schema_name"],
            physical_target=seq["physical_target"],
        )
    )
    cfg = dict(
        TARGET,
        config_path=TARGET["config_identity"],
        inventory_mode=audit.MODE,
        inventory_limits=before["limits"],
    )
    monkeypatch.setattr(cli, "get_db_config", lambda: cfg)
    _, target = cli._resolve()
    assert target["inventory_mode"] == audit.MODE
    current = before
    captures = []

    def capture(*args, **kwargs):
        assert kwargs["target"]["inventory_mode"] == audit.MODE
        captures.append(kwargs["target"]["inventory_mode"])
        return current

    monkeypatch.setattr(identity, "capture_identity_inventory", capture)
    monkeypatch.setattr(sequences, "capture_sequence_inventory", lambda *a, **k: seq)
    source = source_contract.capture_source_contract(
        object(),
        schema_name=TARGET["schema_name"],
        target=target,
        source_version="9.0.9",
    )
    source_contract.validate_source_contract(source)
    directory = Path(__file__).resolve().parents[1] / "schema/migrations"
    assets = _migration_assets(directory, pre_adoption=True)
    applied = [
        {"filename": a["filename"]}
        for a in assets
        if a["filename"] not in audit.REVIEWED_ASSETS
    ]
    monkeypatch.setattr(migration, "_tracking_rows", lambda connection: applied)
    monkeypatch.setattr(migration, "_apply_operator_context", lambda *a: None)
    connection = SimpleNamespace(
        execute=lambda *a, **k: SimpleNamespace(
            scalar_one=lambda: TARGET["schema_name"]
        )
    )
    preflight = migration.build_migration_preflight(
        connection,
        migrations_dir=directory,
        target=target,
        source_contract=source,
        _reviewed_recovery={},
    )
    # apply's current recapture reconstructs the mode from the source receipt.
    checked = migration.build_migration_preflight(
        connection,
        migrations_dir=directory,
        target=dict(TARGET),
        source_contract=source,
        _reviewed_recovery={},
    )
    assert migration._receipt_comparable(preflight) == migration._receipt_comparable(
        checked
    )
    current = after
    applied = [{"filename": a["filename"]} for a in assets]
    for _ in ("interim", "postflight"):
        postflight = migration.build_migration_preflight(
            connection, migrations_dir=directory, target=target, _reviewed_recovery={}
        )
        migration._verify_physical_preservation(preflight, postflight, {}, set())
    monkeypatch.setattr(sequences, "validate_writer_fence", lambda *a, **k: None)
    monkeypatch.setattr(
        sequences, "record_sequence_advance_outcome", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        recovery,
        "finish_recovery",
        lambda *a, **k: SimpleNamespace(
            receipt_id="receipt", checksum=lambda: "checksum"
        ),
    )
    result = migration.MigrationResult(
        dict(
            target=TARGET, postflight=postflight, sequence_result={}, recovery_intent={}
        )
    )
    assert (
        migration.finalize_migration_recovery(
            connection, result, receipts_dir=tmp_path, writer_fence={}
        )["status"]
        == "committed"
    )
    # The runner releases its interim inventory before finalization. The
    # contract applies to every capture, independently of how many it needs.
    assert captures and set(captures) == {audit.MODE}
