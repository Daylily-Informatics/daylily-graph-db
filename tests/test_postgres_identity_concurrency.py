from __future__ import annotations

import json
import shutil
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

import daylily_tapdb.cli.db as db_mod
import daylily_tapdb.migration_identity as migration_identity
from daylily_tapdb.advisory_locks import (
    AdvisoryLockTimeoutError,
    acquire_transaction_advisory_lock,
)
from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.factory import (
    IdentityClaimOutcome,
    IdentityScope,
    InstanceFactory,
)
from daylily_tapdb.migration_identity import (
    apply_migration_preflight,
    build_migration_preflight,
)
from daylily_tapdb.runtime_principal import runtime_schema_grants_sql
from daylily_tapdb.security_context import Attribution
from daylily_tapdb.sequences import ensure_instance_prefix_sequence
from daylily_tapdb.templates.manager import TemplateManager
from tests.postgres_fences import disposable_postgres_target

runner = CliRunner()


def _attribution(operation: str) -> Attribution:
    return Attribution(
        actor_kind="service",
        actor_issuer="pytest",
        actor_subject="identity-concurrency",
        service_identity="tapdb-tests",
        request_id=uuid.uuid4().hex,
        operation_id=operation,
    )


def _set_operator_context(connection, schema_name: str, username: str) -> None:
    connection.execute(
        text(
            "SELECT set_config('search_path', :schema, true), "
            "set_config('session.current_config_identity', :schema, true), "
            "set_config('session.current_schema_name', :schema, true), "
            "set_config('session.current_domain_code', 'Z', true), "
            "set_config('session.current_owner_repo_name', "
            "'daylily-tapdb', true), "
            "set_config('session.current_tenant_id', '', true), "
            "set_config('session.current_username', :username, true), "
            "set_config('session.tapdb_attribution', :attribution, true), "
            "set_config('session.allow_global_rows', 'true', true)"
        ),
        {
            "schema": schema_name,
            "username": username,
            "attribution": _attribution(username).to_json(),
        },
    )


def _connection(pg_instance, app_username: str) -> TAPDBConnection:
    runtime_user = pg_instance["runtime_user"]
    runtime_dsn = (
        f"postgresql://{runtime_user}:@localhost:{pg_instance['port']}/"
        f"{pg_instance['database']}"
    )
    return TAPDBConnection(
        db_url=runtime_dsn,
        db_user=runtime_user,
        app_username=app_username,
        attribution=_attribution(app_username),
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=pg_instance["schema_name"],
        engine_type="local",
        allow_global_rows=True,
        config_identity=str(pg_instance["config_path"]),
    )


def _tenant_connection(
    pg_instance,
    *,
    role: str,
    tenant_id: uuid.UUID,
    config_identity: str,
    app_username: str,
) -> TAPDBConnection:
    return TAPDBConnection(
        db_url=(
            f"postgresql://{role}:@localhost:{pg_instance['port']}/"
            f"{pg_instance['database']}"
        ),
        db_user=role,
        app_username=app_username,
        attribution=_attribution(app_username),
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=pg_instance["schema_name"],
        tenant_id=str(tenant_id),
        allow_global_rows=True,
        config_identity=config_identity,
        engine_type="local",
    )


def _migration_target(pg_instance) -> dict[str, object]:
    return {
        "engine_type": "local",
        "host": "localhost",
        "port": str(pg_instance["port"]),
        "database": pg_instance["database"],
        "schema_name": pg_instance["schema_name"],
        "config_identity": str(pg_instance["config_path"]),
        "domain_code": "Z",
        "owner_repo_name": "daylily-tapdb",
        "issuance_profile": {"version": 1, "mode": "canonical"},
    }


def _install_legacy_outbox_fields(connection) -> None:
    """Reproduce the mixed payload/message schema consumed by the conversion."""
    connection.execute(
        text(
            "ALTER TABLE outbox_event ALTER COLUMN message_uid DROP NOT NULL; "
            "ALTER TABLE outbox_event ADD COLUMN IF NOT EXISTS event_id UUID; "
            "ALTER TABLE outbox_event ADD COLUMN IF NOT EXISTS event_type TEXT; "
            "ALTER TABLE outbox_event ADD COLUMN IF NOT EXISTS aggregate_euid TEXT; "
            "ALTER TABLE outbox_event ADD COLUMN IF NOT EXISTS payload JSONB; "
            "ALTER TABLE outbox_event ADD COLUMN IF NOT EXISTS delivered_dt TIMESTAMPTZ"
        )
    )


def _seed_owner_message_template(connection, *, owner: str) -> int:
    connection.execute(
        text(
            "SELECT set_config('session.current_owner_repo_name', :owner, true), "
            "set_config('session.current_username', 'migration:owner-template', true)"
        ),
        {"owner": owner},
    )
    connection.execute(
        text(
            "INSERT INTO tapdb_issuance_profile "
            "(domain_code, issuer_app_code, version, mode) "
            "VALUES ('Z', :owner, 1, 'canonical')"
        ),
        {"owner": owner},
    )
    connection.execute(
        text(
            "INSERT INTO tapdb_identity_prefix_config "
            "(entity, domain_code, issuer_app_code, prefix) VALUES "
            "('generic_template', 'Z', :owner, 'TPX'), "
            "('audit_log', 'Z', :owner, 'ADT')"
        ),
        {"owner": owner},
    )
    template_uid = connection.execute(
        text(
            "INSERT INTO generic_template ("
            "name, polymorphic_discriminator, category, type, subtype, version, "
            "instance_prefix, instance_polymorphic_identity, json_addl, "
            "validator_ref, json_addl_schema, bstatus, is_singleton, is_deleted"
            ") SELECT name, polymorphic_discriminator, category, type, subtype, "
            "version, instance_prefix, instance_polymorphic_identity, json_addl, "
            "validator_ref, json_addl_schema, bstatus, is_singleton, is_deleted "
            "FROM generic_template WHERE domain_code = 'Z' "
            "AND issuer_app_code = 'daylily-tapdb' AND category = 'message' "
            "AND type = 'webhook' AND subtype = 'event' AND version = '1.0' "
            "RETURNING uid"
        )
    ).scalar_one()
    connection.execute(
        text(
            "SELECT set_config('session.current_owner_repo_name', "
            "'daylily-tapdb', true)"
        )
    )
    return int(template_uid)


@pytest.fixture
def pg_instance(pg_instance, tmp_path):
    return disposable_postgres_target(pg_instance, tmp_path)


@pytest.fixture(autouse=True)
def _schema_and_templates(pg_instance):
    clear_cli_context()
    set_cli_context(
        client_id="testclient",
        database_name="testdb",
        config_path=pg_instance["config_path"],
    )
    try:
        applied = runner.invoke(app, ["db", "schema", "apply"])
        assert applied.exit_code == 0, applied.output
        seeded = runner.invoke(app, ["db", "data", "seed"])
        assert seeded.exit_code == 0, seeded.output
        yield
    finally:
        clear_cli_context()


def test_registered_base23_issuance_persists_the_original_binding(
    pg_instance, versioned_issuance_config, tmp_path
):
    from meridian_euid import base23

    from daylily_tapdb.audit_storage import grant_audit_sequences
    from daylily_tapdb.backup.receipts import Actor, write_receipt
    from daylily_tapdb.backup.source_contract import capture_source_contract
    from daylily_tapdb.identity_inventory import IdentityInventoryError
    from daylily_tapdb.identity_prefix_inventory import (
        capture_prefix_usage,
        project_source_contract_prefix,
    )
    from daylily_tapdb.issuance import issuance_profile_binding_sql, profile_from_config

    cfg = dict(versioned_issuance_config, schema_name=pg_instance["schema_name"])
    profile = profile_from_config(cfg)
    engine = _migration_test_engine(pg_instance["operator_dsn"])
    with engine.begin() as connection:
        _set_operator_context(
            connection, cfg["schema_name"], "pytest:registered-issuance"
        )
        connection.execute(
            text("SELECT set_config('session.current_owner_repo_name', :owner, true)"),
            {"owner": cfg["owner_repo_name"]},
        )
        connection.exec_driver_sql(issuance_profile_binding_sql(cfg))
        connection.execute(
            text(
                "INSERT INTO tapdb_identity_prefix_config "
                "(domain_code, issuer_app_code, entity, prefix) "
                "VALUES (:domain, :owner, :entity, :prefix)"
            ),
            [
                dict(
                    domain=cfg["domain_code"],
                    owner=cfg["owner_repo_name"],
                    entity=entity,
                    prefix=prefix,
                )
                for entity, prefix in profile.identity_prefixes().items()
            ],
        )
        connection.exec_driver_sql(
            "CREATE SEQUENCE IF NOT EXISTS gx_instance_seq; "
            "CREATE SEQUENCE tx_instance_seq START WITH 9223372036854775807; "
            "CREATE SEQUENCE lx_instance_seq; "
            "CREATE SEQUENCE sp_instance_seq; "
            "CREATE SEQUENCE sa_instance_seq; "
            "CREATE SEQUENCE fr_instance_seq START WITH 9007199254740993"
        )
        grant_audit_sequences(
            connection, database=pg_instance["database"], schema=cfg["schema_name"]
        )
        template_uid = connection.exec_driver_sql(
            "INSERT INTO generic_template (name, category, type, subtype, version, "
            "polymorphic_discriminator, instance_prefix, bstatus) "
            "VALUES ('Tube', 'specimen', 'sample', 'tube', '1.0', "
            "'generic_template', 'FR', 'active') RETURNING uid"
        ).scalar_one()
        instances = (
            connection.execute(
                text("""
                INSERT INTO generic_instance (name, category, type, subtype, version,
                    template_uid, polymorphic_discriminator, json_addl, bstatus)
                SELECT label, 'specimen', 'sample', 'tube', '1.0', :template_uid,
                       'generic_instance', jsonb_build_object(
                           'properties', jsonb_build_object('kind', 'frozen')), 'active'
                FROM (VALUES ('Parent'), ('Child')) AS names(label) RETURNING uid
            """),
                {"template_uid": template_uid},
            )
            .scalars()
            .all()
        )
        connection.execute(
            text(
                "INSERT INTO generic_instance_lineage "
                "(name, polymorphic_discriminator, parent_instance_uid, child_instance_uid) "
                "VALUES ('Derived', 'generic_instance_lineage', :parent, :child)"
            ),
            {"parent": instances[0], "child": instances[1]},
        )
        assert connection.execute(
            text(
                "SELECT lineage_parent_uid, lineage_child_uid FROM audit_log "
                "WHERE rel_table_name='generic_instance_lineage' "
                "AND issuer_app_code=:owner"
            ),
            {"owner": cfg["owner_repo_name"]},
        ).one() == (str(instances[0]), str(instances[1]))
        for table, prefix, count in (
            ("generic_template", "TX", 1),
            ("generic_instance", "FR", 2),
            ("generic_instance_lineage", "LX", 1),
            ("audit_log", "GX", 4),
        ):
            rows = connection.execute(
                text(
                    f"SELECT euid, euid_seq, domain_code, euid_spec_version, euid_site, "
                    f"euid_registry_revision, meridian_decode_base23(euid) AS decoded "
                    f"FROM {table} WHERE issuer_app_code=:owner"
                ),
                {"owner": cfg["owner_repo_name"]},
            ).all()
            assert len(rows) == count
            for row in rows:
                assert row.domain_code == "Z"
                assert row.euid_spec_version == "2.0.0"
                assert row.euid_site == "LAB"
                assert row.euid_registry_revision == profile.registry_revision
                assert row.decoded == row.euid_seq
                assert row.euid == base23.format(row.euid_site, prefix, row.euid_seq)

    # A registered SITE distinct from the operating domain must not hide
    # audit references in either live discovery or archived evidence.
    with engine.begin() as connection:
        target = _mapped_migration_target(
            connection,
            dict(
                _migration_target(pg_instance),
                owner_repo_name=cfg["owner_repo_name"],
                issuance_profile=cfg["issuance_profile"],
            ),
        )
        source = capture_source_contract(
            connection,
            schema_name=cfg["schema_name"],
            target=target,
            source_version="15.0.0",
        )
        journal = tmp_path.resolve() / "reservations"
        journal.mkdir()
        exact = source["sequence_inventory"]["target"]
        sequence = next(
            item
            for item in source["sequence_inventory"]["sequences"]
            if item["name"] == "lx_instance_seq"
        )
        floor = {
            "name": sequence["name"],
            "value": sequence["allocated_floor"],
            "source": "retained",
        }
        for named in (dict(exact, database="other"), exact):
            write_receipt(
                journal,
                operation="sequence_advance",
                status="succeeded",
                actor=Actor(surface="cli", username="pytest"),
                detail={"target": named, "floors": [floor]},
            )
        live = capture_prefix_usage(
            connection,
            schema_name=cfg["schema_name"],
            target=target,
            prefix="LX",
            allocation_receipts_dirs=[journal],
        )
        assert live["has_journal_reservations"]
        assert [
            r["floors"] for r in live["allocation_journals"][0]["reservations"]
        ] == [[floor]]
    archived = project_source_contract_prefix(source, prefix="LX")
    for report in (live, archived):
        assert report["domain_code"] == "Z"
        assert report["stored_identities"] == [
            {
                "table": "generic_instance_lineage",
                "owner": cfg["owner_repo_name"],
                "count": 1,
                "highest_assigned_sequence": 1,
            }
        ]
        assert report["audit_references"] == [{"table": "audit_log", "count": 1}]
        assert [entry["name"] for entry in report["native_sequences"]] == [
            "lx_instance_seq"
        ]
    audits = source["identity_inventory"]["tables"]["audit_log"]["rows"].values()
    edge = next(
        row["identity"]
        for row in audits
        if row["identity"]["rel_table_name"] == "generic_instance_lineage"
    )
    edge["rel_table_name"] = "generic_template"
    with pytest.raises(IdentityInventoryError, match="Unresolved archived"):
        project_source_contract_prefix(source, prefix="LX")


