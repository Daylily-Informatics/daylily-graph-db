from __future__ import annotations

import random
import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from daylily_tapdb.schema_inventory import (
    SchemaDriftOperationalError,
    TapdbSchemaInventory,
    diff_schema_inventory,
    load_expected_schema_inventory,
    load_live_schema_inventory,
    schema_asset_files,
)
from tests.test_integration import _drop_schema, _install_bound_schema, _install_schema


def _repo_schema_root() -> Path:
    return Path(__file__).resolve().parents[1] / "schema"


def test_build_expected_schema_inventory_parses_repo_assets():
    inventory = load_expected_schema_inventory(
        schema_asset_files(_repo_schema_root()),
        dynamic_sequence_name="AGX_INSTANCE_SEQ",
    )

    assert "generic_template" in inventory.tables
    assert "outbox_event" in inventory.tables
    assert "_tapdb_migrations" in inventory.tables
    assert "tenant_id" in inventory.columns["audit_log"]
    assert "agx_instance_seq" in inventory.sequences
    assert "record_insert()" in inventory.functions
    assert "set_audit_log_euid()" in inventory.functions
    assert "tapdb_assert_runtime_role()" in inventory.functions
    assert "audit_update_generic_instance" in inventory.triggers["generic_instance"]
    assert "idx_outbox_event_tenant_created_dt" in inventory.indexes["outbox_event"]
    assert (
        "idx_generic_instance_natural_identity_global"
        in inventory.indexes["generic_instance"]
    )
    assert (
        "idx_generic_instance_natural_identity_tenant"
        in inventory.indexes["generic_instance"]
    )
    assert (
        "idx_generic_instance_natural_identity"
        not in inventory.indexes["generic_instance"]
    )
    assert "generic_template_pkey" in inventory.indexes["generic_template"]
    assert "generic_template_euid_key" in inventory.indexes["generic_template"]
    assert (
        "tapdb_identity_prefix_config_pkey"
        in inventory.indexes["tapdb_identity_prefix_config"]
    )


def test_inventory_splits_table_entries_without_inventing_constraint_columns(tmp_path):
    asset = tmp_path / "schema.sql"
    asset.write_text(
        """
        CREATE TABLE allocation (
            version INTEGER, label TEXT DEFAULT 'x,y''s',
            counter NUMERIC(20, 0),
            CONSTRAINT check_shape CHECK (
                version IN (1, 2)
                AND counter > 0
                OR label IS NULL
            ),
            CONSTRAINT unique_counter
                UNIQUE (version, counter)
        );
        ALTER TABLE allocation
            ADD COLUMN IF NOT EXISTS parent TEXT GENERATED ALWAYS AS (
                CASE WHEN version IN (1, 2) THEN label END
            ) STORED,
            ADD COLUMN IF NOT EXISTS child NUMERIC(20, 0) UNIQUE,
            ADD CONSTRAINT unique_pair UNIQUE (parent, child);
        """,
        encoding="utf-8",
    )
    inventory = load_expected_schema_inventory([asset], dynamic_sequence_name="")
    assert inventory.columns["allocation"] == {
        "version",
        "label",
        "counter",
        "parent",
        "child",
    }
    assert inventory.indexes["allocation"] == {
        "unique_counter",
        "allocation_child_key",
        "unique_pair",
    }


