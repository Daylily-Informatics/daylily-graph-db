"""Migration selection and key restrictions for an installed native-history schema."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from daylily_tapdb.cli import db
from daylily_tapdb.migration_identity import (
    MigrationPreflightError,
    _migration_assets,
    migration_asset_paths,
)

MIGRATIONS = Path(__file__).resolve().parents[1] / "schema" / "migrations"
ORIGINAL = "20260902_010000_natural_identity_and_owner_uniqueness.sql"
INSTALLED = "20261214_000000_installed_tenant_identity.sql"
TENANT = "20260904_061819_tenant_scoped_natural_identity.sql"


def test_empty_installed_history_uses_one_replacement_at_the_original_position():
    originals = [path.name for path in sorted(MIGRATIONS.glob("*.sql"))]
    assets = _migration_assets(MIGRATIONS, applied_names=set())
    names = [item["filename"] for item in assets]
    assert names == [INSTALLED if name == ORIGINAL else name for name in originals]
    assert names.index(INSTALLED) < names.index(TENANT)
    replacement = assets[names.index(INSTALLED)]
    assert replacement["supersedes"] == ORIGINAL
    assert replacement["allowed_schema_tables"] == [
        "generic_instance",
        "generic_template",
    ]
    assert not replacement["allowed_columns"]
    assert not replacement["allowed_new_rows"]

    # These are the actual filenames persisted after successful execution.
    replay = _migration_assets(MIGRATIONS, applied_names=set(names))
    assert replay == assets


def test_bootstrap_recognizes_the_actual_replacement_without_stamping(monkeypatch):
    recorded = [
        INSTALLED if path.name == ORIGINAL else path.name
        for path in MIGRATIONS.glob("*.sql")
    ]
    monkeypatch.setattr(
        db, "_find_schema_root", lambda required_subpath: MIGRATIONS.parent
    )

    def history(env, *, sql, connection_role):
        assert sql.startswith("SELECT ") and connection_role == "operator"
        return True, json.dumps(recorded)

    monkeypatch.setattr(db, "_run_psql", history)
    db.run_migrations(dry_run=False)
    recorded.remove(TENANT)
    with pytest.raises(RuntimeError, match="explicit writer fence"):
        db.run_migrations(dry_run=False)


def test_fresh_partial_and_pre_adoption_migrations_keep_the_released_assets():
    baseline = db._migration_baseline_sql(MIGRATIONS.parent)
    assert ORIGINAL in baseline
    assert INSTALLED not in baseline
    for history, pre_adoption in (
        (set(), True),
        ({ORIGINAL}, False),
        ({TENANT}, False),
        ({"20260303_120000_add_tenant_id.sql"}, False),
    ):
        paths = migration_asset_paths(
            MIGRATIONS, pre_adoption=pre_adoption, applied_names=history
        )
        assert MIGRATIONS / ORIGINAL in paths
        assert INSTALLED not in {path.name for path in paths}


def test_refuse_inconsistent_identity_history_or_a_missing_replacement(tmp_path):
    with pytest.raises(MigrationPreflightError, match="Inconsistent"):
        migration_asset_paths(MIGRATIONS, applied_names={INSTALLED, ORIGINAL})
    for path in MIGRATIONS.glob("*.sql"):
        (tmp_path / path.name).touch()
    with pytest.raises(MigrationPreflightError, match="Missing identity migration"):
        migration_asset_paths(tmp_path, applied_names=set())


def test_installed_identity_preserves_shared_keys_and_enforces_scope(pg_instance):
    replacement = next(
        asset
        for asset in _migration_assets(MIGRATIONS, applied_names=set())
        if asset["filename"] == INSTALLED
    )
    engine = create_engine(pg_instance["operator_dsn"], poolclass=NullPool)
    with engine.connect() as connection:
        connection.exec_driver_sql("SET LOCAL search_path TO pg_temp")
        connection.exec_driver_sql("""
            CREATE TEMP TABLE generic_template (
                domain_code text, issuer_app_code text, category text,
                type text, subtype text, version text
            )
        """)
        connection.exec_driver_sql("""
            CREATE TEMP TABLE generic_instance (
                domain_code text, issuer_app_code text, template_uid bigint,
                tenant_id uuid, identity_key varchar(512)
            )
        """)
        insert = text("""
            INSERT INTO generic_instance
            VALUES ('Z', 'tapdb', 1, :tenant, :key)
        """)
        tenants = [None, uuid4(), uuid4()]
        for tenant in tenants:
            connection.execute(insert, {"tenant": tenant, "key": "case:shared"})
        rows = text("SELECT * FROM generic_instance ORDER BY tenant_id")
        before = connection.execute(rows).all()
        connection.exec_driver_sql(replacement["expanded_source"])
        assert connection.execute(rows).all() == before
        for tenant in tenants:
            with pytest.raises(IntegrityError, match="natural_identity"):
                with connection.begin_nested():
                    connection.execute(insert, {"tenant": tenant, "key": "case:shared"})
        with pytest.raises(IntegrityError, match="identity_key_format"):
            with connection.begin_nested():
                connection.execute(insert, {"tenant": tenants[1], "key": "invalid"})