def test_postgresql_separate_sessions_claim_one_global_identity(pg_instance):
    barrier = threading.Barrier(2)
    identity_key = "labcore:sequencing_run:<persisted-euid>"

    def claim(index: int) -> tuple[int, IdentityClaimOutcome, object]:
        with _connection(pg_instance, f"identity-claim-{index}") as connection:
            with connection.session_scope(commit=True) as session:
                factory = InstanceFactory(TemplateManager(), domain_code="Z")
                barrier.wait(timeout=5)
                result = factory.claim_instance_by_identity(
                    session,
                    template_code="message/webhook/event/1.0/",
                    identity_key=identity_key,
                    name="Labcore sequencing run",
                    scope=IdentityScope.GLOBAL,
                    properties={"source": "labcore"},
                    command_evidence={"command": "register-run"},
                )
                return result.instance.uid, result.outcome, result.instance.tenant_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, range(2)))

    assert {row[0] for row in results} == {results[0][0]}
    assert sorted(row[1] for row in results) == sorted(
        [IdentityClaimOutcome.CREATED, IdentityClaimOutcome.EXISTING]
    )
    assert {row[2] for row in results} == {None}


def test_postgresql_tenant_identity_separates_tenants_and_serializes_same_tenant(
    pg_instance,
):
    suffix = uuid.uuid4().hex[:10]
    tenants = [uuid.uuid4(), uuid.uuid4()]
    roles = [f"tapdb_claim_tenant_a_{suffix}", f"tapdb_claim_tenant_b_{suffix}"]
    config_identities = [
        f"pytest://natural-identity/tenant-a/{suffix}",
        f"pytest://natural-identity/tenant-b/{suffix}",
    ]
    operator = create_engine(pg_instance["operator_dsn"])
    created_roles: list[str] = []
    try:
        with operator.begin() as connection:
            _set_operator_context(
                connection,
                pg_instance["schema_name"],
                "pytest:natural-identity-principal-fixture",
            )
            for role, tenant_id, config_identity in zip(
                roles, tenants, config_identities, strict=True
            ):
                connection.exec_driver_sql(
                    f'CREATE ROLE "{role}" LOGIN NOSUPERUSER NOBYPASSRLS '
                    "NOCREATEDB NOCREATEROLE NOREPLICATION"
                )
                created_roles.append(role)
                connection.exec_driver_sql(
                    f'GRANT CONNECT ON DATABASE "{pg_instance["database"]}" TO "{role}"'
                )
                connection.exec_driver_sql(
                    runtime_schema_grants_sql(
                        pg_instance["schema_name"],
                        role,
                        operator_user=pg_instance["operator_user"],
                    )
                )
                connection.exec_driver_sql(
                    "GRANT USAGE, SELECT ON SEQUENCE generic_instance_uid_seq, "
                    f'msg_instance_seq TO "{role}"'
                )
                connection.execute(
                    text(
                        "INSERT INTO tapdb_runtime_principal_scope ("
                        "role_name, config_identity, schema_name, domain_code, "
                        "issuer_app_code, tenant_id, allow_global_rows) VALUES ("
                        ":role, :config_identity, :schema_name, 'Z', "
                        "'daylily-tapdb', :tenant_id, true)"
                    ),
                    {
                        "role": role,
                        "config_identity": config_identity,
                        "schema_name": pg_instance["schema_name"],
                        "tenant_id": str(tenant_id),
                    },
                )
            posture = connection.execute(
                text(
                    "SELECT rolname, rolsuper, rolbypassrls, rolcreatedb, "
                    "rolcreaterole, rolreplication FROM pg_roles "
                    "WHERE rolname IN (:role_a, :role_b) ORDER BY rolname"
                ),
                {"role_a": roles[0], "role_b": roles[1]},
            ).all()
            assert len(posture) == 2
            assert all(not any(row[1:]) for row in posture)

        barrier = threading.Barrier(2)
        identity_key = f"migration-test:cross-tenant:{uuid.uuid4()}"

        def claim(index: int) -> tuple[int, IdentityClaimOutcome, uuid.UUID]:
            with _tenant_connection(
                pg_instance,
                role=roles[index],
                tenant_id=tenants[index],
                config_identity=config_identities[index],
                app_username=f"pytest:tenant-claim-{index}",
            ) as runtime:
                with runtime.session_scope(commit=True) as session:
                    barrier.wait(timeout=5)
                    result = InstanceFactory(
                        TemplateManager(), domain_code="Z"
                    ).claim_instance_by_identity(
                        session,
                        template_code="message/webhook/event/1.0/",
                        identity_key=identity_key,
                        name="Tenant-scoped claim",
                        scope=IdentityScope.TENANT,
                        tenant_id=tenants[index],
                        properties={"stable": True},
                    )
                    return (
                        result.instance.uid,
                        result.outcome,
                        result.instance.tenant_id,
                    )

        with ThreadPoolExecutor(max_workers=2) as executor:
            claims = list(executor.map(claim, range(2)))

        assert len({claim[0] for claim in claims}) == 2
        assert {claim[1] for claim in claims} == {IdentityClaimOutcome.CREATED}
        assert {claim[2] for claim in claims} == set(tenants)
        with operator.begin() as connection:
            _set_operator_context(
                connection,
                pg_instance["schema_name"],
                "pytest:natural-identity-principal-proof",
            )
            winners = connection.execute(
                text(
                    "SELECT uid, tenant_id, json_addl FROM generic_instance "
                    "WHERE identity_key = :identity_key ORDER BY tenant_id"
                ),
                {"identity_key": identity_key},
            ).all()
            assert {row.uid for row in winners} == {claim[0] for claim in claims}
            assert {row.tenant_id for row in winners} == set(tenants)
            assert all(
                row.json_addl["identity_claim"]["scope"] == "tenant"
                and uuid.UUID(row.json_addl["identity_claim"]["tenant_id"])
                == row.tenant_id
                for row in winners
            )

        same_tenant_key = f"migration-test:same-tenant:{uuid.uuid4()}"
        same_tenant_barrier = threading.Barrier(2)

        def same_tenant_claim(index: int) -> tuple[int, IdentityClaimOutcome]:
            with _tenant_connection(
                pg_instance,
                role=roles[0],
                tenant_id=tenants[0],
                config_identity=config_identities[0],
                app_username=f"pytest:same-tenant-claim-{index}",
            ) as runtime:
                with runtime.session_scope(commit=True) as session:
                    same_tenant_barrier.wait(timeout=5)
                    result = InstanceFactory(
                        TemplateManager(), domain_code="Z"
                    ).claim_instance_by_identity(
                        session,
                        template_code="message/webhook/event/1.0/",
                        identity_key=same_tenant_key,
                        name="Same tenant concurrent claim",
                        scope=IdentityScope.TENANT,
                        tenant_id=tenants[0],
                        properties={"stable": True},
                    )
                    return result.instance.uid, result.outcome

        with ThreadPoolExecutor(max_workers=2) as executor:
            same_tenant_claims = list(executor.map(same_tenant_claim, range(2)))

        assert len({claim[0] for claim in same_tenant_claims}) == 1
        assert {claim[1] for claim in same_tenant_claims} == {
            IdentityClaimOutcome.CREATED,
            IdentityClaimOutcome.EXISTING,
        }
    finally:
        if created_roles:
            with operator.begin() as connection:
                # The database belongs to this one case. Keep immutable role
                # bindings and audited rows intact until cluster teardown.
                for role in created_roles:
                    connection.exec_driver_sql(f'DROP OWNED BY "{role}"')
                    connection.exec_driver_sql(f'DROP ROLE "{role}"')
        operator.dispose()


def test_postgresql_different_natural_identity_keys_proceed_independently(pg_instance):
    barrier = threading.Barrier(2)
    keys = [f"migration-test:independent:{uuid.uuid4()}" for _ in range(2)]

    def claim(index: int) -> tuple[int, IdentityClaimOutcome]:
        with _connection(pg_instance, f"identity-independent-{index}") as connection:
            with connection.session_scope(commit=True) as session:
                barrier.wait(timeout=5)
                result = InstanceFactory(
                    TemplateManager(), domain_code="Z"
                ).claim_instance_by_identity(
                    session,
                    template_code="message/webhook/event/1.0/",
                    identity_key=keys[index],
                    name=f"Independent identity {index}",
                    scope=IdentityScope.GLOBAL,
                    properties={"index": index},
                )
                return result.instance.uid, result.outcome

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, range(2)))

    assert {row[1] for row in results} == {IdentityClaimOutcome.CREATED}
    assert len({row[0] for row in results}) == 2


def test_postgresql_rolled_back_first_claim_permits_second_create(pg_instance):
    first_inserted = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    identity_key = f"migration-test:rollback-winner:{uuid.uuid4()}"
    claim_args = {
        "template_code": "message/webhook/event/1.0/",
        "identity_key": identity_key,
        "name": "Rollback claim",
        "scope": IdentityScope.GLOBAL,
        "properties": {"stable": True},
    }

    def rolled_back_claim() -> int:
        with _connection(pg_instance, "identity-rollback-first") as connection:
            with connection.session_scope(commit=False) as session:
                result = InstanceFactory(
                    TemplateManager(), domain_code="Z"
                ).claim_instance_by_identity(session, **claim_args)
                first_inserted.set()
                assert release_first.wait(timeout=5)
                return result.instance.uid

    def committed_claim() -> tuple[int, IdentityClaimOutcome]:
        assert first_inserted.wait(timeout=5)
        second_started.set()
        with _connection(pg_instance, "identity-rollback-second") as connection:
            with connection.session_scope(commit=True) as session:
                result = InstanceFactory(
                    TemplateManager(), domain_code="Z"
                ).claim_instance_by_identity(session, **claim_args)
                return result.instance.uid, result.outcome

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(rolled_back_claim)
        assert first_inserted.wait(timeout=5)
        second = executor.submit(committed_claim)
        assert second_started.wait(timeout=5)
        assert not second.done()
        release_first.set()
        rolled_back_uid = first.result(timeout=5)
        committed_uid, outcome = second.result(timeout=5)

    assert outcome is IdentityClaimOutcome.CREATED
    assert committed_uid != rolled_back_uid
    with _connection(pg_instance, "identity-rollback-proof") as connection:
        with connection.session_scope(commit=False) as session:
            rows = session.execute(
                text(
                    "SELECT uid FROM generic_instance WHERE identity_key = :identity_key"
                ),
                {"identity_key": identity_key},
            ).scalars()
            assert list(rows) == [committed_uid]


def test_postgresql_committed_claim_becomes_visible_to_waiting_replay(pg_instance):
    first_inserted = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    identity_key = f"migration-test:committed-winner:{uuid.uuid4()}"
    claim_args = {
        "template_code": "message/webhook/event/1.0/",
        "identity_key": identity_key,
        "name": "Committed claim",
        "scope": IdentityScope.GLOBAL,
        "properties": {"stable": True},
    }

    def committed_first() -> tuple[int, IdentityClaimOutcome]:
        with _connection(pg_instance, "identity-commit-first") as connection:
            with connection.session_scope(commit=True) as session:
                result = InstanceFactory(
                    TemplateManager(), domain_code="Z"
                ).claim_instance_by_identity(session, **claim_args)
                first_inserted.set()
                assert release_first.wait(timeout=5)
                return result.instance.uid, result.outcome

    def waiting_replay() -> tuple[int, IdentityClaimOutcome]:
        assert first_inserted.wait(timeout=5)
        second_started.set()
        with _connection(pg_instance, "identity-commit-second") as connection:
            with connection.session_scope(commit=True) as session:
                result = InstanceFactory(
                    TemplateManager(), domain_code="Z"
                ).claim_instance_by_identity(session, **claim_args)
                return result.instance.uid, result.outcome

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(committed_first)
        assert first_inserted.wait(timeout=5)
        second = executor.submit(waiting_replay)
        assert second_started.wait(timeout=5)
        assert not second.done()
        release_first.set()
        winner_uid, winner_outcome = first.result(timeout=5)
        replay_uid, replay_outcome = second.result(timeout=5)

    assert winner_outcome is IdentityClaimOutcome.CREATED
    assert replay_outcome is IdentityClaimOutcome.EXISTING
    assert replay_uid == winner_uid