def test_diff_schema_inventory_strict_mode_flags_only_tapdb_owned_extras():
    expected = TapdbSchemaInventory(schema_name="public")
    expected.add_table("generic_template")
    expected.add_column("generic_template", "uid")
    expected.add_column("generic_template", "name")
    expected.add_sequence("agx_instance_seq")
    expected.add_function("tapdb_get_identity_prefix(entity_name text)")
    expected.add_trigger("generic_template", "audit_insert_generic_template")
    expected.add_index("generic_template", "idx_generic_template_type")

    live = TapdbSchemaInventory(schema_name="public")
    live.add_table("generic_template")
    live.add_column("generic_template", "uid")
    live.add_column("generic_template", "extra_col")
    live.add_sequence("zz_instance_seq")
    live.add_sequence("qa_audit_seq")
    live.add_function("tapdb_get_identity_prefix(entity_name text)")
    live.add_function("tapdb_extra_function()")
    live.add_function("overlay_helper()")
    live.add_trigger("generic_template", "audit_insert_generic_template")
    live.add_trigger("generic_template", "unexpected_trigger")
    live.add_table("overlay_table")
    live.add_column("overlay_table", "id")
    live.add_trigger("overlay_table", "overlay_trigger")
    live.add_index("overlay_table", "idx_overlay")

    non_strict = diff_schema_inventory(
        expected,
        live,
        env="dev",
        database="tapdb_dev",
        strict=False,
    )
    assert non_strict.has_drift is True
    assert "generic_template.name" in non_strict.missing["columns"]
    assert "agx_instance_seq" in non_strict.missing["sequences"]
    assert all(not values for values in non_strict.unexpected.values())

    strict = diff_schema_inventory(
        expected,
        live,
        env="dev",
        database="tapdb_dev",
        strict=True,
    )
    assert strict.has_drift is True
    assert "generic_template.extra_col" in strict.unexpected["columns"]
    assert "generic_template.unexpected_trigger" in strict.unexpected["triggers"]
    assert "qa_audit_seq" in strict.unexpected["sequences"]
    assert "tapdb_extra_function()" in strict.unexpected["functions"]
    assert "zz_instance_seq" not in strict.unexpected["sequences"]
    assert "overlay_helper()" not in strict.unexpected["functions"]
    assert strict.unexpected["tables"] == []


def test_live_inventory_and_diff_against_real_postgres(pg_instance):
    schema_root = _repo_schema_root()
    schema_sql_path = schema_root / "tapdb_schema.sql"
    schema_name = f"tapdb_drift_{int(time.time())}_{random.randint(1, 1_000_000)}"
    operator_dsn = pg_instance["operator_dsn"]
    _install_schema(
        operator_dsn,
        schema_name,
        schema_sql_path,
        config_identity=str(pg_instance["config_path"]),
    )

    engine = create_engine(operator_dsn)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f'CREATE SEQUENCE IF NOT EXISTS "{schema_name}"."agx_instance_seq"'
                )
            )

        expected = load_expected_schema_inventory(
            schema_asset_files(schema_root),
            dynamic_sequence_name="agx_instance_seq",
        )

        with Session(engine) as session:
            live = load_live_schema_inventory(session, schema_name=schema_name)
        clean = diff_schema_inventory(
            expected,
            live,
            env="test",
            database="tapdb_test",
            strict=True,
        )
        assert clean.has_drift is False, (clean.missing, clean.unexpected)

        with engine.begin() as conn:
            conn.execute(
                text(
                    f"DROP TRIGGER audit_update_generic_instance "
                    f'ON "{schema_name}"."generic_instance"'
                )
            )

        with Session(engine) as session:
            live = load_live_schema_inventory(session, schema_name=schema_name)
        drifted = diff_schema_inventory(
            expected,
            live,
            env="test",
            database="tapdb_test",
            strict=True,
        )
        assert drifted.has_drift is True
        assert (
            "generic_instance.audit_update_generic_instance"
            in drifted.missing["triggers"]
        )
    finally:
        engine.dispose()
        _drop_schema(operator_dsn, schema_name)


def test_explicit_live_inventory_schema_bypasses_multi_schema_discovery(
    pytestconfig,
):
    schema_sql_path = _repo_schema_root() / "tapdb_schema.sql"
    suffix = f"{int(time.time())}_{random.randint(1, 1_000_000)}"
    first_schema = f"tapdb_drift_a_{suffix}"
    second_schema = f"tapdb_drift_b_{suffix}"
    operator_dsn, first_runtime_dsn, _config_identity = _install_bound_schema(
        pytestconfig,
        first_schema,
        schema_sql_path,
        domain_code="T",
    )
    _operator_dsn, second_runtime_dsn, _second_config_identity = _install_bound_schema(
        pytestconfig,
        second_schema,
        schema_sql_path,
        domain_code="T",
    )

    engine = create_engine(operator_dsn)
    try:
        with Session(engine) as session:
            explicit = load_live_schema_inventory(session, schema_name=second_schema)
        assert explicit.schema_name == second_schema
        assert "generic_template" in explicit.tables

        with Session(engine) as session:
            with pytest.raises(
                SchemaDriftOperationalError,
                match="Multiple TAPDB schemas detected",
            ):
                load_live_schema_inventory(session)
    finally:
        engine.dispose()
        _drop_schema(
            operator_dsn,
            first_schema,
            runtime_dsns=(first_runtime_dsn,),
        )
        _drop_schema(
            operator_dsn,
            second_schema,
            runtime_dsns=(second_runtime_dsn,),
        )
