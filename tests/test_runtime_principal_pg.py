"""Actual PostgreSQL proofs with an operator lacking SUPERUSER and BYPASSRLS.

These tests exercise privilege semantics on community PostgreSQL.
They cannot establish acceptance on a live Aurora cluster.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from daylily_tapdb import runtime_principal as rp
from daylily_tapdb.audit_storage import audit_writer_install_sql, audit_writer_role
from daylily_tapdb.issuance import issuance_profile_binding_sql
from daylily_tapdb.runtime_catalog_contract import canonical_security_contract
from daylily_tapdb.security_context import (
    TapdbTransactionContext,
    apply_transaction_context,
    assert_operator_role,
    invocation_attribution,
    operator_role_assertion_sql,
)

ROOT = Path(__file__).resolve().parents[1]
TENANT_A = "00000000-0000-0000-0000-00000000000a"
TENANT_B = "00000000-0000-0000-0000-00000000000b"


def test_additional_tenant_allowlist_is_bound_and_cannot_be_widened(
    principal_database, tmp_path
):
    cfg = {**principal_database, "additional_tenant_ids": [TENANT_B]}
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    receipt = tmp_path / "allowlist.json"
    plan = rp.bind_runtime_principal(cfg, receipt_path=receipt)
    assert plan["scope"]["additional_tenant_ids"] == [TENANT_B]
    rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    engine = _runtime_engine(cfg)
    try:
        # Both installations use the same transaction. An assertion evaluated
        # before its settings would see the earlier, authorized allowlist.
        with pytest.raises(Exception, match="does not match immutable"):
            with engine.begin() as connection:
                connection.execute(text("SET LOCAL search_path TO pg_catalog"))
                apply_transaction_context(connection, _context(cfg))
                apply_transaction_context(
                    connection, _context({**cfg, "additional_tenant_ids": []})
                )
        with engine.begin() as connection:
            apply_transaction_context(connection, _context(cfg))
            assert connection.execute(
                text("SELECT name FROM generic_template ORDER BY name")
            ).scalars().all() == ["row-0", "row-1", "row-2"]
            assert (
                connection.execute(text("SELECT session_user")).scalar_one()
                == cfg["user"]
            )
            assert (
                connection.execute(
                    text("SELECT has_database_privilege(current_database(), 'TEMP')")
                ).scalar_one()
                is False
            )
            assert (
                connection.execute(
                    text(
                        "UPDATE generic_template SET name = 'allowed-write' WHERE name = 'row-1' RETURNING tenant_id::text"
                    )
                ).scalar_one()
                == TENANT_B
            )
        for sql in (
            "CREATE TABLE forbidden_table(id integer)",
            "CREATE TEMP TABLE forbidden_temp(id integer)",
            "UPDATE generic_template SET tenant_id = '00000000-0000-0000-0000-00000000000c' WHERE name = 'allowed-write'",
            "UPDATE generic_template SET name = 'forbidden' WHERE name = 'row-2'",
            "UPDATE tapdb_runtime_principal_scope SET additional_tenant_ids = '{}'",
        ):
            with pytest.raises(Exception):
                with engine.begin() as connection:
                    apply_transaction_context(connection, _context(cfg))
                    connection.execute(text(sql))
        with engine.begin() as connection:
            apply_transaction_context(connection, _context(cfg))
            connection.execute(
                text(
                    "SELECT set_config('session.additional_tenant_ids', '{00000000-0000-0000-0000-00000000000c}', true)"
                )
            )
            assert connection.execute(
                text("SELECT tapdb_allowed_tenant_ids()::text[]")
            ).scalar_one() == [TENANT_A, TENANT_B]
            with pytest.raises(Exception, match="does not match immutable"):
                connection.execute(text("SELECT tapdb_assert_runtime_role()"))
        with pytest.raises(rp.RuntimePrincipalError, match="conflicting immutable"):
            rp.bind_runtime_principal(
                {**cfg, "additional_tenant_ids": []},
                receipt_path=tmp_path / "conflict.json",
            )
        with pytest.raises(Exception, match="immutable"):
            with rp.operator_connection(cfg) as connection:
                connection.execute(
                    text(
                        f"UPDATE \"{cfg['schema_name']}\".tapdb_runtime_principal_scope SET additional_tenant_ids = '{{}}'"
                    )
                )
    finally:
        engine.dispose()


def test_allowlisted_lineage_accepts_visible_scopes_and_rejects_hidden_endpoint(
    principal_database, tmp_path
):
    from dataclasses import replace

    from sqlalchemy.orm import Session

    from daylily_tapdb.factory import InstanceFactory
    from daylily_tapdb.models.lineage import generic_instance_lineage
    from daylily_tapdb.templates import TemplateManager

    cfg = {**principal_database, "additional_tenant_ids": [TENANT_B]}
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    receipt = tmp_path / "lineage-allowlist.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with rp.operator_connection(cfg) as connection:
        apply_transaction_context(
            connection,
            replace(
                _context(cfg),
                tenant_id=uuid.UUID(int=12),
                allow_global_rows=True,
            ),
            assert_runtime_role=False,
        )
        with Session(connection) as session:
            hidden = factory.create_instance(
                session,
                "set/scope-2/generic/1.0/",
                "hidden endpoint",
                create_children=False,
                tenant_id=uuid.UUID(int=12),
            )
            hidden_uid = hidden.uid
    engine = _runtime_engine(cfg)
    try:
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, _context(cfg))
            endpoints = [
                factory.create_instance(
                    session,
                    f"set/scope-{index}/generic/1.0/",
                    f"allowed endpoint {index}",
                    create_children=False,
                    tenant_id=uuid.UUID(tenant),
                )
                for index, tenant in enumerate((TENANT_A, TENANT_B))
            ]
            parent_uid = endpoints[0].uid
            edge = generic_instance_lineage(
                name="permitted service lineage",
                parent_instance_uid=parent_uid,
                child_instance_uid=endpoints[1].uid,
                tenant_id=uuid.UUID(TENANT_A),
                category="generic",
                type="lineage",
                subtype="instance_lineage",
                version="1.0",
                relationship_type="contains",
                bstatus="active",
                json_addl={"properties": {}},
            )
            session.add(edge)
            session.flush()
            assert edge.uid is not None and edge.euid
        with pytest.raises(Exception, match="endpoints are unavailable"):
            with Session(engine) as session, session.begin():
                apply_transaction_context(session, _context(cfg))
                session.add(
                    generic_instance_lineage(
                        name="forbidden hidden endpoint",
                        parent_instance_uid=parent_uid,
                        child_instance_uid=hidden_uid,
                        tenant_id=uuid.UUID(TENANT_A),
                        category="generic",
                        type="lineage",
                        subtype="instance_lineage",
                        version="1.0",
                        relationship_type="contains",
                        bstatus="active",
                        json_addl={"properties": {}},
                    )
                )
                session.flush()
    finally:
        engine.dispose()


def test_canonical_security_catalog(principal_database):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        plan = rp.build_runtime_principal_binding_plan(connection, cfg)
    contract = canonical_security_contract(cfg["schema_name"], cfg["schema_name"])
    assert {(row["name"], row["arguments"]) for row in plan["routine_grants"]} == {
        key
        for key in contract["functions"]
        if key[0] not in {"record_insert", "record_update"}
    }
    assert {(row["relation"], row["name"]) for row in plan["triggers"]} == set(
        contract["triggers"]
    )
    assert set(plan["security_asset_sha256"]) == set(contract["asset_sha256"])


def test_allocator_helper_and_public_factory_keep_persistent_schema_authority(
    principal_database, tmp_path
):
    from sqlalchemy.orm import Session

    from daylily_tapdb.factory import InstanceFactory
    from daylily_tapdb.templates import TemplateManager

    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    receipt = tmp_path / "allocator-runtime.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    engine = _runtime_engine(cfg)
    try:
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, _context(cfg))
            before = session.execute(
                text(
                    f'SELECT last_value, is_called FROM "{cfg["schema_name"]}".gse_instance_seq'
                )
            ).one()
            instance = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).create_instance(
                session,
                "set/scope-0/generic/1.0/",
                "ordinary allocator regression",
                create_children=False,
                tenant_id=uuid.UUID(TENANT_A),
            )
            session.refresh(instance)
            assert instance.euid_seq == before.last_value + (
                1 if before.is_called else 0
            )
            assert (
                session.execute(
                    text(
                        f'SELECT last_value FROM "{cfg["schema_name"]}".gse_instance_seq'
                    )
                ).scalar_one()
                == instance.euid_seq
            )
            # A directly called control-table resolver keeps its declared
            # schema even when the caller's path has no application schema.
            session.execute(text("SET LOCAL search_path TO pg_catalog"))
            assert (
                session.execute(
                    text(
                        f"SELECT \"{cfg['schema_name']}\".tapdb_get_identity_prefix('generic_template')"
                    )
                ).scalar_one()
                == "TPX"
            )
    finally:
        engine.dispose()


def test_allocator_migration_restores_pins_without_changing_catalog_or_floors(
    principal_database,
):
    from daylily_tapdb.migration_identity import _expand_migration_source

    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    schema = ROOT / "schema"
    migration = (
        schema / "migrations/20260910_233000_pin_managed_allocator_resolution.sql"
    )
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{cfg["schema_name"]}"'))
        before = rp.build_runtime_principal_binding_plan(connection, cfg)
        for signature in (
            "tapdb_get_identity_prefix(text)",
            "set_generic_template_euid()",
            "set_generic_instance_euid()",
            "set_generic_instance_lineage_euid()",
            "set_audit_log_euid()",
        ):
            connection.execute(text(f"ALTER FUNCTION {signature} RESET search_path"))
        connection.exec_driver_sql(
            _expand_migration_source(migration, schema_root=schema),
            execution_options={"no_parameters": True},
        )
        after = rp.build_runtime_principal_binding_plan(connection, cfg)
        assert after == before


@pytest.mark.parametrize(
    "principal_database", ["principal_runtime", "Principal_Runtime"], indirect=True
)
def test_real_bind_denies_public_and_direct_temp_without_claiming_session_closure(
    principal_database, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(f'GRANT TEMPORARY ON DATABASE "{cfg["database"]}" TO "{cfg["user"]}"')
        )
    engine = _runtime_engine(cfg)
    try:
        with engine.connect() as old_session:
            old_pid = old_session.execute(text("SELECT pg_backend_pid()")).scalar_one()
            old_session.commit()
            receipt = tmp_path / "temp-denial.json"
            plan = rp.bind_runtime_principal(cfg, receipt_path=receipt)
            assert plan["database_access"]["runtime_temp"] is True
            assert [entry["grantee"] for entry in plan["database_revokes"]] == [
                "PUBLIC",
                cfg["user"],
            ]
            assert plan["operator_database_grants"] == []
            result = rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
            assert result["runtime_temp_denied"] is True
            assert result["database_access"]["runtime_temp"] is False
            assert result["database_access"]["operator_temp"] is True
            assert result["runtime_session_requirement"]["verified"] is False
            assert result["runtime_session_requirement"]["performed_by_bind"] is False
            # Binding does not terminate an existing application connection.
            assert (
                old_session.execute(text("SELECT pg_backend_pid()")).scalar_one()
                == old_pid
            )
        # A fresh physical connection must not create either temporary form.
        engine.dispose()
        for statement in (
            "CREATE TEMPORARY TABLE runtime_scratch (value integer)",
            "CREATE TEMPORARY SEQUENCE runtime_scratch_allocator",
        ):
            with pytest.raises(Exception, match="permission denied.*temporary"):
                with engine.begin() as connection:
                    connection.execute(text(statement))
            engine.dispose()
        with rp.operator_connection(cfg) as connection:
            connection.execute(
                text("CREATE TEMPORARY TABLE operator_scratch (value integer)")
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("initial_operator_temp", [True, False])
def test_real_bind_preserves_operator_temp_without_expanding_authority(
    principal_database, tmp_path, initial_operator_temp
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'REVOKE TEMPORARY ON DATABASE "{cfg["database"]}" FROM "{cfg["operator_user"]}"'
            )
        )
        if not initial_operator_temp:
            connection.execute(
                text(f'REVOKE TEMPORARY ON DATABASE "{cfg["database"]}" FROM PUBLIC')
            )
    receipt = tmp_path / "operator-temp.json"
    plan = rp.bind_runtime_principal(cfg, receipt_path=receipt)
    assert plan["database_access"]["operator_temp"] is initial_operator_temp
    assert plan["database_access"]["operator_temp_after_revokes"] is False
    assert plan["operator_database_grants"] == (
        [
            {
                "database": cfg["database"],
                "grantee": cfg["operator_user"],
                "privileges": ["TEMPORARY"],
            }
        ]
        if initial_operator_temp
        else []
    )
    result = rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    assert result["database_access"]["operator_temp"] is initial_operator_temp
    assert result["database_access"]["runtime_temp"] is False


def test_real_temp_dependent_grant_refuses_cascade_and_rolls_back(
    principal_database, pg_instance, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'GRANT TEMPORARY ON DATABASE "{cfg["database"]}" TO "{cfg["user"]}" WITH GRANT OPTION'
            )
        )
    engine = _runtime_engine(cfg)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    f'GRANT TEMPORARY ON DATABASE "{cfg["database"]}" TO "{pg_instance["user"]}"'
                )
            )
    finally:
        engine.dispose()
    receipt = tmp_path / "dependent-temp.json"
    plan = rp.bind_runtime_principal(cfg, receipt_path=receipt)
    with pytest.raises(Exception, match="dependent privileges exist"):
        rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    assert not receipt.with_name("dependent-temp.result.json").exists()
    with rp.operator_connection(cfg) as connection:
        assert (
            rp._database_access(connection, rp._target(cfg)) == plan["database_access"]
        )
        assert (
            connection.execute(
                text(
                    f'SELECT count(*) FROM "{cfg["schema_name"]}".tapdb_runtime_principal_scope'
                )
            ).scalar_one()
            == 0
        )


@pytest.fixture
def principal_database(pg_instance, tmp_path, request, attributed_write):
    with isolated_principal_database(pg_instance, tmp_path, request) as cfg:
        yield cfg


@contextmanager
def isolated_principal_database(pg_instance, tmp_path, request):
    suffix = uuid.uuid4().hex[:12]
    operator = f"principal_operator_{suffix}"
    runtime = f"{getattr(request, 'param', 'principal_runtime')}_{suffix}"
    database = f"principal_database_{suffix}"
    cfg = {
        "config_path": str(tmp_path / "target.yaml"),
        "engine_type": "local",
        "host": "localhost",
        "port": pg_instance["port"],
        "database": database,
        "schema_name": "principal_schema",
        "user": runtime,
        "operator_user": operator,
        "operator_configured": True,
        "operator_password": "",
        "password": "",
        "iam_auth": False,
        "operator_iam_auth": False,
        "client_id": "test",
        "database_name": "test",
        "domain_code": "Z",
        "owner_repo_name": "daylily-tapdb",
        "issuance_profile": {"version": 1, "mode": "canonical"},
        "tenant_id": TENANT_A,
        "allow_global_claims": False,
    }
    admin = psycopg2.connect(pg_instance["operator_dsn"])
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(
            f'CREATE ROLE "{operator}" LOGIN CREATEROLE NOCREATEDB NOSUPERUSER NOBYPASSRLS'
        )
        cursor.execute(f'CREATE DATABASE "{database}" OWNER "{operator}"')
    try:
        yield cfg
    finally:
        with admin.cursor() as cursor:
            cursor.execute(f'DROP DATABASE "{database}" WITH (FORCE)')
            cursor.execute(f'DROP ROLE IF EXISTS "{runtime}"')
            writer = audit_writer_role(database, cfg["schema_name"])
            cursor.execute(f'DROP ROLE IF EXISTS "{writer}"')
            cursor.execute(f'DROP ROLE "{operator}"')
        admin.close()


def _install_schema(cfg):
    with psycopg2.connect(
        host=cfg["host"],
        port=cfg["port"],
        dbname=cfg["database"],
        user=cfg["operator_user"],
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{cfg["schema_name"]}"')
            cursor.execute(f'SET search_path TO "{cfg["schema_name"]}"')
            cursor.execute(
                "SELECT set_config('session.current_domain_code', 'Z', true)"
            )
            cursor.execute(
                "SELECT set_config('session.current_owner_repo_name', 'daylily-tapdb', true)"
            )
            cursor.execute("SELECT set_config('session.current_tenant_id', '', true)")
            cursor.execute(
                "SELECT set_config('session.current_username', 'test:principal-fixture', true)"
            )
            cursor.execute(
                "SELECT set_config('session.allow_global_rows', 'true', true)"
            )
            cursor.execute(
                "SELECT set_config('session.tapdb_attribution', %s, true)",
                (invocation_attribution().to_json(),),
            )
            cursor.execute((ROOT / "schema/tapdb_schema.sql").read_text())
            for prefix in ("adt", "edg", "tpx", "gse"):
                cursor.execute(f"CREATE SEQUENCE {prefix}_instance_seq")
            cursor.execute((ROOT / "schema/rls.sql").read_text())
            cursor.execute(
                (ROOT / "schema/runtime_identity_authorization.sql").read_text()
            )
            cursor.execute((ROOT / "schema/object_reference_access.sql").read_text())
            cursor.execute(
                audit_writer_install_sql(
                    cfg["database"], cfg["schema_name"], cfg["operator_user"]
                )
            )
            writer = audit_writer_role(cfg["database"], cfg["schema_name"])
            cursor.execute(
                f'GRANT USAGE, SELECT ON SEQUENCE adt_instance_seq TO "{writer}"'
            )
            for owner in ("daylily-tapdb", "another-owner"):
                cursor.execute(
                    issuance_profile_binding_sql({**cfg, "owner_repo_name": owner})
                )
                for entity, prefix in (
                    ("generic_template", "TPX"),
                    ("generic_instance_lineage", "EDG"),
                    ("audit_log", "ADT"),
                ):
                    cursor.execute(
                        "INSERT INTO tapdb_identity_prefix_config(entity, domain_code, issuer_app_code, prefix) VALUES (%s, 'Z', %s, %s)",
                        (entity, owner, prefix),
                    )
            # Every identifier below is minted by the real schema, including the
            # audit records, from the owning service's installed generators.
            for index, (owner, tenant) in enumerate(
                (
                    ("daylily-tapdb", TENANT_A),
                    ("daylily-tapdb", TENANT_B),
                    ("daylily-tapdb", None),
                    ("another-owner", TENANT_A),
                )
            ):
                cursor.execute(
                    "SELECT set_config('session.current_owner_repo_name', %s, true)",
                    (owner,),
                )
                cursor.execute(
                    "SELECT set_config('session.current_tenant_id', %s, true)",
                    (tenant or "",),
                )
                cursor.execute(
                    """INSERT INTO generic_template (
                    name, tenant_id, polymorphic_discriminator, category, type, subtype, version,
                    instance_prefix, bstatus, is_singleton, json_addl
                ) VALUES (%s, %s, 'generic_template', 'set', %s, 'generic', '1.0', 'GSE', 'active', FALSE, '{}'::jsonb)""",
                    (f"row-{index}", tenant, f"scope-{index}"),
                )


def _runtime_engine(cfg):
    return create_engine(
        URL.create(
            "postgresql+psycopg2",
            username=cfg["user"],
            password="",
            host=cfg["host"],
            port=cfg["port"],
            database=cfg["database"],
        )
    )


def _context(cfg):
    return TapdbTransactionContext(
        config_identity=cfg["config_path"],
        schema_name=cfg["schema_name"],
        domain_code=cfg["domain_code"],
        owner_repo_name=cfg["owner_repo_name"],
        tenant_id=cfg["tenant_id"],
        actor="test:runtime-principal",
        attribution=invocation_attribution(),
        allow_global_rows=False,
        additional_tenant_ids=tuple(cfg.get("additional_tenant_ids", ())),
    )


def test_real_bootstrap_is_connect_only_and_idempotent(principal_database):
    cfg = principal_database
    first = rp.bootstrap_runtime_principal(cfg, apply=True)
    assert first["created"] is True
    assert rp.bootstrap_runtime_principal(cfg, apply=True)["created"] is False
    with rp.operator_connection(cfg) as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM pg_namespace WHERE nspname = :schema"),
                {"schema": cfg["schema_name"]},
            ).scalar_one()
            == 0
        )
        attrs = connection.execute(
            text(
                "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = current_user"
            )
        ).one()
        assert tuple(attrs) == (False, False, False, True)
        assert connection.execute(
            text(
                "SELECT has_database_privilege(:role, current_database(), 'CONNECT') AND NOT has_database_privilege(:role, current_database(), 'CREATE')"
            ),
            {"role": cfg["user"]},
        ).scalar_one()


def test_real_bind_preserves_force_rls_and_complete_operator_visibility(
    principal_database, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    receipt = tmp_path / "binding.json"
    plan = rp.bind_runtime_principal(cfg, receipt_path=receipt)
    assert plan["status"] == "planned"
    result = rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    assert result["status"] == "applied"
    assert (
        json.loads(receipt.with_name("binding.result.json").read_text())["plan_sha256"]
        == plan["sha256"]
    )
    with rp.operator_connection(cfg) as connection:
        connection.execute(text(f'SET search_path TO "{cfg["schema_name"]}"'))
        assert_operator_role(connection)
        assert (
            connection.execute(
                text("SELECT count(*) FROM generic_template")
            ).scalar_one()
            == 4
        )
        for table in sorted(rp._WRITABLE | rp._READABLE | {rp._SCOPE}):
            connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one()
        assert connection.execute(
            text(
                "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class WHERE relnamespace = :oid AND relkind = 'r' AND relname <> '_tapdb_migrations'"
            ),
            {"oid": plan["schema"]["oid"]},
        ).scalar_one()
    engine = _runtime_engine(cfg)
    try:
        with engine.begin() as connection:
            apply_transaction_context(connection, _context(cfg))
            assert connection.execute(
                text("SELECT name FROM generic_template ORDER BY name")
            ).scalars().all() == ["row-0", "row-2"]
            # Custom GUCs cannot move the authenticated login's owner or tenant.
            connection.execute(
                text(
                    "SELECT set_config('session.current_owner_repo_name', 'another-owner', true)"
                )
            )
            connection.execute(
                text("SELECT set_config('session.current_tenant_id', :tenant, true)"),
                {"tenant": TENANT_B},
            )
            connection.execute(
                text("SELECT set_config('session.allow_global_rows', 'true', true)")
            )
            assert connection.execute(
                text("SELECT name FROM generic_template ORDER BY name")
            ).scalars().all() == ["row-0", "row-2"]
            with pytest.raises(Exception, match="does not match immutable"):
                connection.execute(text("SELECT tapdb_assert_runtime_role()"))
        for sql in (
            "CREATE TABLE forbidden_table(id integer)",
            "UPDATE tapdb_runtime_principal_scope SET allow_global_rows = TRUE",
            "UPDATE _tapdb_migrations SET filename = 'forbidden'",
            "SELECT setval('tpx_instance_seq', 1, false)",
            "UPDATE generic_template SET name = 'forbidden' WHERE name = 'row-2'",
        ):
            with pytest.raises(Exception):
                with engine.begin() as connection:
                    apply_transaction_context(connection, _context(cfg))
                    connection.execute(text(sql))
    finally:
        engine.dispose()


def test_real_receipt_stale_and_scope_immutable(principal_database, tmp_path):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    receipt = tmp_path / "binding.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(f'GRANT USAGE ON SCHEMA "{cfg["schema_name"]}" TO "{cfg["user"]}"')
        )
    with pytest.raises(rp.RuntimePrincipalError, match="stale"):
        rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    second = tmp_path / "binding-current.json"
    rp.bind_runtime_principal(cfg, receipt_path=second)
    rp.bind_runtime_principal(cfg, apply=True, receipt_path=second)
    with pytest.raises(Exception, match="immutable"):
        with rp.operator_connection(cfg) as connection:
            connection.execute(
                text(
                    f'UPDATE "{cfg["schema_name"]}".tapdb_runtime_principal_scope SET allow_global_rows = TRUE'
                )
            )
    changed = {**cfg, "tenant_id": TENANT_B}
    with pytest.raises(rp.RuntimePrincipalError, match="conflicting immutable"):
        rp.bind_runtime_principal(changed, receipt_path=tmp_path / "conflict.json")


@pytest.mark.parametrize("change_after_plan", [False, True])
def test_real_post_restore_bind_establishes_only_reviewed_connect(
    principal_database, tmp_path, change_after_plan
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'REVOKE ALL ON DATABASE "{cfg["database"]}" FROM PUBLIC, "{cfg["user"]}"'
            )
        )
    engine = _runtime_engine(cfg)
    try:
        with pytest.raises(Exception, match="permission denied for database"):
            with engine.connect():
                pytest.fail("Runtime connected before receipt-bound target activation")
        receipt = tmp_path / "post-restore.json"
        plan = rp.bind_runtime_principal(cfg, receipt_path=receipt)
        assert plan["database_access"]["runtime_connect"] is False
        if change_after_plan:
            with rp.operator_connection(cfg) as connection:
                connection.execute(
                    text(
                        f'GRANT CONNECT ON DATABASE "{cfg["database"]}" TO "{cfg["user"]}"'
                    )
                )
            with pytest.raises(rp.RuntimePrincipalError, match="stale"):
                rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
            assert not receipt.with_name("post-restore.result.json").exists()
        else:
            result = rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
            assert result["database_access"]["runtime_connect"] is True
            with engine.begin() as connection:
                apply_transaction_context(connection, _context(cfg))
                assert connection.execute(
                    text("SELECT name FROM generic_template ORDER BY name")
                ).scalars().all() == ["row-0", "row-2"]
                assert not connection.execute(
                    text(
                        "SELECT has_database_privilege(current_user, current_database(), 'CREATE') "
                        "OR has_database_privilege(current_user, current_database(), 'TEMPORARY')"
                    )
                ).scalar_one()
    finally:
        engine.dispose()


def test_real_operator_check_rejects_missing_policy(principal_database):
    cfg = principal_database
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'DROP POLICY tapdb_operator_access ON "{cfg["schema_name"]}".generic_instance'
            )
        )
    with pytest.raises(Exception, match="complete FORCE-RLS"):
        with rp.operator_connection(cfg) as connection:
            connection.execute(
                text(
                    operator_role_assertion_sql(
                        schema_name=cfg["schema_name"],
                        operator_user=cfg["operator_user"],
                    )
                )
            )


def test_real_operator_check_rejects_applicable_restrictive_policy(
    principal_database, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'CREATE POLICY unexpected_restriction ON "{cfg["schema_name"]}".generic_template AS RESTRICTIVE TO PUBLIC USING (false)'
            )
        )
    with pytest.raises(Exception, match="complete FORCE-RLS"):
        rp.bind_runtime_principal(cfg, receipt_path=tmp_path / "restricted-bind.json")


def test_real_historical_nonforced_owner_capture_needs_no_schema_mutation(
    principal_database,
):
    cfg = principal_database
    with rp.operator_connection(cfg) as connection:
        connection.execute(text(f'CREATE SCHEMA "{cfg["schema_name"]}"'))
        connection.execute(
            text(f'CREATE TABLE "{cfg["schema_name"]}".historical_rows (id integer)')
        )
        connection.execute(
            text(f'INSERT INTO "{cfg["schema_name"]}".historical_rows VALUES (1), (2)')
        )
        connection.execute(
            text(
                f'ALTER TABLE "{cfg["schema_name"]}".historical_rows ENABLE ROW LEVEL SECURITY'
            )
        )
        connection.execute(
            text(
                f'CREATE POLICY historical_runtime_filter ON "{cfg["schema_name"]}".historical_rows USING (false)'
            )
        )
    with rp.operator_connection(
        cfg, isolation_level="REPEATABLE READ", read_only=True
    ) as connection:
        assert_operator_role(
            connection,
            schema_name=cfg["schema_name"],
            operator_user=cfg["operator_user"],
        )
        connection.execute(text("SET LOCAL row_security = on"))
        assert (
            connection.execute(
                text(f'SELECT count(*) FROM "{cfg["schema_name"]}".historical_rows')
            ).scalar_one()
            == 2
        )
        assert connection.execute(
            text(
                "SELECT relrowsecurity AND NOT relforcerowsecurity FROM pg_class WHERE oid = :relation::regclass".replace(
                    ":relation::", "CAST(:relation AS text)::"
                )
            ),
            {"relation": f"{cfg['schema_name']}.historical_rows"},
        ).scalar_one()


def test_real_public_sequence_update_leak_rolls_back_binding(
    principal_database, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'GRANT UPDATE ON SEQUENCE "{cfg["schema_name"]}".tpx_instance_seq TO PUBLIC'
            )
        )
    receipt = tmp_path / "public-leak.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    with pytest.raises(rp.RuntimePrincipalError, match="forbidden effective object"):
        rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    with rp.operator_connection(cfg) as connection:
        assert (
            connection.execute(
                text(
                    f'SELECT count(*) FROM "{cfg["schema_name"]}".tapdb_runtime_principal_scope'
                )
            ).scalar_one()
            == 0
        )
    assert not receipt.with_name("public-leak.result.json").exists()


def test_real_fresh_grants_and_future_allocators_remain_constrained(principal_database):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        connection.execute(text(rp.runtime_scope_binding_sql(cfg["schema_name"], cfg)))
        connection.execute(
            text(
                rp.runtime_schema_grants_sql(
                    cfg["schema_name"], cfg["user"], operator_user=cfg["operator_user"]
                )
            )
        )
        connection.execute(
            text(f'CREATE SEQUENCE "{cfg["schema_name"]}".future_allocator')
        )
        connection.execute(
            text(f'CREATE TABLE "{cfg["schema_name"]}".operator_only (uid bigint)')
        )
        grants = rp.grant_proven_runtime_sequences(connection, cfg)
        assert "future_allocator" not in {grant["name"] for grant in grants}
    engine = _runtime_engine(cfg)
    try:
        with engine.begin() as connection:
            apply_transaction_context(connection, _context(cfg))
            assert (
                connection.execute(
                    text("SELECT count(*) FROM generic_template")
                ).scalar_one()
                == 2
            )
            assert (
                connection.execute(
                    text("SELECT nextval('gse_instance_seq')")
                ).scalar_one()
                == 1
            )
        for sql in (
            "SELECT nextval('future_allocator')",
            "SELECT setval('future_allocator', 10)",
            "SELECT * FROM operator_only",
            "UPDATE _tapdb_migrations SET filename = 'forbidden'",
        ):
            with pytest.raises(Exception):
                with engine.begin() as connection:
                    apply_transaction_context(connection, _context(cfg))
                    connection.execute(text(sql))
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "sql, error",
    [
        (
            "DROP POLICY generic_instance_scope_isolation ON generic_instance; CREATE POLICY generic_instance_scope_isolation ON generic_instance USING (true) WITH CHECK (true)",
            "policy authority",
        ),
        (
            "DROP TRIGGER tapdb_runtime_scope_immutable ON tapdb_runtime_principal_scope; CREATE TRIGGER tapdb_runtime_scope_immutable BEFORE UPDATE OR DELETE ON tapdb_runtime_principal_scope FOR EACH ROW WHEN (false) EXECUTE FUNCTION tapdb_reject_runtime_scope_mutation()",
            "trigger",
        ),
        (
            "DROP TRIGGER tapdb_runtime_scope_immutable ON tapdb_runtime_principal_scope; CREATE TRIGGER tapdb_runtime_scope_immutable BEFORE UPDATE ON tapdb_runtime_principal_scope FOR EACH ROW EXECUTE FUNCTION tapdb_reject_runtime_scope_mutation()",
            "trigger",
        ),
        (
            "CREATE OR REPLACE FUNCTION tapdb_reject_runtime_scope_mutation() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END; $$",
            "routine body",
        ),
        ("ALTER FUNCTION tapdb_current_tenant_id() SECURITY INVOKER", "routine body"),
        (
            "ALTER FUNCTION tapdb_current_domain_code() SET search_path TO pg_temp, pg_catalog",
            "routine body",
        ),
        (
            "ALTER TABLE tapdb_runtime_principal_scope DISABLE TRIGGER tapdb_runtime_scope_immutable",
            "trigger",
        ),
    ],
)
def test_real_binding_rejects_noncanonical_security(
    principal_database, tmp_path, sql, error
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{cfg["schema_name"]}"'))
        connection.exec_driver_sql(sql, execution_options={"no_parameters": True})
    receipt = tmp_path / "unsafe-catalog.json"
    with pytest.raises(rp.RuntimePrincipalError, match=error):
        rp.bind_runtime_principal(cfg, receipt_path=receipt)
    assert not receipt.exists()


def _install_preserved_extras(cfg):
    with rp.operator_connection(cfg) as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{cfg["schema_name"]}"'))
        connection.execute(
            text("CREATE TABLE historical_assertion (uid bigint, payload text)")
        )
        connection.execute(
            text("INSERT INTO historical_assertion VALUES (1, 'retained assertion')")
        )
        connection.execute(
            text(
                "CREATE VIEW historical_view AS SELECT payload FROM historical_assertion"
            )
        )
        connection.execute(text("CREATE SEQUENCE historical_allocator"))
        connection.execute(
            text(
                "CREATE FUNCTION historical_operator_export() RETURNS text LANGUAGE sql SECURITY DEFINER AS $$ SELECT 'operator only'::text $$"
            )
        )
        connection.execute(
            text("REVOKE ALL ON FUNCTION historical_operator_export() FROM PUBLIC")
        )
        connection.execute(
            text(
                "CREATE AGGREGATE historical_collect (text) "
                "(SFUNC = pg_catalog.textcat, STYPE = text, INITCOND = '')"
            )
        )
        connection.execute(
            text("REVOKE ALL ON FUNCTION historical_collect(text) FROM PUBLIC")
        )


@pytest.mark.parametrize("mixed_owner", [False, True])
def test_real_preserved_extras_are_unchanged_and_ungranted(
    principal_database, pg_instance, tmp_path, mixed_owner
):
    from sqlalchemy.engine import make_url

    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    _install_preserved_extras(cfg)
    if mixed_owner:
        admin = create_engine(
            make_url(pg_instance["operator_dsn"]).set(database=cfg["database"])
        )
        try:
            with admin.begin() as connection:
                table = f'"{cfg["schema_name"]}".historical_assertion'
                connection.execute(
                    text(f'ALTER TABLE {table} OWNER TO "{pg_instance["user"]}"')
                )
                connection.execute(
                    text(f'GRANT SELECT ON TABLE {table} TO "{cfg["operator_user"]}"')
                )
        finally:
            admin.dispose()
    receipt = tmp_path / "extras.json"
    before = rp.bind_runtime_principal(cfg, receipt_path=receipt)
    assert not any(
        grant["name"].startswith("historical_") for grant in before["grants"]
    )
    assert not any(
        routine["name"].startswith("historical_")
        for routine in before["routine_grants"]
    )
    rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        connection.execute(text("SET LOCAL search_path TO pg_catalog, public"))
        after = rp.build_runtime_principal_binding_plan(connection, cfg)
        assert (
            connection.execute(text("SHOW search_path")).scalar_one()
            == "pg_catalog, public"
        )
        assert (
            connection.execute(
                text(f'SELECT payload FROM "{cfg["schema_name"]}".historical_assertion')
            ).scalar_one()
            == "retained assertion"
        )
    for catalog in ("objects", "functions"):
        assert [
            row for row in before[catalog] if row["name"].startswith("historical_")
        ] == [row for row in after[catalog] if row["name"].startswith("historical_")]


@pytest.mark.parametrize(
    "sql",
    [
        "GRANT SELECT ON historical_assertion TO PUBLIC",
        "GRANT SELECT (payload) ON historical_assertion TO {runtime}",
        "GRANT USAGE ON SEQUENCE historical_allocator TO PUBLIC",
        "GRANT EXECUTE ON FUNCTION historical_operator_export() TO PUBLIC",
        "GRANT EXECUTE ON FUNCTION historical_collect(text) TO PUBLIC",
        "GRANT UPDATE (prefix) ON tapdb_identity_prefix_config TO PUBLIC",
    ],
)
def test_real_binding_refuses_effective_column_routine_and_sequence_leaks(
    principal_database, tmp_path, sql
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    _install_preserved_extras(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{cfg["schema_name"]}"'))
        connection.execute(text(sql.format(runtime=f'"{cfg["user"]}"')))
    receipt = tmp_path / "leak.json"
    with pytest.raises(rp.RuntimePrincipalError, match="forbidden effective"):
        rp.bind_runtime_principal(cfg, receipt_path=receipt)
        rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    assert not receipt.with_name("leak.result.json").exists()
    with rp.operator_connection(cfg) as connection:
        assert (
            connection.execute(
                text(
                    f'SELECT count(*) FROM "{cfg["schema_name"]}".tapdb_runtime_principal_scope'
                )
            ).scalar_one()
            == 0
        )


def test_real_binding_removes_managed_column_grant_options(
    principal_database, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'GRANT SELECT (prefix) ON "{cfg["schema_name"]}".tapdb_identity_prefix_config TO "{cfg["user"]}" WITH GRANT OPTION'
            )
        )
    receipt = tmp_path / "column-options.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    rp.bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    with rp.operator_connection(cfg) as connection:
        assert not connection.execute(
            text(
                "SELECT has_any_column_privilege(:role, :object, 'SELECT WITH GRANT OPTION')"
            ),
            {
                "role": cfg["user"],
                "object": f'"{cfg["schema_name"]}".tapdb_identity_prefix_config',
            },
        ).scalar_one()


@pytest.mark.parametrize("recipient", ["runtime", "PUBLIC"])
def test_real_binding_denies_pg17_maintain_without_breaking_pg16(
    principal_database, tmp_path, recipient
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    _install_preserved_extras(cfg)
    with rp.operator_connection(cfg) as connection:
        server_version = int(
            connection.execute(text("SHOW server_version_num")).scalar_one()
        )
        if server_version >= 170000:
            role = f'"{cfg["user"]}"' if recipient == "runtime" else "PUBLIC"
            connection.execute(
                text(
                    f'GRANT MAINTAIN ON "{cfg["schema_name"]}".historical_assertion TO {role}'
                )
            )
    receipt = tmp_path / "maintain.json"
    if server_version >= 170000:
        with pytest.raises(rp.RuntimePrincipalError, match="forbidden effective"):
            rp.bind_runtime_principal(cfg, receipt_path=receipt)
        assert not receipt.exists()
    else:
        # PG16's privilege parser rejects MAINTAIN. The conditional proof must
        # remain usable on this supported version, not skip the whole check.
        assert (
            rp.bind_runtime_principal(cfg, receipt_path=receipt)["status"] == "planned"
        )


def test_real_global_default_privilege_leak_rejected_before_binding(
    principal_database, tmp_path
):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{cfg["operator_user"]}" GRANT UPDATE ON SEQUENCES TO PUBLIC'
            )
        )
    with pytest.raises(Exception, match="Global or PUBLIC default privileges"):
        rp.bind_runtime_principal(cfg, receipt_path=tmp_path / "unsafe-defaults.json")


def test_real_retained_operator_session_owns_transactions_and_holds_session_locks(
    principal_database,
):
    cfg = principal_database
    key = int(uuid.uuid4().hex[:15], 16)
    with rp.operator_session(cfg, isolation_level="REPEATABLE READ") as connection:
        assert not connection.in_transaction()
        with connection.begin():
            first_pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
            assert (
                connection.execute(text("SHOW transaction_isolation")).scalar_one()
                == "repeatable read"
            )
            connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
        assert not connection.in_transaction()
        with rp.operator_connection(cfg) as other:
            assert (
                other.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
                ).scalar_one()
                is False
            )
        with connection.begin():
            assert (
                connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                == first_pid
            )
            assert (
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": key}
                ).scalar_one()
                is True
            )


def _complete_native_identity_bindings(connection, cfg):
    from daylily_tapdb.issuance import profile_from_config

    schema = cfg["schema_name"]
    # The minimal fixture installs three bindings. Supply every native
    # type binding an actual historical TapDB installation would have.
    for prefix in profile_from_config(cfg).identity_prefixes().values():
        connection.execute(
            text(
                f'CREATE SEQUENCE IF NOT EXISTS "{schema}".{prefix.lower()}_instance_seq'
            )
        )
    connection.execute(
        text(
            f'INSERT INTO "{schema}".tapdb_identity_prefix_config '
            "(entity, domain_code, issuer_app_code, prefix) "
            "VALUES (:entity, :domain, :owner, :prefix) ON CONFLICT DO NOTHING"
        ),
        [
            {
                "entity": entity,
                "domain": cfg["domain_code"],
                "owner": cfg["owner_repo_name"],
                "prefix": prefix,
            }
            for entity, prefix in profile_from_config(cfg).identity_prefixes().items()
        ],
    )


def test_native_profile_cutover_retains_rows_and_retires_old_grants(
    principal_database, versioned_issuance_config, attributed_write, tmp_path
):
    """Plan and apply as a constrained operator, then issue as the bound tenant."""
    from dataclasses import replace

    from sqlalchemy.orm import Session

    from daylily_tapdb import user_store
    from daylily_tapdb.cli.db import _sync_identity_prefix_config
    from daylily_tapdb.issuance import profile_from_config
    from daylily_tapdb.issuance_lifecycle import (
        IssuanceTransitionError,
        transition_issuance_profile,
    )

    new_profile = versioned_issuance_config["issuance_profile"]
    proposed = profile_from_config(versioned_issuance_config)
    # This database's existing logical owner differs from the isolated profile
    # fixture's owner. Supply that owner's own private, offline assignment file.
    assignments = tmp_path / "operator-assigned.json"
    assignments.write_text(
        json.dumps(
            {
                "version": "1",
                "ownership": {
                    "LAB": {
                        app: {"issuer_app_code": principal_database["owner_repo_name"]}
                        for app in proposed.role_prefixes.prefixes()
                    }
                },
            }
        )
    )
    cfg = {
        **principal_database,
        "domain_registry_path": versioned_issuance_config["domain_registry_path"],
        "prefix_ownership_registry_path": str(assignments),
        "governance_authorization": {"deployment_environment": "development"},
    }
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    schema = cfg["schema_name"]
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        _complete_native_identity_bindings(connection, cfg)
        apply_transaction_context(
            connection,
            replace(_context(cfg), tenant_id=None, allow_global_rows=True),
            assert_runtime_role=False,
        )
        actor_definition = connection.execute(
            text("""
                INSERT INTO generic_template
                    (name, category, type, subtype, version, polymorphic_discriminator,
                     instance_prefix, bstatus, is_singleton)
                VALUES ('System user', 'actor', 'user', 'system', '1.0',
                        'actor_template', 'SYS', 'active', false)
                RETURNING uid
            """)
        ).scalar_one()
        with Session(connection) as session:
            old_account, created = user_store.create_or_get(
                session, login_identifier="old@example.test"
            )
            assert created
        original = connection.execute(
            text(f'SELECT uid, euid FROM "{schema}".generic_template ORDER BY uid')
        ).all()
    updated_cfg = {**cfg, "issuance_profile": new_profile}
    with pytest.raises(RuntimeError, match="conflicts with explicit configuration"):
        _sync_identity_prefix_config(updated_cfg)

    binding = tmp_path / "runtime.json"
    pending = rp.bind_runtime_principal(cfg, receipt_path=binding)
    assert pending["existing_scope"] is None
    rp.bind_runtime_principal(cfg, receipt_path=binding, apply=True)
    transition = {
        "expected_profile": cfg["issuance_profile"],
        "new_profile": new_profile,
        "receipt_path": tmp_path / "transition.json",
        "attribution": attributed_write,
    }
    preview = transition_issuance_profile(cfg, **transition, preview_only=True)
    assert preview["operation"] == "role-prefix-transition"
    assert not transition["receipt_path"].exists()
    with pytest.raises(IssuanceTransitionError, match="preview"):
        transition_issuance_profile(cfg, **transition, preview_only=True, apply=True)
    plan = transition_issuance_profile(cfg, **transition)
    assert plan["operation"] == "role-prefix-transition"
    impact = plan["euid_format"]
    assert impact["current"]["hyphens"] == 3
    assert impact["proposed"]["hyphens"] == 2
    assert impact["changes"] and impact["requires_acceptance"] == "2.0.0"
    assert "Breaking change" in impact["warning"]
    for accepted in (None, "1.0.1", "2.1.0"):
        with pytest.raises(
            IssuanceTransitionError, match="--accept-euid-format-change 2.0.0"
        ):
            transition_issuance_profile(
                cfg, **transition, apply=True, accept_euid_format_change=accepted
            )
    transition["accept_euid_format_change"] = "2.0.0"
    with pytest.raises(IssuanceTransitionError, match="Only supply"):
        transition_issuance_profile(cfg, **transition, preview_only=True)
    assert {item["prefix"] for item in plan["role_allocators"]} == {
        "GX",
        "TX",
        "LX",
        "FR",
        "SA",
        "SP",
    }
    with pytest.raises(IssuanceTransitionError, match="stale"):
        transition_issuance_profile(
            cfg,
            **{
                **transition,
                "new_profile": {**new_profile, "registry_revision": "different"},
            },
            apply=True,
        )
    result = transition_issuance_profile(cfg, **transition, apply=True)
    assert result["status"] == "applied"
    assert result["previous_profile"] == {"version": 1, "mode": "canonical"}
    assert result["accepted_euid_spec_version"] == "2.0.0"
    assert result["euid_format"] == impact
    assert result["new_profile"] == new_profile
    assert "tpx_instance_seq" in {
        grant["name"] for grant in result["retired_runtime_grants"]
    }
    # The same APP sequences can survive a recovery or a change of registry.
    # Their presence cannot prove the currently configured issuer is installed.
    for mismatch in (
        {"site": "ALT"},
        {"registry_revision": "different-revision"},
        {
            "role_prefixes": {
                **new_profile["role_prefixes"],
                "generic": "TX",
                "template": "GX",
            }
        },
    ):
        other = {**updated_cfg, "issuance_profile": {**new_profile, **mismatch}}
        with pytest.raises(
            rp.RuntimePrincipalError, match="installed issuance profile"
        ):
            rp.bind_runtime_principal(
                other, receipt_path=tmp_path / "wrong-profile.json"
            )
    with pytest.raises(rp.RuntimePrincipalError, match="installed issuance profile"):
        rp.bind_runtime_principal(cfg, receipt_path=tmp_path / "stale-historical.json")
    with pytest.raises(IssuanceTransitionError, match="do not replay"):
        transition_issuance_profile(cfg, **transition, apply=True)
    with rp.operator_connection(
        updated_cfg, isolation_level="SERIALIZABLE"
    ) as connection:
        connection.execute(text(issuance_profile_binding_sql(updated_cfg)))
        assert (
            connection.execute(
                text(f'SELECT uid, euid FROM "{schema}".generic_template ORDER BY uid')
            ).all()
            == original
        )
        apply_transaction_context(
            connection,
            replace(_context(updated_cfg), tenant_id=None, allow_global_rows=True),
            assert_runtime_role=False,
        )
        with Session(connection) as session:
            replayed, created = user_store.create_or_get(
                session, login_identifier="old@example.test"
            )
            assert not created and replayed.euid == old_account.euid
            new_account, created = user_store.create_or_get(
                session, login_identifier="new@example.test"
            )
            assert created
            assert session.execute(
                text(
                    "SELECT template_uid, euid_prefix, euid_spec_version FROM generic_instance "
                    "WHERE uid = :uid"
                ),
                {"uid": new_account.uid},
            ).one() == (actor_definition, "GX", "2.0.0")

    engine = _runtime_engine(updated_cfg)
    try:
        with engine.begin() as connection:
            apply_transaction_context(connection, _context(updated_cfg))
            row = connection.execute(
                text("""
                    INSERT INTO generic_template (
                        name, tenant_id, polymorphic_discriminator, category, type,
                        subtype, version, instance_prefix, bstatus, is_singleton, json_addl
                    ) VALUES (
                        'Registered tube', :tenant, 'generic_template', 'specimen',
                        'sample', 'tube', '1.0', 'FR', 'active', false, '{}'::jsonb
                    ) RETURNING euid_prefix, euid_site, euid_spec_version, euid_registry_revision
                """),
                {"tenant": TENANT_A},
            ).one()
            assert tuple(row) == ("TX", "LAB", "2.0.0", "approved-revision")
    finally:
        engine.dispose()


@pytest.fixture
def governed_tenant(principal_database, versioned_issuance_config, tmp_path):
    """One v2 tenant, a distinct canonical user issuer and two reference contracts."""
    return provision_governed_tenant(
        principal_database, versioned_issuance_config, tmp_path
    )


def provision_governed_tenant(principal_database, versioned_issuance_config, tmp_path):
    from dataclasses import replace

    from sqlalchemy import insert

    from daylily_tapdb.audit_storage import grant_audit_sequences
    from daylily_tapdb.external_references import _canonical_template_definition
    from daylily_tapdb.issuance import profile_from_config
    from daylily_tapdb.models.template import generic_template

    cfg = {
        **principal_database,
        **versioned_issuance_config,
        "schema_name": principal_database["schema_name"],
    }
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(principal_database)
    profile = profile_from_config(cfg)
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:

        def global_scope(owner):
            apply_transaction_context(
                connection,
                replace(
                    _context(cfg),
                    owner_repo_name=owner,
                    tenant_id=None,
                    allow_global_rows=True,
                ),
                assert_runtime_role=False,
            )

        global_scope("daylily-tapdb")
        connection.execute(text("CREATE SEQUENCE sys_instance_seq"))
        actor = connection.exec_driver_sql(
            """
                WITH actor_definition AS (
                    INSERT INTO generic_template
                        (name, category, type, subtype, version,
                         polymorphic_discriminator, instance_prefix, bstatus)
                    VALUES ('System account', 'actor', 'user', 'system', '1.0',
                            'actor_template', 'SYS', 'active') RETURNING uid
                )
                INSERT INTO generic_instance
                    (name, category, type, subtype, version, polymorphic_discriminator,
                     template_uid, bstatus, json_addl)
                SELECT 'Account', 'actor', 'user', 'system', '1.0', 'actor_instance',
                       uid, 'active', '{"role":"operator","is_active":true}'::jsonb
                FROM actor_definition RETURNING uid, euid
            """
        ).one()
        global_scope(cfg["owner_repo_name"])
        connection.execute(text(issuance_profile_binding_sql(cfg)))
        connection.execute(
            text(
                "INSERT INTO tapdb_identity_prefix_config "
                "(domain_code, issuer_app_code, entity, prefix) "
                "VALUES (:domain, :owner, :entity, :prefix)"
            ),
            [
                {
                    "entity": entity,
                    "domain": cfg["domain_code"],
                    "owner": cfg["owner_repo_name"],
                    "prefix": prefix,
                }
                for entity, prefix in profile.identity_prefixes().items()
            ],
        )
        for app in profile.role_prefixes.prefixes():
            connection.execute(
                text(f"CREATE SEQUENCE IF NOT EXISTS {app.lower()}_instance_seq")
            )
        grant_audit_sequences(
            connection, database=cfg["database"], schema=cfg["schema_name"]
        )
        # A real reference reader checks the entire immutable definition.
        references = {}
        for version in ("2.0", "3.0"):
            definition = profile.project_core_template(
                _canonical_template_definition("tapdb_object", version)
            )
            del definition["_source_file"]
            references[version] = connection.execute(
                insert(generic_template.__table__)
                .values(definition)
                .returning(generic_template.uid, generic_template.euid)
            ).one()
    binding = tmp_path / "runtime.json"
    rp.bind_runtime_principal(cfg, receipt_path=binding)
    rp.bind_runtime_principal(cfg, receipt_path=binding, apply=True)
    return cfg, actor, references


def test_governed_issuer_can_grant_and_revoke_only_the_canonical_user_projection(
    governed_tenant, tmp_path
):
    cfg, actor, references = governed_tenant
    identity = {
        "user_uid": actor.uid,
        "user_euid": actor.euid,
        "enabled": True,
        "reason": "Grant the existing canonical identity",
        "receipt_path": tmp_path / "grant.json",
    }
    with pytest.raises(rp.RuntimePrincipalError, match="identity is unavailable"):
        rp.set_runtime_identity_access(
            cfg, **{**identity, "user_euid": references["2.0"].euid}
        )

    engine = _runtime_engine(cfg)
    try:

        def projection():
            with engine.begin() as connection:
                apply_transaction_context(connection, _context(cfg))
                assert (
                    connection.execute(
                        text("SELECT count(*) FROM generic_instance WHERE uid=:uid"),
                        {"uid": actor.uid},
                    ).scalar_one()
                    == 0
                )
                return connection.execute(
                    text("SELECT tapdb_resolve_user_authorization(:uid)"),
                    {"uid": actor.uid},
                ).scalar_one()

        assert projection() is None
        with pytest.raises(
            rp.RuntimePrincipalError, match="already in the requested state"
        ):
            rp.set_runtime_identity_access(cfg, **{**identity, "enabled": False})
        plan = rp.set_runtime_identity_access(cfg, **identity)
        assert plan["identity"]["issuer_app_code"] == "daylily-tapdb"
        with pytest.raises(rp.RuntimePrincipalError, match="path must be unused"):
            rp.set_runtime_identity_access(cfg, **identity)
        invalid = tmp_path / "changed.json"
        invalid.write_text(json.dumps({**plan, "enabled": False}))
        with pytest.raises(rp.RuntimePrincipalError, match="invalid digest"):
            rp.set_runtime_identity_access(
                cfg, **{**identity, "receipt_path": invalid}, apply=True
            )
        with pytest.raises(rp.RuntimePrincipalError, match="stale"):
            rp.set_runtime_identity_access(
                cfg, **{**identity, "reason": "changed"}, apply=True
            )
        result = rp.set_runtime_identity_access(cfg, **identity, apply=True)
        assert result["ordinary_scope_unchanged"] is True
        assert projection() == {
            "uid": actor.uid,
            "euid": actor.euid,
            "role": "operator",
            "is_active": True,
        }
        with pytest.raises(rp.RuntimePrincipalError, match="do not replay"):
            rp.set_runtime_identity_access(cfg, **identity, apply=True)
        revoke = {
            **identity,
            "enabled": False,
            "reason": "End access",
            "receipt_path": tmp_path / "revoke.json",
        }
        rp.set_runtime_identity_access(cfg, **revoke)
        rp.set_runtime_identity_access(cfg, **revoke, apply=True)
        assert projection() is None

        from dataclasses import replace

        next_grant = {**identity, "receipt_path": tmp_path / "reactivate.json"}
        rp.set_runtime_identity_access(cfg, **next_grant)
        with rp.operator_connection(cfg) as connection:
            apply_transaction_context(
                connection,
                replace(
                    _context(cfg),
                    owner_repo_name="daylily-tapdb",
                    tenant_id=None,
                    allow_global_rows=True,
                ),
                assert_runtime_role=False,
            )
            connection.execute(
                text("""
                    UPDATE generic_instance
                    SET json_addl=jsonb_set(json_addl, '{is_active}', 'false'::jsonb)
                    WHERE uid=:uid
                """),
                {"uid": actor.uid},
            )
        with pytest.raises(rp.RuntimePrincipalError, match="active owner"):
            rp.set_runtime_identity_access(cfg, **next_grant, apply=True)
        assert projection() is None
    finally:
        engine.dispose()


def test_inactive_counter_requires_exclusive_retired_declarations(principal_database):
    with rp.operator_connection(principal_database) as connection:
        connection.execute(text("""
            CREATE TEMP TABLE generic_template (
                instance_prefix text, bstatus text, is_deleted boolean,
                domain_code text, issuer_app_code text
            ) ON COMMIT DROP
        """))
        connection.execute(text("""
            INSERT INTO pg_temp.generic_template VALUES
                ('AA','disabled',false,'Z','owner'),
                ('AB','active',true,'Z','owner'),
                ('AC','inactive',false,'Z','owner'),
                ('AC','active',false,'Z','owner'),
                ('AD','disabled',false,'Z','other'),
                ('AE',NULL,false,'Z','owner'),
                ('AF','active',false,'Z','owner'),
                ('AG','inactive',false,'Z','owner')
        """))
        target = {"schema_name": "pg_temp", "domain_code": "Z", "owner_repo_name": "owner"}
        candidates = {p: p.lower() + "_instance_seq" for p in "AA AB AC AD AE AF AG AH".split()}
        assert rp._inactive_template_counters(connection, target, candidates) == [
            "aa_instance_seq", "ab_instance_seq", "ag_instance_seq"
        ]


@pytest.mark.parametrize("via_bind", [False, True])
def test_governed_reference_writer_advances_existing_enrollment_atomically(
    governed_tenant, tmp_path, via_bind
):
    cfg, _, references = governed_tenant
    old = {
        "template_version": "2.0",
        "enabled": True,
        "reason": "Allow historical object targets",
        "receipt_path": tmp_path / "old.json",
    }
    new = {
        "template_version": "3.0",
        "enabled": True,
        "reason": "Allow registered object targets",
        "receipt_path": tmp_path / "new.json",
    }
    with pytest.raises(rp.RuntimePrincipalError, match="template version"):
        rp.set_object_reference_access(cfg, **{**old, "template_version": "auto"})
    with pytest.raises(rp.RuntimePrincipalError, match="tenant login"):
        rp.set_object_reference_access({**cfg, "allow_global_claims": True}, **old)
    with pytest.raises(rp.RuntimePrincipalError, match="Grant reference template"):
        rp.set_object_reference_access(cfg, **old)
    occupied = {**new, "receipt_path": tmp_path / "unrelated.json"}
    rp.set_object_reference_access(cfg, **occupied)
    (tmp_path / "unrelated.result.json").write_text("{}")
    with pytest.raises(rp.RuntimePrincipalError, match="unapplied plan"):
        rp.set_object_reference_access(cfg, **occupied, apply=True)
    # Reproduce a pre-upgrade grant against a real historical template UID.
    with rp.operator_connection(cfg) as connection:
        connection.execute(
            text(f"""
                INSERT INTO "{cfg['schema_name']}".tapdb_object_reference_access
                (role_name, template_uid, enabled, approved_by, reason, plan_sha256)
                VALUES (:role, :uid, true, session_user, 'Prior release', :digest)
            """),
            {
                "role": cfg["user"],
                "uid": references["2.0"].uid,
                "digest": rp._seal({"role": cfg["user"], "version": "2.0"})["sha256"],
            },
        )
    if via_bind:
        receipt = tmp_path / "upgrade.json"
        pending = rp.bind_runtime_principal(cfg, receipt_path=receipt)
        move = pending["object_reference_access"]
        assert move["action"] == "advance"
        assert move["previous"]["template_uid"] == references["2.0"].uid
        assert move["template"]["uid"] == references["3.0"].uid
        bound = rp.bind_runtime_principal(cfg, receipt_path=receipt, apply=True)
        assert bound["object_reference_access"] == move
    original = rp.set_object_reference_access(cfg, **new)
    assert original["previous"]["version"] == ("3.0" if via_bind else "2.0")
    assert original["previous"]["enabled"] is True
    assert original["template"]["euid"] == references["3.0"].euid
    with pytest.raises(rp.RuntimePrincipalError, match="stale"):
        rp.set_object_reference_access(cfg, **{**new, "reason": "changed"}, apply=True)
    applied = rp.set_object_reference_access(cfg, **new, apply=True)
    assert rp.set_object_reference_access(cfg, **new, apply=True) == applied
    with pytest.raises(
        rp.RuntimePrincipalError, match="applied object-reference receipt"
    ):
        rp.set_object_reference_access(cfg, **{**new, "reason": "changed"}, apply=True)
    with pytest.raises(rp.RuntimePrincipalError, match="Revoke"):
        rp.set_object_reference_access(cfg, **{**old, "enabled": False})
    revoke = {
        **new,
        "enabled": False,
        "reason": "End current enrollment",
        "receipt_path": tmp_path / "revoke.json",
    }
    rp.set_object_reference_access(cfg, **revoke)
    rp.set_object_reference_access(cfg, **revoke, apply=True)
    receipt = tmp_path / "disabled.json"
    pending = rp.bind_runtime_principal(cfg, receipt_path=receipt)
    assert pending["object_reference_access"] is None
    rp.bind_runtime_principal(cfg, receipt_path=receipt, apply=True)
    new["receipt_path"] = tmp_path / "reenroll.json"
    plan = rp.set_object_reference_access(cfg, **new)
    assert plan["previous"]["enabled"] is False
    assert plan["previous"]["template_uid"] == references["3.0"].uid
    result = rp.set_object_reference_access(cfg, **new, apply=True)
    assert result["template"] == {
        "uid": references["3.0"].uid,
        "euid": references["3.0"].euid,
        "version": "3.0",
    }
    assert result["enabled"] is True
    (tmp_path / "reenroll.result.json").write_text("{}")
    with pytest.raises(
        rp.RuntimePrincipalError, match="existing object-reference result"
    ):
        rp.set_object_reference_access(cfg, **new, apply=True)


def test_singleton_race_has_one_lifetime_winner_per_tenant_and_global_scope(
    principal_database, tmp_path
):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Barrier

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from daylily_tapdb.factory import InstanceFactory, SingletonRetiredError
    from daylily_tapdb.templates import TemplateManager

    cfg = {
        **principal_database,
        "allow_global_claims": True,
        "additional_tenant_ids": [TENANT_B],
    }
    context = replace(_context(cfg), allow_global_rows=True)
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as connection:
        apply_transaction_context(
            connection, replace(context, tenant_id=None), assert_runtime_role=False
        )
        connection.execute(
            text("""
                INSERT INTO generic_template
                    (name, category, type, subtype, version, polymorphic_discriminator,
                     instance_prefix, bstatus, is_singleton)
                VALUES ('Inventory', 'set', 'inventory', 'singleton', '1.0',
                        'generic_template', 'GSE', 'active', true)
            """)
        )
    binding = tmp_path / "singletons.json"
    rp.bind_runtime_principal(cfg, receipt_path=binding)
    rp.bind_runtime_principal(cfg, receipt_path=binding, apply=True)
    engine = _runtime_engine(cfg)
    factory = InstanceFactory(TemplateManager(), domain_code=cfg["domain_code"])

    def claim(session, tenant):
        instance = factory.get_or_create_singleton_instance(
            session,
            "set/inventory/singleton/1.0/",
            "Inventory",
            tenant_id=uuid.UUID(tenant) if tenant else None,
        )
        return instance.uid, instance.euid

    race = Barrier(2)

    def compete(index):
        with Session(engine) as session, session.begin():
            worker = replace(
                context,
                attribution=replace(context.attribution, request_id=f"claim-{index}"),
            )
            apply_transaction_context(session, worker)

            @event.listens_for(session, "do_orm_execute")
            def synchronize_first_inserts(state):
                # Both initial SELECTs must miss before either writer can win.
                if state.is_insert:
                    race.wait(timeout=5)

            return claim(session, TENANT_A)

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            winners = list(workers.map(compete, range(2)))
        assert winners[0] == winners[1]
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, context)
            assert claim(session, TENANT_A) == winners[0]
            other = claim(session, TENANT_B)
            shared = claim(session, None)
            assert len({winners[0][0], other[0], shared[0]}) == 3
            session.execute(
                text("UPDATE generic_instance SET is_deleted=true WHERE uid=:uid"),
                {"uid": winners[0][0]},
            )
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, context)
            with pytest.raises(SingletonRetiredError) as err:
                claim(session, TENANT_A)
            retired = err.value.instance
            assert (retired.uid, retired.euid) == winners[0]
            assert claim(session, TENANT_B) == other
            assert claim(session, None) == shared
    finally:
        engine.dispose()


def test_template_manager_tracks_owner_and_retirement_in_one_session(
    principal_database,
):
    from dataclasses import replace

    from sqlalchemy.orm import Session

    from daylily_tapdb.templates import TemplateManager

    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    manager = TemplateManager()
    code = "set/scope-2/generic/1.0/"
    context = replace(_context(cfg), tenant_id=None, allow_global_rows=True)
    with rp.operator_connection(cfg) as connection, Session(connection) as session:
        apply_transaction_context(connection, context, assert_runtime_role=False)
        original = manager.get_template(session, code, domain_code="Z")
        assert original.name == "row-2"

        apply_transaction_context(
            connection,
            replace(context, owner_repo_name="another-owner"),
            assert_runtime_role=False,
        )
        assert manager.get_template(session, code, domain_code="Z") is None
        assert (
            manager.get_template_by_euid(session, original.euid, domain_code="Z")
            is None
        )
        connection.execute(
            text("""
                INSERT INTO generic_template
                    (name, category, type, subtype, version, polymorphic_discriminator,
                     instance_prefix, bstatus, is_singleton)
                VALUES ('Other owner', 'set', 'scope-2', 'generic', '1.0',
                        'generic_template', 'GSE', 'active', false)
            """)
        )
        other = manager.get_template(session, code, domain_code="Z")
        assert other.uid != original.uid
        assert other.name == "Other owner"
        assert (
            manager.get_template_by_euid(session, other.euid, domain_code="Z") is other
        )
        connection.execute(
            text("UPDATE generic_template SET is_deleted=true WHERE uid=:uid"),
            {"uid": other.uid},
        )
        assert manager.get_template(session, code, domain_code="Z") is None
        assert (
            manager.get_template_by_euid(session, other.euid, domain_code="Z") is None
        )
        assert (
            manager.list_templates(
                session, category="set", type_="scope-2", domain_code="Z"
            )
            == []
        )
        assert other in manager.list_templates(
            session, include_deleted=True, domain_code="Z"
        )
        assert other.is_deleted
        apply_transaction_context(connection, context, assert_runtime_role=False)
        assert manager.get_template(session, code, domain_code="Z") is original


def test_failed_child_layout_keeps_other_work_without_partially_claimed_identity(
    principal_database, tmp_path
):
    from dataclasses import replace

    from sqlalchemy.orm import Session

    from daylily_tapdb.factory import InstanceFactory
    from daylily_tapdb.factory.instance import IdentityScope
    from daylily_tapdb.templates import TemplateManager

    cfg = {**principal_database, "allow_global_claims": True}
    context = replace(_context(cfg), allow_global_rows=True)
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    child_code = "set/scope-2/generic/1.0"
    with rp.operator_connection(cfg) as connection:
        apply_transaction_context(
            connection, replace(context, tenant_id=None), assert_runtime_role=False
        )
        for subtype in ("natural", "singleton"):
            connection.execute(
                text("""
                    INSERT INTO generic_template
                        (name, category, type, subtype, version, polymorphic_discriminator,
                         instance_prefix, bstatus, is_singleton, json_addl)
                    VALUES (:subtype, 'set', 'layout', :subtype, '1.0',
                            'generic_template', 'GSE', 'active', :singleton, CAST(:layout AS jsonb))
                """),
                {
                    "subtype": subtype,
                    "singleton": subtype == "singleton",
                    "layout": json.dumps(
                        {
                            "instantiation_layouts": [
                                {
                                    "child_templates": [
                                        child_code,
                                        "set/layout/absent/1.0",
                                    ]
                                }
                            ]
                        }
                    ),
                },
            )
    receipt = tmp_path / "layout.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    rp.bind_runtime_principal(cfg, receipt_path=receipt, apply=True)
    engine = _runtime_engine(cfg)
    tenant = uuid.UUID(TENANT_A)
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    try:
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, context)
            kept = factory.create_instance(
                session, child_code, "caller work", tenant_id=tenant
            )
            with pytest.raises(
                ValueError, match="Template not found: set/layout/absent"
            ):
                factory.claim_instance_by_identity(
                    session,
                    template_code="set/layout/natural/1.0",
                    identity_key="layout:claim",
                    scope=IdentityScope.TENANT,
                    tenant_id=tenant,
                    name="natural parent",
                    create_children=True,
                )
            with pytest.raises(
                ValueError, match="Template not found: set/layout/absent"
            ):
                factory.get_or_create_singleton_instance(
                    session,
                    "set/layout/singleton/1.0",
                    "singleton parent",
                    tenant_id=tenant,
                )
            assert session.execute(
                text("SELECT uid FROM generic_instance")
            ).scalars().all() == [kept.uid]
            assert (
                session.execute(
                    text("SELECT count(*) FROM generic_instance_lineage")
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_historical_template_and_reference_transitions_keep_independent_grants(
    principal_database, attributed_write, tmp_path
):
    from daylily_tapdb.issuance import profile_from_config
    from daylily_tapdb.issuance_lifecycle import (
        IssuanceTransitionError,
        transition_issuance_profile,
    )

    domains = tmp_path / "domains.json"
    grants = tmp_path / "ownership.json"
    cfg = {
        **principal_database,
        "domain_registry_path": str(domains),
        "prefix_ownership_registry_path": str(grants),
    }
    owner = cfg["owner_repo_name"]
    names = set(profile_from_config(cfg).identity_prefixes().values()) | {"TA", "XC"}
    domains.write_text(json.dumps({"domains": {"Z": {"name": "local"}}}))
    grants.write_text(
        json.dumps(
            {
                "version": "0.4.8",
                "ownership": {
                    "Z": {prefix: {"issuer_app_code": owner} for prefix in names}
                },
            }
        )
    )
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)

    def transition(field, value, **kwargs):
        return transition_issuance_profile(
            cfg,
            expected_profile=cfg["issuance_profile"],
            new_profile={**cfg["issuance_profile"], field: value},
            receipt_path=kwargs.pop("receipt_path", tmp_path / f"{field}.json"),
            attribution=kwargs.pop("attribution", attributed_write),
            **kwargs,
        )

    with pytest.raises(IssuanceTransitionError, match="Attribution"):
        transition("template_prefix", "TA", attribution=None)
    with pytest.raises(IssuanceTransitionError, match="absolute"):
        transition("template_prefix", "TA", receipt_path=Path("relative.json"))
    with pytest.raises(
        IssuanceTransitionError, match="Persisted native identity bindings"
    ):
        transition("template_prefix", "TA")
    with rp.operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        _complete_native_identity_bindings(connection, cfg)
    receipt = tmp_path / "runtime.json"
    rp.bind_runtime_principal(cfg, receipt_path=receipt)
    rp.bind_runtime_principal(cfg, receipt_path=receipt, apply=True)

    invalid = tmp_path / "invalid.json"
    invalid.write_text("{}")
    with pytest.raises(IssuanceTransitionError, match="invalid native digest"):
        transition("template_prefix", "TA", receipt_path=invalid, apply=True)
    for field, value, expected in (
        ("template_prefix", "TA", "template-prefix-transition"),
        ("external_reference_prefix", "XC", "external-reference-prefix-transition"),
    ):
        plan = transition(field, value)
        assert plan["operation"] == expected
        with pytest.raises(IssuanceTransitionError, match="path must be unused"):
            transition(field, value)
        result = transition(field, value, apply=True)
        assert result["new_profile"] == {**cfg["issuance_profile"], field: value}
        cfg = {**cfg, "issuance_profile": result["new_profile"]}

    engine = _runtime_engine(cfg)
    try:
        with engine.begin() as conn:
            apply_transaction_context(conn, _context(cfg))
            assert conn.execute(
                text(
                    "SELECT tapdb_get_identity_prefix('generic_template'), "
                    "tapdb_issuance_policy()->>'external_reference_prefix', "
                    "has_sequence_privilege('ta_instance_seq', 'USAGE'), "
                    "has_sequence_privilege('xc_instance_seq', 'USAGE')"
                )
            ).one() == ("TA", "XC", True, True)
    finally:
        engine.dispose()