def test_postgresql_divergent_replay_returns_existing_winner_for_client_comparison(
    pg_instance,
):
    identity_key = f"migration-test:divergent:{uuid.uuid4()}"
    common = {
        "template_code": "message/webhook/event/1.0/",
        "identity_key": identity_key,
        "name": "Immutable identity claim",
        "scope": IdentityScope.GLOBAL,
        "properties": {"source": "first-request"},
    }
    with _connection(pg_instance, "identity-divergent-create") as connection:
        with connection.session_scope(commit=True) as session:
            created = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(session, **common)
            original_uid = created.instance.uid

    with _connection(pg_instance, "identity-divergent-replay") as connection:
        with connection.session_scope(commit=False) as session:
            replay = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(
                session,
                **{**common, "properties": {"source": "different-request"}},
            )
            assert replay.outcome is IdentityClaimOutcome.EXISTING
            assert replay.instance.uid == original_uid
            assert replay.instance.json_addl["properties"]["source"] == "first-request"
            rows = (
                session.execute(
                    text(
                        "SELECT uid FROM generic_instance "
                        "WHERE identity_key = :identity_key"
                    ),
                    {"identity_key": identity_key},
                )
                .scalars()
                .all()
            )
            assert rows == [original_uid]


def test_postgresql_existing_replay_does_not_damage_caller_transaction(pg_instance):
    identity_key = f"migration-test:outer-transaction:{uuid.uuid4()}"
    original = {
        "template_code": "message/webhook/event/1.0/",
        "identity_key": identity_key,
        "name": "Outer transaction identity",
        "scope": IdentityScope.GLOBAL,
        "properties": {"source": "original"},
    }
    with _connection(pg_instance, "identity-outer-create") as connection:
        with connection.session_scope(commit=True) as session:
            InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(session, **original)

    with _connection(pg_instance, "identity-outer-divergence") as connection:
        with connection.session_scope(commit=True) as session:
            unrelated = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).create_instance(
                session,
                "message/webhook/event/1.0/",
                "Caller-owned unrelated work",
                create_children=False,
            )
            unrelated_uid = unrelated.uid
            # The same session just drew this message's ordinal. Resolving
            # the already committed request must not draw another one.
            sequence_state = text("SELECT currval('msg_instance_seq')")
            before_replay = session.execute(sequence_state).scalar_one()
            replay = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(
                session,
                **{**original, "properties": {"source": "client-compares-this"}},
            )
            assert replay.outcome is IdentityClaimOutcome.EXISTING
            assert replay.instance.json_addl["properties"]["source"] == "original"
            assert session.execute(sequence_state).scalar_one() == before_replay

    with _connection(pg_instance, "identity-outer-proof") as connection:
        with connection.session_scope(commit=False) as session:
            assert (
                session.execute(
                    text("SELECT count(*) FROM generic_instance WHERE uid = :uid"),
                    {"uid": unrelated_uid},
                ).scalar_one()
                == 1
            )


def test_postgresql_soft_deleted_identity_is_replayed_not_reassigned(pg_instance):
    identity_key = f"migration-test:soft-deleted:{uuid.uuid4()}"
    claim_args = {
        "template_code": "message/webhook/event/1.0/",
        "identity_key": identity_key,
        "name": "Soft-deleted identity claim",
        "scope": IdentityScope.GLOBAL,
        "properties": {"source": "preservation-test"},
    }
    with _connection(pg_instance, "identity-soft-delete-create") as connection:
        with connection.session_scope(commit=True) as session:
            created = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(session, **claim_args)
            original_uid = created.instance.uid
            created.instance.is_deleted = True

    with _connection(pg_instance, "identity-soft-delete-replay") as connection:
        with connection.session_scope(commit=False) as session:
            replay = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(session, **claim_args)
            assert replay.outcome is IdentityClaimOutcome.EXISTING
            assert replay.instance.uid == original_uid
            assert replay.instance.is_deleted is True
            assert (
                session.execute(
                    text(
                        "SELECT count(*) FROM generic_instance "
                        "WHERE identity_key = :identity_key"
                    ),
                    {"identity_key": identity_key},
                ).scalar_one()
                == 1
            )


def test_postgresql_separate_session_advisory_lock_timeout_and_release(pg_instance):
    acquired = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with _connection(pg_instance, "lock-holder") as connection:
            with connection.session_scope(commit=True) as session:
                receipt = acquire_transaction_advisory_lock(
                    session, "tapdb.test", "same-object"
                )
                assert receipt.acquired is True
                assert "same-object" not in receipt.lock_fingerprint
                acquired.set()
                assert release.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(holder)
        assert acquired.wait(timeout=5)
        with _connection(pg_instance, "lock-contender") as connection:
            with pytest.raises(AdvisoryLockTimeoutError):
                with connection.session_scope(commit=False) as session:
                    acquire_transaction_advisory_lock(
                        session,
                        "tapdb.test",
                        "same-object",
                        timeout_seconds=0.1,
                        poll_interval_seconds=0.01,
                    )
        release.set()
        future.result(timeout=5)

    with _connection(pg_instance, "lock-after-release") as connection:
        with connection.session_scope(commit=False) as session:
            receipt = acquire_transaction_advisory_lock(
                session,
                "tapdb.test",
                "same-object",
                timeout_seconds=0,
            )
            assert receipt.acquired is True


def test_postgresql_advisory_lock_serializes_same_key_but_not_different_keys(
    pg_instance,
):
    holder_acquired = threading.Event()
    waiter_attempting = threading.Event()
    waiter_acquired = threading.Event()
    release_holder = threading.Event()

    def holder() -> None:
        with _connection(pg_instance, "lock-serialization-holder") as connection:
            with connection.session_scope(commit=True) as session:
                acquire_transaction_advisory_lock(
                    session, "tapdb.test", "serialized-object"
                )
                holder_acquired.set()
                assert release_holder.wait(timeout=5)

    def waiter() -> None:
        assert holder_acquired.wait(timeout=5)
        with _connection(pg_instance, "lock-serialization-waiter") as connection:
            with connection.session_scope(commit=False) as session:
                waiter_attempting.set()
                acquire_transaction_advisory_lock(
                    session, "tapdb.test", "serialized-object"
                )
                waiter_acquired.set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        holder_future = executor.submit(holder)
        waiter_future = executor.submit(waiter)
        assert holder_acquired.wait(timeout=5)
        assert waiter_attempting.wait(timeout=5)
        assert not waiter_acquired.wait(timeout=0.1)

        with _connection(pg_instance, "lock-independent-key") as connection:
            with connection.session_scope(commit=False) as session:
                independent = acquire_transaction_advisory_lock(
                    session,
                    "tapdb.test",
                    "different-object",
                    timeout_seconds=0,
                )
                assert independent.acquired is True

        release_holder.set()
        holder_future.result(timeout=5)
        waiter_future.result(timeout=5)
        assert waiter_acquired.is_set()


def test_postgresql_advisory_xact_lock_rollback_leaves_no_session_lock(pg_instance):
    with _connection(pg_instance, "lock-rollback-proof") as connection:
        with connection.session_scope(commit=False) as session:
            acquire_transaction_advisory_lock(session, "tapdb.test", "rollback-object")
            assert (
                session.execute(
                    text(
                        "SELECT count(*) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
                    )
                ).scalar_one()
                == 1
            )

        with connection.session_scope(commit=False) as session:
            assert (
                session.execute(
                    text(
                        "SELECT count(*) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
                    )
                ).scalar_one()
                == 0
            )
            replay = acquire_transaction_advisory_lock(
                session,
                "tapdb.test",
                "rollback-object",
                timeout_seconds=0,
            )
            assert replay.acquired is True


def _migration_test_engine(url, **kwargs):
    """Migration evidence uses one repeatable-read session, without stale caches."""
    from sqlalchemy.pool import NullPool

    return create_engine(
        url, isolation_level="REPEATABLE READ", poolclass=NullPool, **kwargs
    )


def _assert_only_catalog_prefix_evidence_added(receipt):
    """Every numeric state, owner, dependency and old mapping remains exact."""
    from copy import deepcopy

    before = receipt["sequence_pre_state"]
    after = deepcopy(receipt["sequence_post_state"])
    assert [item["name"] for item in before] == [item["name"] for item in after]
    for old, new in zip(before, after, strict=True):
        if old["mapping"] == new["mapping"]:
            continue
        addition = {
            "source": "catalog_annotation",
            "annotation": f"tapdb-prefix-binding/v1:{old['mapping']['prefix']}",
        }
        assert addition not in old["mapping"]["evidence"]
        assert new["mapping"]["evidence"].count(addition) == 1
        new["mapping"]["evidence"].remove(addition)
    assert before == after


def _mapped_migration_target(connection, target, *, source_schema_path=None):
    from tests.test_identity_inventory_helpers import verified_source_sequence_mappings

    return dict(
        target,
        sequence_mappings=verified_source_sequence_mappings(
            connection,
            schema_name=target["schema_name"],
            source_schema_path=source_schema_path
            or Path(__file__).resolve().parents[1] / "schema" / "tapdb_schema.sql",
        ),
    )


def _build_test_migration_preflight(
    connection, *, target, source_schema_path=None, **kwargs
):
    """Explicit fixture-source declarations precede every public preflight."""
    return build_migration_preflight(
        connection,
        target=_mapped_migration_target(
            connection, target, source_schema_path=source_schema_path
        ),
        **kwargs,
    )


def _assert_immutable_table_unchanged(before, after):
    """Compare every immutable cell and duplicate count, not an obsolete digest."""
    old_rows = {row["inventory_key"]: row for row in before["rows"]}
    new_rows = {row["inventory_key"]: row for row in after["rows"]}
    assert set(new_rows) == set(old_rows)
    assert before["immutable_columns"] == after["immutable_columns"]
    for key, row in old_rows.items():
        assert new_rows[key]["count"] == row["count"]
        for column in before["immutable_columns"]:
            assert (
                new_rows[key]["column_sha256"][column] == row["column_sha256"][column]
            )


def _apply_test_migration(
    engine,
    *,
    target,
    migrations_dir,
    preflight,
    receipts_dir,
    reconcile_failed_apply=True,
):
    """Run real acquire/apply/commit/finalize/release against an owned test DB.

    On a SQL failure, retain the actual rollback snapshot on the exception
    before a separately journaled allocator reconciliation reopens this shared
    fixture. Assertions inspect that snapshot, not post-reconciliation state.
    """
    from daylily_tapdb.backup.receipts import read_receipts
    from daylily_tapdb.backup.recovery import retained_recovery_state
    from daylily_tapdb.sequences import (
        SequenceProtectionError,
        acquire_database_writer_fence,
        apply_sequence_advance_plan,
        build_sequence_advance_plan,
        record_sequence_advance_outcome,
        release_database_writer_fence,
    )

    engine.dispose()
    target = dict(
        target,
        sequence_mappings=preflight["sequence_inventory"]["sequence_mappings"],
    )
    evidence_target = dict(
        preflight["target"],
        sequence_mappings=preflight["sequence_inventory"]["sequence_mappings"],
    )
    # Explicitly the independently created initdb control database used by
    # this fixture; this is never a runtime configuration default.
    control_engine = _migration_test_engine(engine.url.set(database="postgres"))
    try:
        with control_engine.connect() as control, engine.connect() as connection:
            fence = acquire_database_writer_fence(
                connection,
                control_connection=control,
                inventory=preflight["sequence_inventory"],
                receipts_dir=receipts_dir,
            )
            try:
                with connection.begin():
                    result = apply_migration_preflight(
                        connection,
                        migrations_dir=migrations_dir,
                        preflight=preflight,
                        target=target,
                        writer_fence=fence["fence"],
                        receipts_dir=receipts_dir,
                    )
            except Exception as exc:
                if getattr(exc, "recovery_intent", None) is not None:
                    with connection.begin():
                        migration_identity.finalize_migration_abort(
                            connection,
                            recovery_intent=exc.recovery_intent,
                            sequence_result=exc.sequence_result,
                            receipts_dir=receipts_dir,
                            writer_fence=fence["fence"],
                        )
                with connection.begin():
                    rollback_snapshot = build_migration_preflight(
                        connection,
                        migrations_dir=migrations_dir,
                        target=evidence_target,
                        receipts_dir=receipts_dir,
                    )
                exc.rollback_snapshot = rollback_snapshot
                retained = retained_recovery_state(
                    receipts_dir, target=preflight["target"]
                )
                plan = build_sequence_advance_plan(
                    rollback_snapshot["sequence_inventory"], floors=retained["floors"]
                )
                if not reconcile_failed_apply:
                    # The injected lost-result window must remain ambiguous.
                    # A different, higher-floor plan cannot waive that intent.
                    prior_receipts = read_receipts(receipts_dir)
                    with (
                        connection.begin(),
                        pytest.raises(
                            SequenceProtectionError,
                            match="Unresolved prior allocator intent",
                        ) as refused,
                    ):
                        apply_sequence_advance_plan(
                            connection,
                            plan,
                            writer_fence=fence["fence"],
                            receipts_dir=receipts_dir,
                        )
                    assert read_receipts(receipts_dir) == prior_receipts
                    exc.retry_refusal = str(refused.value)
                    exc.retry_plan = plan
                    exc.fence_receipt = fence
                    exc.retained_floors = retained["floors"]
                    raise
                with connection.begin():
                    advance = apply_sequence_advance_plan(
                        connection,
                        plan,
                        writer_fence=fence["fence"],
                        receipts_dir=receipts_dir,
                    )
                committed = record_sequence_advance_outcome(
                    advance,
                    receipts_dir=receipts_dir,
                    outcome="committed",
                    actor="pytest:rollback-reconciliation",
                )
                release_database_writer_fence(
                    connection,
                    fence,
                    result=committed,
                    receipts_dir=receipts_dir,
                    control_connection=control,
                )
                raise
            with connection.begin():
                completion = migration_identity.finalize_migration_recovery(
                    connection,
                    result,
                    receipts_dir=receipts_dir,
                    writer_fence=fence["fence"],
                )
            release_database_writer_fence(
                connection,
                fence,
                result=completion["allocator_result"],
                receipts_dir=receipts_dir,
                control_connection=control,
            )
            return result
    finally:
        control_engine.dispose()


def _reconcile_lost_migration_result(engine, *, failure, receipts_dir):
    """Explicitly take over this test's closed gate after its sessions exited.

    Shared observed-only reconciliation retains the missing allocator outcome;
    only a new reviewed advance and verified release reopen runtime access.
    """
    from daylily_tapdb.sequences import (
        acquire_database_writer_fence,
        apply_sequence_advance_plan,
        apply_writer_fence_takeover,
        build_sequence_advance_plan,
        build_writer_fence_takeover_plan,
        capture_sequence_inventory,
        record_sequence_advance_outcome,
        release_database_writer_fence,
    )

    original = failure.rollback_snapshot["sequence_inventory"]
    target = dict(original["target"], sequence_mappings=original["sequence_mappings"])
    control_engine = _migration_test_engine(engine.url.set(database="postgres"))
    try:
        with control_engine.connect() as control:
            plan = build_writer_fence_takeover_plan(
                control,
                target=target,
                receipts_dir=receipts_dir,
                fence_intent_receipt_id=failure.fence_receipt["intent_receipt_id"],
            )
            assert plan["observed_connections_allowed"] is False
            quarantine = apply_writer_fence_takeover(
                control,
                plan,
                target_connection_factory=engine.connect,
                receipts_dir=receipts_dir,
            )
            assert quarantine["phase"] == "quarantined"
            assert quarantine["old_operation_outcome"] == "unresolved_observed_only"
            assert quarantine["sequence_inventory"] == original
            assert all(
                floor in quarantine["retained_floors"]
                for floor in failure.retained_floors
            )
            with engine.connect() as connection:
                with connection.begin():
                    observed = capture_sequence_inventory(
                        connection, schema_name=target["schema_name"], target=target
                    )
                assert observed == original
                advance_plan = build_sequence_advance_plan(
                    observed, floors=quarantine["retained_floors"]
                )
                fence = acquire_database_writer_fence(
                    connection,
                    control_connection=control,
                    inventory=observed,
                    receipts_dir=receipts_dir,
                    quarantine_receipt=quarantine,
                )
                with connection.begin():
                    advance = apply_sequence_advance_plan(
                        connection,
                        advance_plan,
                        writer_fence=fence["fence"],
                        receipts_dir=receipts_dir,
                    )
                committed = record_sequence_advance_outcome(
                    advance,
                    receipts_dir=receipts_dir,
                    outcome="committed",
                    actor="pytest:lost-result-reconciliation",
                )
                assert committed["verification"]["ok"] is True
                release_database_writer_fence(
                    connection,
                    fence,
                    result=committed,
                    receipts_dir=receipts_dir,
                    control_connection=control,
                )
                return quarantine
    finally:
        control_engine.dispose()


def _migration_cli_evidence(pg_instance, tmp_path):
    """Explicit source mapping and separate control config for real CLI fences."""
    from sqlalchemy.pool import NullPool

    from tests.test_identity_inventory_helpers import verified_source_sequence_mappings

    probe = create_engine(
        pg_instance["operator_dsn"],
        isolation_level="REPEATABLE READ",
        poolclass=NullPool,
    )
    try:
        with probe.begin() as connection:
            mappings = verified_source_sequence_mappings(
                connection,
                schema_name=pg_instance["schema_name"],
                source_schema_path=Path(__file__).resolve().parents[1]
                / "schema"
                / "tapdb_schema.sql",
            )
    finally:
        probe.dispose()
    mapping_path = (tmp_path / "source-sequence-mappings.json").resolve()
    mapping_path.write_text(json.dumps(mappings), encoding="utf-8")
    control = yaml.safe_load(
        Path(pg_instance["config_path"]).read_text(encoding="utf-8")
    )
    # postgres is the exact, independently connected control DB created by
    # this test's initdb fixture, not a production configuration default.
    control["target"]["database"] = "postgres"
    control_path = (tmp_path / "control.yaml").resolve()
    control_path.write_text(yaml.safe_dump(control), encoding="utf-8")
    control_path.chmod(0o600)
    reviewed = [
        "--sequence-mappings",
        str(mapping_path),
        "--receipts-dir",
        str((tmp_path / "recovery-receipts").resolve()),
    ]
    apply = reviewed + [
        "--establish-writer-fence",
        "--control-config",
        str(control_path),
    ]
    return reviewed, apply


def test_cli_migration_preflight_apply_and_second_run_noop(pg_instance, tmp_path):
    import traceback

    from daylily_tapdb.cli import framework_app as app
    from daylily_tapdb.runtime_catalog_contract import (
        expression_tokens,
        policy_expressions,
    )

    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    with _connection(pg_instance, "migration:sparse-soft-delete-fixture") as connection:
        with connection.session_scope(commit=True) as session:
            factory = InstanceFactory(TemplateManager(), domain_code="Z")
            first = factory.create_instance(
                session,
                "message/webhook/event/1.0/",
                "Sparse identity predecessor",
                create_children=False,
            )
            first_uid = first.uid
            first_euid_seq = first.euid_seq
        with connection.session_scope(commit=True) as session:
            session.execute(text("SELECT nextval('generic_instance_uid_seq')"))
            session.execute(text("SELECT nextval('msg_instance_seq')"))
        with connection.session_scope(commit=True) as session:
            second = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).create_instance(
                session,
                "message/webhook/event/1.0/",
                "Sparse soft-deleted identity successor",
                create_children=False,
            )
            edge_uid = session.execute(
                text(
                    "INSERT INTO generic_instance_lineage "
                    "(name, polymorphic_discriminator, parent_instance_uid, child_instance_uid) "
                    "VALUES ('Sparse lineage', 'generic_instance_lineage', :parent, :child) "
                    "RETURNING uid"
                ),
                {"parent": first_uid, "child": second.uid},
            ).scalar_one()
            second.is_deleted = True
            second_uid = second.uid
            second_euid_seq = second.euid_seq
    assert second_uid == first_uid + 2
    assert second_euid_seq == first_euid_seq + 2

    with engine.begin() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:test-preflight"
        )
        # Reproduce 14.2.9's per-row tenant lookup. A fresh schema already
        # has the optimized predicate and would hide a missing upgrade.
        for table in ("generic_instance", "generic_instance_lineage"):
            connection.exec_driver_sql(
                f"ALTER POLICY {table}_scope_isolation ON {table} USING ("
                "domain_code = (SELECT tapdb_current_domain_code()) AND "
                "issuer_app_code = (SELECT tapdb_current_owner_repo_name()) AND "
                "(tenant_id IS NULL OR tenant_id = ANY(tapdb_allowed_tenant_ids())))"
            )
        # The released pre-15 schema has the audit history and no derived
        # endpoint columns. Keep the original revision intact through DDL.
        for table in ("audit_log", "tapdb_history_baseline"):
            connection.exec_driver_sql(
                f"ALTER TABLE {table} DROP COLUMN lineage_parent_uid, "
                "DROP COLUMN lineage_child_uid"
            )
        edge_before = connection.execute(
            text(
                "SELECT json_addl FROM audit_log WHERE rel_table_name='generic_instance_lineage' "
                "AND rel_table_uid_fk=:edge_uid"
            ),
            {"edge_uid": edge_uid},
        ).scalar_one()
        before = connection.execute(
            text(
                "SELECT uid, euid, euid_prefix, euid_seq, machine_uuid, "
                "identity_key, template_uid, created_dt FROM generic_instance "
                "ORDER BY uid"
            )
        ).all()
        sparse_before = connection.execute(
            text(
                "SELECT uid, euid, euid_prefix, euid_seq, machine_uuid, "
                "identity_key, tenant_id, domain_code, issuer_app_code, "
                "template_uid, is_deleted, created_dt, modified_dt "
                "FROM generic_instance WHERE uid IN (:first_uid, :second_uid) "
                "ORDER BY uid"
            ),
            {"first_uid": first_uid, "second_uid": second_uid},
        ).all()
        connection.execute(
            text(
                "DELETE FROM _tapdb_migrations WHERE filename IN "
                "('20260902_010000_natural_identity_and_owner_uniqueness.sql', "
                "'20260902_010100_legacy_outbox_message_conversion.sql', "
                "'20261213_150000_versioned_meridian_issuance.sql')"
            )
        )

    preflight_path = (tmp_path / "preflight.json").resolve()
    result_path = (tmp_path / "result.json").resolve()
    reviewed_options, apply_options = _migration_cli_evidence(pg_instance, tmp_path)
    engine.dispose()
    dry = runner.invoke(
        app,
        [
            "--config",
            str(pg_instance["config_path"]),
            "db",
            "schema",
            "migrate",
            "--dry-run",
            "--receipt",
            str(preflight_path),
            *reviewed_options,
        ],
    )
    assert dry.exit_code == 0, dry.output
    preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
    assert len(preflight["pending_migrations"]) == 3
    assert preflight["target"]["config_identity"] == str(pg_instance["config_path"])

    applied = runner.invoke(
        app,
        [
            "--config",
            str(pg_instance["config_path"]),
            "db",
            "schema",
            "migrate",
            "--apply",
            "--preflight-receipt",
            str(preflight_path),
            "--receipt",
            str(result_path),
            *apply_options,
        ],
    )
    assert applied.exit_code == 0, applied.output + "".join(
        traceback.format_exception(applied.exception)
    )
    envelope = json.loads(result_path.read_text(encoding="utf-8"))
    assert envelope["recovery_completion"]["status"] == "committed"
    assert envelope["principal_binding_required"] is True
    result = envelope["migration_result"]
    assert result["status"] == "applied"
    assert result["sequence_pre_state"] == result["sequence_post_state"]

    with engine.connect() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:test-postflight"
        )
        edge_after = connection.execute(
            text(
                "SELECT json_addl, lineage_parent_uid, lineage_child_uid "
                "FROM audit_log WHERE rel_table_name='generic_instance_lineage' "
                "AND rel_table_uid_fk=:edge_uid"
            ),
            {"edge_uid": edge_uid},
        ).one()
        assert edge_after == (edge_before, str(first_uid), str(second_uid))
        after = connection.execute(
            text(
                "SELECT uid, euid, euid_prefix, euid_seq, machine_uuid, "
                "identity_key, template_uid, created_dt FROM generic_instance "
                "ORDER BY uid"
            )
        ).all()
        connection.exec_driver_sql("SET LOCAL search_path TO pg_catalog")
        expected = policy_expressions(pg_instance["schema_name"])
        for table in ("generic_instance", "generic_instance_lineage"):
            actual = connection.execute(
                text(
                    "SELECT qual, with_check FROM pg_policies "
                    "WHERE schemaname=:schema AND tablename=:table AND policyname=:name"
                ),
                {
                    "schema": pg_instance["schema_name"],
                    "table": table,
                    "name": f"{table}_scope_isolation",
                },
            ).one()
            assert tuple(map(expression_tokens, actual)) == tuple(
                map(expression_tokens, expected[table])
            )
    assert after == before
    with engine.begin() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:sparse-proof"
        )
        sparse_after = connection.execute(
            text(
                "SELECT uid, euid, euid_prefix, euid_seq, machine_uuid, "
                "identity_key, tenant_id, domain_code, issuer_app_code, "
                "template_uid, is_deleted, created_dt, modified_dt "
                "FROM generic_instance WHERE uid IN (:first_uid, :second_uid) "
                "ORDER BY uid"
            ),
            {"first_uid": first_uid, "second_uid": second_uid},
        ).all()
    assert sparse_after == sparse_before
    assert [row.is_deleted for row in sparse_after] == [False, True]

    noop_preflight = (tmp_path / "noop-preflight.json").resolve()
    noop_result = (tmp_path / "noop-result.json").resolve()
    engine.dispose()
    assert (
        runner.invoke(
            app,
            [
                "--config",
                str(pg_instance["config_path"]),
                "db",
                "schema",
                "migrate",
                "--dry-run",
                "--receipt",
                str(noop_preflight),
                *reviewed_options,
            ],
        ).exit_code
        == 0
    )
    replay = runner.invoke(
        app,
        [
            "--config",
            str(pg_instance["config_path"]),
            "db",
            "schema",
            "migrate",
            "--apply",
            "--preflight-receipt",
            str(noop_preflight),
            "--receipt",
            str(noop_result),
            *apply_options,
        ],
    )
    assert replay.exit_code == 0, replay.output
    assert (
        json.loads(noop_result.read_text(encoding="utf-8"))["migration_result"][
            "status"
        ]
        == "no-op"
    )


def test_migration_receipt_cannot_replay_under_different_config_identity(
    pg_instance, tmp_path
):
    migrations_dir = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    receipts = tmp_path / "recovery-receipts"
    target = _migration_target(pg_instance)
    changed_target = {
        **target,
        "config_identity": str((tmp_path / "different-config.yaml").resolve()),
    }
    engine = _migration_test_engine(pg_instance["operator_dsn"])
    with engine.connect() as connection:
        transaction = connection.begin()
        preflight = _build_test_migration_preflight(
            connection,
            migrations_dir=migrations_dir,
            target=target,
            receipts_dir=receipts,
        )
        assert preflight["target"]["config_identity"] == target["config_identity"]
        transaction.rollback()
    with pytest.raises(
        migration_identity.MigrationReceiptMismatchError,
        match="live target no longer matches",
    ):
        _apply_test_migration(
            engine,
            migrations_dir=migrations_dir,
            preflight=preflight,
            target=changed_target,
            receipts_dir=receipts,
        )
    engine.dispose()


@pytest.mark.usefixtures("attributed_write")
def test_legacy_outbox_conversion_preserves_event_identity_and_mapping(
    pg_instance, tmp_path
):
    from daylily_tapdb.cli import framework_app as app

    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    event_id = uuid.uuid4()
    payload = {"run": "<persisted-euid>", "state": "ready"}
    delivered_dt = datetime(2026, 8, 31, 12, 34, 56, tzinfo=UTC)
    with _connection(pg_instance, "migration:mixed-outbox-fixture") as connection:
        with connection.session_scope(commit=True) as session:
            existing_message = InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).create_instance(
                session,
                "message/webhook/event/1.0/",
                "Existing canonical outbox message",
                create_children=False,
            )
            existing_message_uid = existing_message.uid
    with engine.begin() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:legacy-fixture"
        )
        _install_legacy_outbox_fields(connection)
        existing_outbox_id = connection.execute(
            text(
                "INSERT INTO outbox_event ("
                "message_uid, tenant_id, domain_code, issuer_app_code, "
                "destination, dedupe_key, status, attempt_count, next_attempt_at, "
                "created_dt"
                ") VALUES ("
                ":message_uid, NULL, 'Z', 'daylily-tapdb', "
                "'svc://canonical', :dedupe_key, 'pending', 2, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
                ") RETURNING id"
            ),
            {
                "message_uid": existing_message_uid,
                "dedupe_key": f"canonical-{event_id}",
            },
        ).scalar_one()
        existing_before = (
            connection.execute(
                text("SELECT * FROM outbox_event WHERE id = :id"),
                {"id": existing_outbox_id},
            )
            .mappings()
            .one()
        )
        old_outbox_id = connection.execute(
            text(
                "INSERT INTO outbox_event ("
                "message_uid, event_id, tenant_id, domain_code, issuer_app_code, "
                "event_type, aggregate_euid, payload, destination, dedupe_key, "
                "status, attempt_count, next_attempt_at, created_dt, delivered_dt"
                ") VALUES ("
                "NULL, :event_id, NULL, 'Z', 'daylily-tapdb', "
                "'run.ready', '<persisted-euid>', CAST(:payload AS JSONB), "
                "'svc://consumer', :dedupe_key, 'pending', 0, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, :delivered_dt"
                ") RETURNING id"
            ),
            {
                "event_id": event_id,
                "payload": json.dumps(payload),
                "dedupe_key": f"legacy-{event_id}",
                "delivered_dt": delivered_dt,
            },
        ).scalar_one()
        before = (
            connection.execute(
                text("SELECT * FROM outbox_event WHERE id = :id"),
                {"id": old_outbox_id},
            )
            .mappings()
            .one()
        )
        connection.execute(
            text(
                "DELETE FROM _tapdb_migrations WHERE filename = "
                "'20260902_010100_legacy_outbox_message_conversion.sql'"
            )
        )

    preflight_path = (tmp_path / "legacy-preflight.json").resolve()
    result_path = (tmp_path / "legacy-result.json").resolve()
    reviewed_options, apply_options = _migration_cli_evidence(pg_instance, tmp_path)
    engine.dispose()
    dry = runner.invoke(
        app,
        [
            "--config",
            str(pg_instance["config_path"]),
            "db",
            "schema",
            "migrate",
            "--dry-run",
            "--receipt",
            str(preflight_path),
            *reviewed_options,
        ],
    )
    assert dry.exit_code == 0, dry.output
    applied = runner.invoke(
        app,
        [
            "--config",
            str(pg_instance["config_path"]),
            "db",
            "schema",
            "migrate",
            "--apply",
            "--preflight-receipt",
            str(preflight_path),
            "--receipt",
            str(result_path),
            *apply_options,
        ],
    )
    assert applied.exit_code == 0, applied.output
    result = json.loads(result_path.read_text(encoding="utf-8"))["migration_result"]
    sequence_pre = {row["name"]: row for row in result["sequence_pre_state"]}
    sequence_post = {row["name"]: row for row in result["sequence_post_state"]}
    assert {
        name for name in sequence_pre if sequence_pre[name] != sequence_post[name]
    } == {"generic_instance_uid_seq", "msg_instance_seq"}, sorted(sequence_pre)

    with engine.connect() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:legacy-proof"
        )
        after = (
            connection.execute(
                text("SELECT * FROM outbox_event WHERE id = :id"),
                {"id": old_outbox_id},
            )
            .mappings()
            .one()
        )
        mapping = (
            connection.execute(
                text(
                    "SELECT * FROM tapdb_legacy_outbox_mapping "
                    "WHERE old_outbox_id = :id"
                ),
                {"id": old_outbox_id},
            )
            .mappings()
            .one()
        )
        message = (
            connection.execute(
                text(
                    "SELECT uid, euid, euid_seq, machine_uuid, tenant_id, "
                    "domain_code, issuer_app_code, json_addl, created_dt "
                    "FROM generic_instance WHERE uid = :uid"
                ),
                {"uid": mapping["message_uid"]},
            )
            .mappings()
            .one()
        )
        existing_after = (
            connection.execute(
                text("SELECT * FROM outbox_event WHERE id = :id"),
                {"id": existing_outbox_id},
            )
            .mappings()
            .one()
        )

    for column in (
        "id",
        "event_id",
        "tenant_id",
        "domain_code",
        "issuer_app_code",
        "event_type",
        "aggregate_euid",
        "payload",
        "destination",
        "dedupe_key",
        "status",
        "attempt_count",
        "next_attempt_at",
        "last_error",
        "created_dt",
        "delivered_dt",
    ):
        assert after[column] == before[column]
    assert mapping["old_event_id"] == event_id
    assert mapping["message_uid"] == after["message_uid"] == message["uid"]
    assert mapping["message_euid"] == message["euid"]
    assert mapping["message_euid_seq"] == message["euid_seq"]
    assert len(mapping["source_sha256"]) == 64
    assert mapping["mapped_dt"] == before["created_dt"]
    assert existing_after == existing_before
    assert existing_after["message_uid"] == existing_message_uid
    assert message["machine_uuid"] == event_id
    assert message["json_addl"]["payload"] == payload
    assert (
        datetime.fromisoformat(message["json_addl"]["metadata"]["delivered_dt"])
        == delivered_dt
    )


@pytest.mark.usefixtures("attributed_write")
def test_legacy_outbox_conversion_uses_exact_client_owner_core_template(
    pg_instance,
    tmp_path,
):
    receipts = tmp_path / "recovery-receipts"
    owner = f"client-{uuid.uuid4().hex[:10]}"
    event_id = uuid.uuid4()
    migrations_dir = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    target = _migration_target(pg_instance)
    engine = _migration_test_engine(pg_instance["operator_dsn"])
    with engine.begin() as connection:
        _set_operator_context(
            connection,
            pg_instance["schema_name"],
            "migration:client-owner-fixture",
        )
        _install_legacy_outbox_fields(connection)
        old_outbox_id = connection.execute(
            text(
                "INSERT INTO outbox_event ("
                "message_uid, event_id, tenant_id, domain_code, issuer_app_code, "
                "event_type, aggregate_euid, payload, destination, dedupe_key, "
                "status, attempt_count, next_attempt_at, created_dt"
                ") VALUES ("
                "NULL, :event_id, NULL, 'Z', :owner, 'client.event', "
                "'<persisted-euid>', '{\"client\": true}'::jsonb, "
                "'svc://client-owner', :dedupe_key, 'pending', 0, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
                ") RETURNING id"
            ),
            {
                "event_id": event_id,
                "owner": owner,
                "dedupe_key": f"client-owner-{event_id}",
            },
        ).scalar_one()
        connection.execute(
            text(
                "DELETE FROM _tapdb_migrations WHERE filename = "
                "'20260902_010100_legacy_outbox_message_conversion.sql'"
            )
        )

    with engine.connect() as connection:
        transaction = connection.begin()
        missing_template_preflight = _build_test_migration_preflight(
            connection,
            migrations_dir=migrations_dir,
            target=target,
            receipts_dir=receipts,
        )
        transaction.rollback()

    with pytest.raises(
        Exception, match="requires exactly one active .* owner .* found 0"
    ) as failed:
        _apply_test_migration(
            engine,
            migrations_dir=migrations_dir,
            preflight=missing_template_preflight,
            target=target,
            receipts_dir=receipts,
        )
    after_failed_conversion = failed.value.rollback_snapshot

    assert after_failed_conversion["tables"] == missing_template_preflight["tables"]
    assert (
        after_failed_conversion["sequences"] == missing_template_preflight["sequences"]
    )

    with engine.begin() as connection:
        _set_operator_context(
            connection,
            pg_instance["schema_name"],
            "migration:client-owner-template",
        )
        client_template_uid = _seed_owner_message_template(connection, owner=owner)

    with engine.connect() as connection:
        transaction = connection.begin()
        preflight = _build_test_migration_preflight(
            connection,
            migrations_dir=migrations_dir,
            target=target,
            receipts_dir=receipts,
        )
        transaction.rollback()
    result = _apply_test_migration(
        engine,
        migrations_dir=migrations_dir,
        preflight=preflight,
        target=target,
        receipts_dir=receipts,
    )

    with engine.begin() as connection:
        _set_operator_context(
            connection,
            pg_instance["schema_name"],
            "migration:client-owner-proof",
        )
        message = connection.execute(
            text(
                "SELECT gi.uid, gi.template_uid, gi.domain_code, gi.issuer_app_code, "
                "gi.machine_uuid, oe.message_uid "
                "FROM outbox_event oe JOIN generic_instance gi "
                "ON gi.uid = oe.message_uid WHERE oe.id = :id"
            ),
            {"id": old_outbox_id},
        ).one()
        mapping = connection.execute(
            text(
                "SELECT message_uid FROM tapdb_legacy_outbox_mapping "
                "WHERE old_outbox_id = :id"
            ),
            {"id": old_outbox_id},
        ).one()

    assert result.receipt["status"] == "applied"
    assert message.template_uid == client_template_uid
    assert message.domain_code == "Z"
    assert message.issuer_app_code == owner
    assert message.machine_uuid == event_id
    assert mapping.message_uid == message.message_uid == message.uid


def test_preflight_refuses_euid_generator_behind_assigned_identity(pg_instance):
    with _connection(pg_instance, "migration:behind-sequence") as connection:
        with connection.session_scope(commit=True) as session:
            InstanceFactory(TemplateManager(), domain_code="Z").create_instance(
                session,
                "message/webhook/event/1.0/",
                "Persisted allocation",
                create_children=False,
            )
    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    migrations_dir = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    target = _migration_target(pg_instance)
    with engine.begin() as connection:
        _set_operator_context(
            connection,
            pg_instance["schema_name"],
            "migration:behind-sequence-fixture",
        )
        old_state = connection.execute(
            text("SELECT last_value, is_called FROM msg_instance_seq")
        ).one()
        assigned_max = connection.execute(
            text("SELECT max(euid_seq) FROM generic_instance WHERE euid_prefix = 'MSG'")
        ).scalar_one()
        assert assigned_max is not None
        connection.execute(
            text("SELECT setval('msg_instance_seq', :value, false)"),
            {"value": int(assigned_max)},
        )
        try:
            with pytest.raises(
                migration_identity.MigrationPreflightError,
                match="generators are behind assigned identities",
            ):
                _build_test_migration_preflight(
                    connection, migrations_dir=migrations_dir, target=target
                )
        finally:
            connection.execute(
                text("SELECT setval('msg_instance_seq', :value, :is_called)"),
                {"value": int(old_state[0]), "is_called": bool(old_state[1])},
            )


@pytest.mark.usefixtures("attributed_write")
def test_restored_backup_migrates_to_identical_identity_and_sequence_evidence(
    pg_instance, tmp_path
):
    pg_dump = shutil.which("pg_dump")
    pg_restore = shutil.which("pg_restore")
    assert pg_dump is not None
    assert pg_restore is not None
    schema_name = pg_instance["schema_name"]
    migrations_dir = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    source_target = _migration_target(pg_instance)
    source_engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": "-c TimeZone=America/Los_Angeles"},
    )
    operator_user = str(pg_instance["operator_user"])

    with source_engine.begin() as connection:
        _set_operator_context(connection, schema_name, "migration:restore-fixture")
        connection.execute(text("SELECT setval('msg_instance_seq', 1000, true)"))
        deterministic_event_id = uuid.UUID("ba930d7a-3974-4b4d-a81f-26a8bd13f663")
        deterministic_created_dt = datetime(2026, 8, 30, 9, 8, 7, tzinfo=UTC)
        _install_legacy_outbox_fields(connection)
        connection.execute(
            text(
                "INSERT INTO outbox_event ("
                "message_uid, event_id, tenant_id, domain_code, issuer_app_code, "
                "event_type, aggregate_euid, payload, destination, dedupe_key, "
                "status, attempt_count, next_attempt_at, created_dt, delivered_dt"
                ") VALUES ("
                "NULL, :event_id, NULL, 'Z', 'daylily-tapdb', "
                "'restore.fixture', '<persisted-euid>', '{\"stable\": true}'::jsonb, "
                "'svc://restore', :dedupe_key, 'pending', 3, "
                ":created_dt, :created_dt, :created_dt"
                ")"
            ),
            {
                "event_id": deterministic_event_id,
                "dedupe_key": f"restore-{deterministic_event_id}",
                "created_dt": deterministic_created_dt,
            },
        )
        connection.execute(
            text(
                "DELETE FROM _tapdb_migrations WHERE filename IN "
                "('20260902_010000_natural_identity_and_owner_uniqueness.sql', "
                "'20260902_010100_legacy_outbox_message_conversion.sql')"
            )
        )

    dump_path = tmp_path / "historical.dump"
    subprocess.run(
        [
            pg_dump,
            "-h",
            "localhost",
            "-p",
            str(pg_instance["port"]),
            "-U",
            operator_user,
            "-d",
            pg_instance["database"],
            "--schema",
            schema_name,
            "--format",
            "custom",
            "--file",
            str(dump_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    restored_database = f"tapdb_restore_{uuid.uuid4().hex[:12]}"
    admin_url = (
        f"postgresql://{pg_instance['operator_user']}:@localhost:"
        f"{pg_instance['port']}/postgres"
    )
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{restored_database}"'))
    subprocess.run(
        [
            pg_restore,
            "-h",
            "localhost",
            "-p",
            str(pg_instance["port"]),
            "-U",
            pg_instance["operator_user"],
            "-d",
            restored_database,
            "--no-owner",
            str(dump_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    restored_url = (
        f"postgresql://{pg_instance['operator_user']}:@localhost:"
        f"{pg_instance['port']}/{restored_database}"
    )
    restored_target = dict(source_target, database=restored_database)
    source_result = None
    restored_result = None
    for engine, target in (
        (source_engine, source_target),
        (
            _migration_test_engine(
                restored_url,
                connect_args={"options": "-c TimeZone=Asia/Tokyo"},
            ),
            restored_target,
        ),
    ):
        receipts = tmp_path / target["database"] / "recovery-receipts"
        with engine.connect() as connection:
            transaction = connection.begin()
            preflight = _build_test_migration_preflight(
                connection,
                migrations_dir=migrations_dir,
                target=target,
                receipts_dir=receipts,
            )
            transaction.rollback()
        result = _apply_test_migration(
            engine,
            migrations_dir=migrations_dir,
            preflight=preflight,
            target=target,
            receipts_dir=receipts,
        )
        if target is source_target:
            source_result = result.receipt["postflight"]
        else:
            restored_result = result.receipt["postflight"]

    assert source_result is not None
    assert restored_result is not None
    assert {
        name: table
        for name, table in restored_result["tables"].items()
        if name != "_tapdb_migrations"
    } == {
        name: table
        for name, table in source_result["tables"].items()
        if name != "_tapdb_migrations"
    }
    assert restored_result["applied_migrations"] == source_result["applied_migrations"]
    assert restored_result["sequences"] == source_result["sequences"]
    mapping_rows = source_result["tables"]["tapdb_legacy_outbox_mapping"]["rows"]
    deterministic_mapping = next(
        row
        for row in mapping_rows
        if row["identity"]["old_event_id"] == str(deterministic_event_id)
    )
    assert deterministic_mapping["identity"]["mapped_dt"] == (
        deterministic_created_dt.isoformat()
    )
    assert len(deterministic_mapping["identity"]["source_sha256"]) == 64


_PRE_ADOPTION_TAIL = [
    "20260911_164426_runtime_tenant_allowlist.sql",
    "20260911_171000_allowlisted_lineage_scope.sql",
    "20260911_210000_versioned_xrf_scope.sql",
    "20260913_082300_runtime_identity_authorization.sql",
    "20260918_070400_system_user_authorization_contract.sql",
    "20260926_220000_reviewed_scope_correction.sql",
]


@pytest.mark.parametrize(
    "historical_change", [None, "audit_attribution", "template_validator"]
)
def test_released_9_1_0_schema_migrates_populated_rows_without_identity_change(
    pg_instance,
    tmp_path,
    historical_change,
):
    repository = Path(__file__).resolve().parents[1]
    release_commit = subprocess.run(
        ["git", "rev-parse", "9.1.0^{commit}"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert release_commit == "9a60412a1292902126fe34929162c45486e109f5"
    released_schema = subprocess.run(
        ["git", "show", "9.1.0:schema/tapdb_schema.sql"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "identity_key" not in released_schema
    assert "CREATE TABLE IF NOT EXISTS _tapdb_migrations" in released_schema
    source_path = tmp_path / "released-9.1.0-schema.sql"
    source_path.write_text(released_schema, encoding="utf-8")
    receipts = tmp_path / "recovery-receipts"

    historical_schema = f"tapdb_historical_{uuid.uuid4().hex[:12]}"
    migrations_dir = repository / "schema" / "migrations"
    target = {
        **_migration_target(pg_instance),
        "schema_name": historical_schema,
    }
    engine = _migration_test_engine(pg_instance["operator_dsn"])
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{historical_schema}"')
            connection.execute(
                text("SELECT set_config('search_path', :schema, true)"),
                {"schema": historical_schema},
            )
            connection.exec_driver_sql(released_schema.replace("%", "%%"))
            _set_operator_context(
                connection, historical_schema, "migration:released-9.1-fixture"
            )
            connection.exec_driver_sql(
                "CREATE SEQUENCE tpx_instance_seq CACHE 1; "
                "CREATE SEQUENCE edg_instance_seq CACHE 1; "
                "CREATE SEQUENCE adt_instance_seq CACHE 1"
            )
            connection.execute(
                text(
                    "INSERT INTO tapdb_identity_prefix_config "
                    "(entity, domain_code, issuer_app_code, prefix) VALUES "
                    "('generic_template', 'Z', 'daylily-tapdb', 'TPX'), "
                    "('generic_instance_lineage', 'Z', 'daylily-tapdb', 'EDG'), "
                    "('audit_log', 'Z', 'daylily-tapdb', 'ADT')"
                )
            )
            template_uid = connection.execute(
                text(
                    "INSERT INTO generic_template ("
                    "name, polymorphic_discriminator, category, type, subtype, "
                    "version, instance_prefix, json_addl, validator_ref, bstatus, "
                    "is_singleton, is_deleted"
                    ") VALUES ("
                    "'Released 9.1 message', 'generic_template', 'message', "
                    "'webhook', 'event', '1.0', 'MSG', '{}'::jsonb, "
                    ":validator_ref, 'active', false, false"
                    ") RETURNING uid"
                ),
                {
                    "validator_ref": ""
                    if historical_change == "template_validator"
                    else "UNIVERSAL_PASS@1"
                },
            ).scalar_one()
            first_uid = connection.execute(
                text(
                    "INSERT INTO generic_instance ("
                    "name, polymorphic_discriminator, category, type, subtype, "
                    "version, template_uid, json_addl, bstatus, is_singleton, "
                    "is_deleted"
                    ") VALUES ("
                    "'Released 9.1 active row', 'generic_instance', 'message', "
                    "'webhook', 'event', '1.0', :template_uid, "
                    "'{\"historical\": true}'::jsonb, 'active', false, false"
                    ") RETURNING uid"
                ),
                {"template_uid": template_uid},
            ).scalar_one()
            connection.execute(text("SELECT nextval('generic_instance_uid_seq')"))
            connection.execute(text("SELECT nextval('msg_instance_seq')"))
            second_uid = connection.execute(
                text(
                    "INSERT INTO generic_instance ("
                    "name, polymorphic_discriminator, category, type, subtype, "
                    "version, template_uid, json_addl, bstatus, is_singleton, "
                    "is_deleted"
                    ") VALUES ("
                    "'Released 9.1 soft-deleted row', 'generic_instance', "
                    "'message', 'webhook', 'event', '1.0', :template_uid, "
                    "'{\"historical\": true}'::jsonb, 'active', false, true"
                    ") RETURNING uid"
                ),
                {"template_uid": template_uid},
            ).scalar_one()
            assert second_uid == first_uid + 2
            connection.execute(
                text(
                    "INSERT INTO generic_instance_lineage ("
                    "name, polymorphic_discriminator, parent_instance_uid, "
                    "child_instance_uid, relationship_type"
                    ") VALUES ("
                    "'Released 9.1 edge', 'generic_instance_lineage', :parent, "
                    ":child, 'historical-proof'"
                    ")"
                ),
                {"parent": first_uid, "child": second_uid},
            )
            connection.execute(
                text(
                    "INSERT INTO outbox_event ("
                    "message_uid, domain_code, issuer_app_code, destination, "
                    "dedupe_key, status"
                    ") VALUES ("
                    ":message_uid, 'Z', 'daylily-tapdb', 'svc://released-9.1', "
                    "'released-9.1-proof', 'pending'"
                    ")"
                ),
                {"message_uid": first_uid},
            )
            # Before the native history epoch these columns could be blank.
            # Exercise both approved transformations on the original schema.
            expected_change = {}
            if historical_change == "audit_attribution":
                audit_uid = connection.execute(
                    text(
                        "UPDATE audit_log SET changed_by = '' "
                        "WHERE uid = (SELECT min(uid) FROM audit_log) RETURNING uid"
                    )
                ).scalar_one()
                expected_change[("audit_log", audit_uid, "changed_by")] = (
                    "migration:pre-9.2-unattributed"
                )
            validator_asset = "20260612_154200_add_template_validator_ref.sql"
            if historical_change == "template_validator":
                expected_change[("generic_template", template_uid, "validator_ref")] = (
                    "UNIVERSAL_PASS@1"
                )
            prior_migrations = [
                path.name
                for path in sorted(migrations_dir.glob("*.sql"))
                if path.name < "20260902_010000"
                and not (
                    historical_change == "template_validator"
                    and path.name == validator_asset
                )
            ]
            connection.execute(
                text(
                    "INSERT INTO _tapdb_migrations (filename) "
                    "SELECT value FROM jsonb_array_elements_text(CAST(:names AS jsonb))"
                ),
                {"names": json.dumps(prior_migrations)},
            )

        with engine.connect() as connection:
            transaction = connection.begin()
            preflight = _build_test_migration_preflight(
                connection,
                migrations_dir=migrations_dir,
                target=target,
                receipts_dir=receipts,
                source_schema_path=source_path,
            )
            transaction.rollback()
        result = _apply_test_migration(
            engine,
            migrations_dir=migrations_dir,
            preflight=preflight,
            target=target,
            receipts_dir=receipts,
        )

        postflight = result.receipt["postflight"]
        assert preflight["integrity_adoption_required"]
        assert result.receipt["applied_migrations"] == [
            *([validator_asset] if historical_change == "template_validator" else []),
            "20260902_010000_natural_identity_and_owner_uniqueness.sql",
            "20260902_010100_legacy_outbox_message_conversion.sql",
            "20260902_020000_force_rls_and_audit_attribution.sql",
            "20260903_031820_runtime_ddl_guard.sql",
            "20260904_061819_tenant_scoped_natural_identity.sql",
            "20260910_203200_aurora_operator_principals.sql",
            "20260910_220000_sequence_prefix_bindings.sql",
            "20260910_233000_pin_managed_allocator_resolution.sql",
            *_PRE_ADOPTION_TAIL,
        ]
        _assert_only_catalog_prefix_evidence_added(result.receipt)
        for table_name in (
            "generic_template",
            "generic_instance",
            "generic_instance_lineage",
            "audit_log",
            "outbox_event",
            "tapdb_identity_prefix_config",
        ):
            historical_rows = {
                tuple(row["key"]): row
                for row in preflight["tables"][table_name]["rows"]
            }
            migrated_rows = {
                tuple(row["key"]): row
                for row in postflight["tables"][table_name]["rows"]
            }
            assert migrated_rows.keys() == historical_rows.keys()
            for key, historical_row in historical_rows.items():
                for column, historical_hash in historical_row["column_sha256"].items():
                    transition = (
                        table_name,
                        historical_row["identity"].get("uid"),
                        column,
                    )
                    if transition in expected_change:
                        assert historical_hash == migration_identity._sha256("")
                        assert migrated_rows[key]["column_sha256"][
                            column
                        ] == migration_identity._sha256(expected_change.pop(transition))
                    else:
                        assert (
                            migrated_rows[key]["column_sha256"][column]
                            == historical_hash
                        )
        assert not expected_change
        instances = postflight["tables"]["generic_instance"]
        assert instances["active_count"] == 1
        assert instances["soft_deleted_count"] == 1
        assert all(
            row["column_sha256"]["identity_key"] == migration_identity._sha256(None)
            for row in instances["rows"]
        )
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f'DROP SCHEMA IF EXISTS "{historical_schema}" CASCADE'
            )
        engine.dispose()


def test_released_9_2_2_migrates_to_tenant_identity_without_mutating_rows(
    pg_instance,
    tmp_path,
):
    repository = Path(__file__).resolve().parents[1]
    release_commit = subprocess.run(
        ["git", "rev-parse", "9.2.2^{commit}"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert release_commit == "be0e4b063f78f63f43d21c37070ac61a8450c619"
    released_schema = subprocess.run(
        ["git", "show", "9.2.2:schema/tapdb_schema.sql"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "idx_generic_instance_natural_identity_tenant" not in released_schema
    assert "ck_generic_instance_identity_key_global" in released_schema
    source_path = tmp_path / "released-9.2.2-schema.sql"
    source_path.write_text(released_schema, encoding="utf-8")
    receipts = tmp_path / "recovery-receipts"

    historical_schema = f"tapdb_historical_{uuid.uuid4().hex[:12]}"
    filename = "20260904_061819_tenant_scoped_natural_identity.sql"
    migrations_dir = repository / "schema" / "migrations"
    target = {**_migration_target(pg_instance), "schema_name": historical_schema}
    engine = _migration_test_engine(pg_instance["operator_dsn"])
    template_uid = 0
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{historical_schema}"')
            connection.execute(
                text("SELECT set_config('search_path', :schema, true)"),
                {"schema": historical_schema},
            )
            connection.exec_driver_sql(released_schema.replace("%", "%%"))
            _set_operator_context(
                connection, historical_schema, "migration:released-9.2.2-fixture"
            )
            connection.exec_driver_sql(
                "CREATE SEQUENCE IF NOT EXISTS tpx_instance_seq CACHE 1; "
                "CREATE SEQUENCE IF NOT EXISTS msg_instance_seq CACHE 1; "
                "CREATE SEQUENCE IF NOT EXISTS adt_instance_seq CACHE 1"
            )
            connection.execute(
                text(
                    "INSERT INTO tapdb_identity_prefix_config "
                    "(entity, domain_code, issuer_app_code, prefix) VALUES "
                    "('generic_template', 'Z', 'daylily-tapdb', 'TPX'), "
                    "('audit_log', 'Z', 'daylily-tapdb', 'ADT')"
                )
            )
            template_uid = int(
                connection.execute(
                    text(
                        "INSERT INTO generic_template ("
                        "name, polymorphic_discriminator, category, type, subtype, "
                        "version, instance_prefix, instance_polymorphic_identity, "
                        "json_addl, validator_ref, bstatus, is_singleton, is_deleted"
                        ") VALUES ("
                        "'Released 9.2.2 message', 'generic_template', 'message', "
                        "'webhook', 'event', '1.0', 'MSG', 'generic_instance', "
                        "'{}'::jsonb, 'UNIVERSAL_PASS@1', 'active', false, false"
                        ") RETURNING uid"
                    )
                ).scalar_one()
            )
            connection.execute(
                text(
                    "INSERT INTO generic_instance ("
                    "name, polymorphic_discriminator, category, type, subtype, "
                    "version, template_uid, identity_key, json_addl, bstatus, "
                    "is_singleton, is_deleted"
                    ") VALUES ("
                    "'Released global identity', 'generic_instance', 'message', "
                    "'webhook', 'event', '1.0', :template_uid, "
                    "'catalog:released-global', '{}'::jsonb, 'active', false, false"
                    ")"
                ),
                {"template_uid": template_uid},
            )
            prior_migrations = [
                path.name
                for path in sorted(migrations_dir.glob("*.sql"))
                if path.name < filename
            ]
            connection.execute(
                text(
                    "INSERT INTO _tapdb_migrations (filename) "
                    "SELECT value FROM jsonb_array_elements_text(CAST(:names AS jsonb))"
                ),
                {"names": json.dumps(prior_migrations)},
            )

        with engine.connect() as connection:
            transaction = connection.begin()
            preflight = _build_test_migration_preflight(
                connection,
                migrations_dir=migrations_dir,
                target=target,
                receipts_dir=receipts,
                source_schema_path=source_path,
            )
            assert [item["filename"] for item in preflight["pending_migrations"]] == [
                filename,
                "20260910_203200_aurora_operator_principals.sql",
                "20260910_220000_sequence_prefix_bindings.sql",
                "20260910_233000_pin_managed_allocator_resolution.sql",
                *_PRE_ADOPTION_TAIL,
            ]
            pending = preflight["pending_migrations"][0]
            assert pending["allowed_columns"] == []
            assert pending["allowed_new_rows"] == []
            assert pending["allowed_sequences"] == []
            transaction.rollback()
        result = _apply_test_migration(
            engine,
            migrations_dir=migrations_dir,
            preflight=preflight,
            target=target,
            receipts_dir=receipts,
        )

        _assert_only_catalog_prefix_evidence_added(result.receipt)
        for name, table in preflight["tables"].items():
            if name != "_tapdb_migrations":
                assert result.receipt["postflight"]["tables"][name] == table

        with engine.begin() as connection:
            _set_operator_context(
                connection, historical_schema, "migration:released-9.2.2-proof"
            )
            indexes = set(
                connection.execute(
                    text(
                        "SELECT indexname FROM pg_indexes WHERE schemaname = :schema "
                        "AND tablename = 'generic_instance'"
                    ),
                    {"schema": historical_schema},
                ).scalars()
            )
            assert "idx_generic_instance_natural_identity" not in indexes
            assert "idx_generic_instance_natural_identity_global" in indexes
            assert "idx_generic_instance_natural_identity_tenant" in indexes
            assert (
                connection.execute(
                    text(
                        "SELECT count(*) FROM pg_constraint c "
                        "JOIN pg_class t ON t.oid = c.conrelid "
                        "JOIN pg_namespace n ON n.oid = t.relnamespace "
                        "WHERE n.nspname = :schema "
                        "AND c.conname = 'ck_generic_instance_identity_key_global'"
                    ),
                    {"schema": historical_schema},
                ).scalar_one()
                == 0
            )
            lineage_scope_definition = connection.execute(
                text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
                {
                    "signature": (
                        f"{historical_schema}.tapdb_validate_lineage_endpoint_scope()"
                    )
                },
            ).scalar_one()
            assert "child_subtype = 'opaque'" in lineage_scope_definition
            assert "public_global" in lineage_scope_definition

        for tenant in (uuid.uuid4(), uuid.uuid4()):
            with engine.begin() as connection:
                _set_operator_context(
                    connection, historical_schema, "migration:tenant-identity-proof"
                )
                connection.execute(
                    text(
                        "SELECT set_config('session.current_tenant_id', :tenant, true)"
                    ),
                    {"tenant": str(tenant)},
                )
                connection.execute(
                    text(
                        "INSERT INTO generic_instance ("
                        "name, polymorphic_discriminator, category, type, subtype, "
                        "version, template_uid, tenant_id, identity_key, json_addl, "
                        "bstatus, is_singleton, is_deleted"
                        ") VALUES ("
                        "'Tenant identity', 'generic_instance', 'message', 'webhook', "
                        "'event', '1.0', :template_uid, :tenant, "
                        "'catalog:shared-tenant-key', '{}'::jsonb, 'active', false, false"
                        ")"
                    ),
                    {"template_uid": template_uid, "tenant": tenant},
                )

        with engine.connect() as connection:
            transaction = connection.begin()
            replay = _build_test_migration_preflight(
                connection,
                migrations_dir=migrations_dir,
                target=target,
                receipts_dir=receipts,
                source_schema_path=source_path,
            )
            transaction.rollback()
        assert replay["pending_migrations"] == []
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f'DROP SCHEMA IF EXISTS "{historical_schema}" CASCADE'
            )
        engine.dispose()


@pytest.mark.usefixtures("attributed_write")
def test_failed_guarded_migration_rolls_back_rows_and_sequences(pg_instance, tmp_path):
    receipts = tmp_path / "recovery-receipts"
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    legacy_migration = (
        Path(__file__).resolve().parents[1]
        / "schema"
        / "migrations"
        / "20260902_010100_legacy_outbox_message_conversion.sql"
    )
    (migrations / "99999999_999998_legacy.sql").write_text(
        legacy_migration.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (migrations / "99999999_999999_failure.sql").write_text(
        "INSERT INTO tapdb_identity_prefix_config "
        "(entity, domain_code, issuer_app_code, prefix) "
        "VALUES ('failure-fixture', 'Z', 'daylily-tapdb', 'MSG');\n"
        "SELECT 1 / 0;\n",
        encoding="utf-8",
    )
    target = _migration_target(pg_instance)
    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    failed_event_id = uuid.uuid4()
    with engine.begin() as connection:
        _set_operator_context(
            connection,
            pg_instance["schema_name"],
            "migration:rollback-fixture",
        )
        _install_legacy_outbox_fields(connection)
        connection.execute(
            text(
                "INSERT INTO outbox_event ("
                "message_uid, event_id, tenant_id, domain_code, issuer_app_code, "
                "event_type, aggregate_euid, payload, destination, dedupe_key, "
                "status, attempt_count, next_attempt_at, created_dt"
                ") VALUES ("
                "NULL, :event_id, NULL, 'Z', 'daylily-tapdb', "
                "'rollback.fixture', '<persisted-euid>', '{}'::jsonb, "
                "'svc://rollback', :dedupe_key, 'pending', 0, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
                ")"
            ),
            {
                "event_id": failed_event_id,
                "dedupe_key": f"rollback-{failed_event_id}",
            },
        )
    with engine.connect() as connection:
        transaction = connection.begin()
        preflight = _build_test_migration_preflight(
            connection,
            migrations_dir=migrations,
            target=target,
            receipts_dir=receipts,
        )
        transaction.rollback()

    with pytest.raises(Exception, match="division by zero") as failed:
        _apply_test_migration(
            engine,
            migrations_dir=migrations,
            preflight=preflight,
            target=target,
            receipts_dir=receipts,
        )
    after = failed.value.rollback_snapshot

    assert after["tables"] == preflight["tables"]
    assert after["sequences"] == preflight["sequences"]


@pytest.mark.usefixtures("attributed_write")
def test_failure_after_transactional_sequence_restart_rolls_back_exactly(
    pg_instance, tmp_path, monkeypatch
):
    from daylily_tapdb.backup.receipts import (
        read_head,
        read_receipts,
        verify_receipt_chain,
    )

    receipts = tmp_path / "recovery-receipts"
    migrations = tmp_path / "post-advance-migrations"
    migrations.mkdir()
    legacy_migration = (
        Path(__file__).resolve().parents[1]
        / "schema"
        / "migrations"
        / "20260902_010100_legacy_outbox_message_conversion.sql"
    )
    (migrations / "99999999_999997_post_advance_legacy.sql").write_text(
        legacy_migration.read_text(encoding="utf-8"), encoding="utf-8"
    )
    target = _migration_target(pg_instance)
    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    event_id = uuid.uuid4()
    with engine.begin() as connection:
        _set_operator_context(
            connection,
            pg_instance["schema_name"],
            "migration:post-advance-fixture",
        )
        _install_legacy_outbox_fields(connection)
        connection.execute(
            text(
                "INSERT INTO outbox_event ("
                "message_uid, event_id, tenant_id, domain_code, issuer_app_code, "
                "event_type, aggregate_euid, payload, destination, dedupe_key, "
                "status, attempt_count, next_attempt_at, created_dt"
                ") VALUES ("
                "NULL, :event_id, NULL, 'Z', 'daylily-tapdb', "
                "'post-advance.fixture', '<persisted-euid>', '{}'::jsonb, "
                "'svc://post-advance', :dedupe_key, 'pending', 0, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
                ")"
            ),
            {
                "event_id": event_id,
                "dedupe_key": f"post-advance-{event_id}",
            },
        )

    with engine.connect() as connection:
        transaction = connection.begin()
        preflight = _build_test_migration_preflight(
            connection,
            migrations_dir=migrations,
            target=target,
            receipts_dir=receipts,
        )
        transaction.rollback()

    observed = {"advanced": False}
    original_advance = migration_identity._advance_permitted_identity_sequences

    def advance_then_fail(*args, **kwargs):
        original_advance(*args, **kwargs)
        connection = args[0]
        before = {row["name"]: row for row in preflight["sequences"]}
        for name in ("generic_instance_uid_seq", "msg_instance_seq"):
            qualified = f'"{pg_instance["schema_name"]}"."{name}"'
            current = connection.exec_driver_sql(
                f"SELECT last_value, is_called FROM {qualified}"
            ).one()
            assert (int(current[0]), bool(current[1])) != (
                int(before[name]["last_value"]),
                bool(before[name]["is_called"]),
            )
            assert bool(current[1]) is False
        observed["advanced"] = True
        raise RuntimeError("injected failure after sequence restart")

    monkeypatch.setattr(
        migration_identity,
        "_advance_permitted_identity_sequences",
        advance_then_fail,
    )
    with pytest.raises(
        RuntimeError, match="injected failure after sequence restart"
    ) as failed:
        _apply_test_migration(
            engine,
            migrations_dir=migrations,
            preflight=preflight,
            target=target,
            receipts_dir=receipts,
            reconcile_failed_apply=False,
        )
    assert observed["advanced"] is True
    assert failed.value.sequence_result is None
    assert "Unresolved prior allocator intent" in failed.value.retry_refusal
    after = failed.value.rollback_snapshot

    assert after["tables"] == preflight["tables"]
    assert after["sequences"] == preflight["sequences"]
    pending_events = read_receipts(receipts)
    original_intent = next(
        row
        for row in pending_events
        if row.operation == "sequence_advance" and row.detail["phase"] == "intent"
    )
    retry_plan = failed.value.retry_plan
    assert retry_plan["sha256"] != original_intent.detail["plan"]["sha256"]
    retry_next = {item["name"]: item["next_value"] for item in retry_plan["advances"]}
    original_reserved = [
        floor
        for floor in original_intent.detail["floors"]
        if floor["source"] == "sequence_advance_intent"
    ]
    assert original_reserved
    assert all(
        retry_next[floor["name"]] > floor["value"] for floor in original_reserved
    )
    assert not any(
        row.operation == "sequence_advance"
        and row.detail.get("phase")
        in {"committed", "rolled_back", "reconciled_observed"}
        for row in pending_events
    )

    quarantine = _reconcile_lost_migration_result(
        engine, failure=failed.value, receipts_dir=receipts
    )
    reconciled_events = read_receipts(receipts)
    observed_outcome = next(
        row.detail
        for row in reconciled_events
        if row.operation == "sequence_advance"
        and row.detail.get("phase") == "reconciled_observed"
        and row.detail["intent_receipt_id"] == original_intent.receipt_id
    )
    assert observed_outcome["prior_transaction_outcome"] == "unknown"
    assert observed_outcome["observed_inventory"] == after["sequence_inventory"]
    assert observed_outcome["reconciliation_receipt_sha256"] == quarantine["sha256"]
    assert observed_outcome["floors"] == original_intent.detail["floors"]
    assert not any(
        row.operation == "sequence_advance"
        and row.detail.get("phase") in {"committed", "rolled_back"}
        and row.detail.get("intent_receipt_id") == original_intent.receipt_id
        for row in reconciled_events
    )
    assert verify_receipt_chain(reconciled_events, head=read_head(receipts)).ok is True


def test_seed_sequence_alignment_is_exact_noop_and_required_restart_rolls_back(
    pg_instance,
):
    identity_key = f"migration-test:sequence-alignment:{uuid.uuid4()}"
    with _connection(pg_instance, "sequence-alignment-claim") as tapdb_connection:
        with tapdb_connection.session_scope(commit=True) as session:
            InstanceFactory(
                TemplateManager(), domain_code="Z"
            ).claim_instance_by_identity(
                session,
                template_code="message/webhook/event/1.0/",
                identity_key=identity_key,
                name="Sequence alignment fixture",
                scope=IdentityScope.GLOBAL,
                properties={"source": "migration-test"},
            )

    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    with engine.begin() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:sequence-state-capture"
        )
        assigned_max = int(
            connection.execute(
                text(
                    "SELECT max(euid_seq) FROM generic_instance "
                    "WHERE euid_prefix = 'MSG'"
                )
            ).scalar_one()
        )
        original_state = connection.execute(
            text("SELECT last_value, is_called FROM msg_instance_seq")
        ).one()

    try:
        # This representation has exactly the desired next issuance. Alignment
        # must preserve both stored fields, not merely the effective next value.
        with engine.begin() as connection:
            connection.execute(
                text("SELECT setval('msg_instance_seq', :value, true)"),
                {"value": assigned_max},
            )
        with engine.begin() as connection:
            _set_operator_context(
                connection, pg_instance["schema_name"], "migration:sequence-noop"
            )
            before = connection.execute(
                text("SELECT last_value, is_called FROM msg_instance_seq")
            ).one()
            with Session(bind=connection) as session:
                ensure_instance_prefix_sequence(session, "MSG")
            after = connection.execute(
                text("SELECT last_value, is_called FROM msg_instance_seq")
            ).one()
            assert tuple(after) == tuple(before) == (assigned_max, True)

        # Ordinary seeding must not repair a behind generator with only table
        # locks. Repair belongs to the explicitly fenced receipt-bound API.
        with engine.begin() as connection:
            connection.execute(
                text("SELECT setval('msg_instance_seq', :value, false)"),
                {"value": assigned_max},
            )
        behind_state = (assigned_max, False)
        with engine.connect() as connection:
            transaction = connection.begin()
            _set_operator_context(
                connection, pg_instance["schema_name"], "migration:sequence-rollback"
            )
            with Session(bind=connection) as session:
                from daylily_tapdb.sequences import SequenceProtectionError

                with pytest.raises(SequenceProtectionError, match="receipt"):
                    ensure_instance_prefix_sequence(session, "MSG")
            transaction.rollback()
        with engine.begin() as connection:
            restored = connection.execute(
                text("SELECT last_value, is_called FROM msg_instance_seq")
            ).one()
            assert tuple(restored) == behind_state
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("SELECT setval('msg_instance_seq', :value, :called)"),
                {"value": int(original_state[0]), "called": bool(original_state[1])},
            )


def test_prefix_registry_reapply_is_byte_stable_and_mismatch_fails_closed(pg_instance):
    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )

    def rows(connection) -> list[str]:
        return list(
            connection.execute(
                text(
                    "SELECT row_to_json(config)::text "
                    "FROM tapdb_identity_prefix_config AS config "
                    "ORDER BY entity, domain_code, issuer_app_code"
                )
            ).scalars()
        )

    with engine.begin() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:prefix-before"
        )
        before = rows(connection)
        sequence_before = tuple(
            connection.execute(
                text("SELECT last_value, is_called FROM tpx_instance_seq")
            ).one()
        )
    db_mod._sync_identity_prefix_config(
        db_mod._get_db_config(db_mod.Environment.target)
    )
    db_mod._ensure_instance_prefix_sequence(db_mod.Environment.target, "TPX")
    with engine.begin() as connection:
        _set_operator_context(
            connection, pg_instance["schema_name"], "migration:prefix-after"
        )
        assert rows(connection) == before
        assert (
            tuple(
                connection.execute(
                    text("SELECT last_value, is_called FROM tpx_instance_seq")
                ).one()
            )
            == sequence_before
        )
        original = connection.execute(
            text(
                "SELECT prefix, updated_dt "
                "FROM tapdb_identity_prefix_config "
                "WHERE entity = 'generic_template' AND domain_code = 'Z' "
                "AND issuer_app_code = 'daylily-tapdb'"
            )
        ).one()
        connection.execute(
            text(
                "UPDATE tapdb_identity_prefix_config SET prefix = 'ZZ' "
                "WHERE entity = 'generic_template' AND domain_code = 'Z' "
                "AND issuer_app_code = 'daylily-tapdb'"
            )
        )

    try:
        with engine.begin() as connection:
            _set_operator_context(
                connection,
                pg_instance["schema_name"],
                "migration:prefix-mismatch-before",
            )
            mismatch_before = rows(connection)
        with pytest.raises(RuntimeError, match="conflicts with the required registry"):
            db_mod._sync_identity_prefix_config(
                db_mod._get_db_config(db_mod.Environment.target)
            )
        with engine.begin() as connection:
            _set_operator_context(
                connection,
                pg_instance["schema_name"],
                "migration:prefix-mismatch-after",
            )
            assert rows(connection) == mismatch_before
    finally:
        with engine.begin() as connection:
            _set_operator_context(
                connection, pg_instance["schema_name"], "migration:prefix-restore"
            )
            connection.execute(
                text(
                    "UPDATE tapdb_identity_prefix_config "
                    "SET prefix = :prefix, updated_dt = :updated "
                    "WHERE entity = 'generic_template' AND domain_code = 'Z' "
                    "AND issuer_app_code = 'daylily-tapdb'"
                ),
                {
                    "prefix": original.prefix,
                    "updated": original.updated_dt,
                },
            )


def test_runtime_schema_create_guard_migrates_921_without_identity_changes(
    pg_instance,
    tmp_path,
):
    receipts = tmp_path / "recovery-receipts"
    engine = _migration_test_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={pg_instance['schema_name']}"},
    )
    filename = "20260903_031820_runtime_ddl_guard.sql"
    migrations_dir = Path(__file__).resolve().parents[1] / "schema" / "migrations"
    target = _migration_target(pg_instance)
    try:
        with engine.begin() as connection:
            _set_operator_context(
                connection,
                pg_instance["schema_name"],
                "migration:runtime-schema-create-fixture",
            )
            connection.exec_driver_sql(
                f'GRANT CREATE ON SCHEMA "{pg_instance["schema_name"]}" '
                f'TO "{pg_instance["user"]}"'
            )
            connection.execute(
                text("DELETE FROM _tapdb_migrations WHERE filename = :filename"),
                {"filename": filename},
            )

        with engine.connect() as connection:
            transaction = connection.begin()
            preflight = _build_test_migration_preflight(
                connection,
                migrations_dir=migrations_dir,
                target=target,
                receipts_dir=receipts,
            )
            assert [item["filename"] for item in preflight["pending_migrations"]] == [
                filename
            ]
            transaction.rollback()
        result = _apply_test_migration(
            engine,
            migrations_dir=migrations_dir,
            preflight=preflight,
            target=target,
            receipts_dir=receipts,
        )

        assert (
            result.receipt["sequence_post_state"]
            == result.receipt["sequence_pre_state"]
        )
        for table_name, before in preflight["tables"].items():
            if table_name == "_tapdb_migrations":
                continue  # New tracking rows are separately receipt-bound.
            _assert_immutable_table_unchanged(
                before, result.receipt["postflight"]["tables"][table_name]
            )
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(
                        "SELECT pg_catalog.has_schema_privilege("
                        ":role, :schema, 'CREATE')"
                    ),
                    {
                        "role": pg_instance["user"],
                        "schema": pg_instance["schema_name"],
                    },
                ).scalar_one()
                is False
            )
    finally:
        with engine.begin() as connection:
            _set_operator_context(
                connection,
                pg_instance["schema_name"],
                "migration:runtime-schema-create-cleanup",
            )
            connection.exec_driver_sql(
                f'REVOKE CREATE ON SCHEMA "{pg_instance["schema_name"]}" '
                f'FROM "{pg_instance["user"]}"'
            )
            connection.execute(
                text(
                    "INSERT INTO _tapdb_migrations (filename) VALUES (:filename) "
                    "ON CONFLICT (filename) DO NOTHING"
                ),
                {"filename": filename},
            )
        engine.dispose()
