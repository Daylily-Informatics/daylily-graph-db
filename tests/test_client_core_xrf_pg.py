"""Real-PostgreSQL proof for client-owned use of TapDB reserved core types."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import yaml
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.euid import EUIDConfig
from daylily_tapdb.external_references import (
    ExternalLinkSpec,
    ExternalReferenceService,
    TapDBObjectTarget,
    _project_outbound_external_references,
)
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.services.graph_payloads import _v2_edge
from daylily_tapdb.templates.manager import TemplateManager
from daylily_tapdb.user_store import (
    create_or_get,
    get_by_login_identifier,
    get_by_uid,
    list_users,
    set_role,
)

runner = CliRunner()


def test_client_runtime_uses_operator_seeded_core_for_xrf_and_user(
    pg_instance, tmp_path, request, attributed_write
):
    clear_cli_context()
    request.addfinalizer(clear_cli_context)
    set_cli_context(config_path=pg_instance["config_path"])
    applied = runner.invoke(
        app,
        ["--config", str(pg_instance["config_path"]), "db", "schema", "apply"],
    )
    assert applied.exit_code == 0, applied.output
    seeded = runner.invoke(
        app,
        ["--config", str(pg_instance["config_path"]), "db", "data", "seed"],
    )
    assert seeded.exit_code == 0, seeded.output

    schema_name = str(pg_instance["schema_name"])
    client_owner = "client-service"
    client_role = f"tapdb_client_{uuid.uuid4().hex[:10]}"
    tenant_id = uuid.uuid4()

    operator = create_engine(
        pg_instance["operator_dsn"],
        connect_args={"options": f"-csearch_path={schema_name}"},
    )
    request.addfinalizer(operator.dispose)
    with operator.begin() as connection:
        connection.exec_driver_sql(
            f'CREATE ROLE "{client_role}" LOGIN NOSUPERUSER NOBYPASSRLS '
            "NOCREATEDB NOCREATEROLE NOREPLICATION"
        )
        target_euid = connection.execute(
            text(
                "SELECT euid FROM generic_template "
                "WHERE issuer_app_code='daylily-tapdb' ORDER BY uid LIMIT 1"
            )
        ).scalar_one()

    domain_registry = tmp_path / "domains.json"
    prefix_registry = tmp_path / "prefixes.json"
    domain_registry.write_text(
        json.dumps({"version": "0.4.0", "domains": {"Z": {"name": "test"}}}),
        encoding="utf-8",
    )
    reserved = {
        prefix: {"issuer_app_code": "daylily-tapdb"}
        for prefix in EUIDConfig().CORE_PREFIXES.values()
    }
    reserved["SMP"] = {"issuer_app_code": client_owner}
    prefix_registry.write_text(
        json.dumps({"version": "0.4.0", "ownership": {"Z": reserved}}),
        encoding="utf-8",
    )
    client_config_dir = tmp_path / "client"
    client_source = client_config_dir / "sample" / "templates.json"
    client_source.parent.mkdir(parents=True)
    client_template = {
        "_source_file": str(client_source),
        "name": "Client sample",
        "polymorphic_discriminator": "generic_template",
        "category": "content",
        "type": "specimen",
        "subtype": "sample",
        "version": "1.0",
        "instance_prefix": "SMP",
        "bstatus": "active",
        "is_singleton": False,
        "json_addl": {"properties": {}, "instantiation_layouts": []},
    }
    client_source.write_text(
        json.dumps({"templates": [client_template]}), encoding="utf-8"
    )
    client_config = tmp_path / "client-tapdb-config.yaml"
    client_config.write_text(
        yaml.safe_dump(
            {
                "meta": {
                    "config_version": 4,
                    "issuance_profile": {"version": 1, "mode": "canonical"},
                    "client_id": "client-service",
                    "database_name": "client-service-test",
                    "owner_repo_name": client_owner,
                    "domain_registry_path": str(domain_registry),
                    "prefix_ownership_registry_path": str(prefix_registry),
                },
                "target": {
                    "engine_type": "local",
                    "host": "localhost",
                    "port": pg_instance["port"],
                    "ui_port": 18912,
                    "domain_code": "Z",
                    "user": client_role,
                    "password": "",
                    "tenant_id": str(tenant_id),
                    "allow_global_claims": True,
                    "operator": {
                        "user": pg_instance["operator_user"],
                        "password": "",
                        "secret_arn": "",
                        "iam_auth": False,
                    },
                    "database": pg_instance["database"],
                    "schema_name": schema_name,
                    "unix_socket_dir": str(pg_instance["socket_dir"]),
                },
                "safety": {
                    "safety_tier": "local",
                    "destructive_operations": "confirm_required",
                },
            }
        ),
        encoding="utf-8",
    )
    os.chmod(client_config, 0o600)
    set_cli_context(config_path=client_config)
    client_applied = runner.invoke(
        app, ["--config", str(client_config), "db", "schema", "apply"]
    )
    assert client_applied.exit_code == 0, client_applied.output
    assert client_role in client_applied.output, client_applied.output
    client_seeded = runner.invoke(
        app,
        [
            "--config",
            str(client_config),
            "db",
            "data",
            "seed",
            "--config",
            str(client_config_dir),
            "--include-workflow",
        ],
    )
    assert client_seeded.exit_code == 0, client_seeded.output

    shared_login = f"shared-login-{uuid.uuid4().hex}@example.test"
    daylily_operator = TAPDBConnection(
        db_url=pg_instance["operator_dsn"],
        db_user=pg_instance["operator_user"],
        app_username="pytest:daylily-operator",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=schema_name,
        tenant_id=None,
        allow_global_rows=True,
        config_identity=str(pg_instance["config_path"]),
        engine_type="local",
        connection_role="operator",
    )
    with daylily_operator as connection:
        with connection.session_scope(commit=True) as session:
            daylily_actor, daylily_created = create_or_get(
                session,
                login_identifier=shared_login,
                email=shared_login,
                display_name="Daylily Owner User",
                role="user",
            )
            assert daylily_created is True

    client_operator = TAPDBConnection(
        db_url=pg_instance["operator_dsn"],
        db_user=pg_instance["operator_user"],
        app_username="pytest:client-operator",
        domain_code="Z",
        owner_repo_name=client_owner,
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=schema_name,
        tenant_id=None,
        allow_global_rows=True,
        config_identity=str(client_config.resolve()),
        engine_type="local",
        connection_role="operator",
    )
    with client_operator as connection:
        with connection.session_scope(commit=True) as session:
            client_actor, client_created = create_or_get(
                session,
                login_identifier=shared_login,
                email=shared_login,
                display_name="Client Owner User",
                role="user",
            )
            replayed_actor, replay_created = create_or_get(
                session,
                login_identifier=shared_login,
                email=shared_login,
                display_name="Ignored Replay Name",
                role="user",
            )
            assert client_created is True
            assert replay_created is False
            assert replayed_actor.uid == client_actor.uid
            assert (
                get_by_login_identifier(
                    session, shared_login, include_inactive=True
                ).uid
                == client_actor.uid
            )
            assert get_by_uid(session, daylily_actor.uid, include_inactive=True) is None
            matching_users = [
                user
                for user in list_users(session, include_inactive=True)
                if user.username == shared_login
            ]
            assert [user.uid for user in matching_users] == [client_actor.uid]
            assert set_role(session, shared_login, "admin") is True

    with operator.connect() as connection:
        owner_roles = dict(
            connection.execute(
                text(
                    "SELECT issuer_app_code, json_addl->>'role' "
                    "FROM generic_instance "
                    "WHERE json_addl->>'login_identifier' = :login"
                ),
                {"login": shared_login},
            ).all()
        )
    assert owner_roles == {"daylily-tapdb": "user", client_owner: "admin"}

    with operator.connect() as connection:
        client_templates = connection.execute(
            text(
                "SELECT category, type, subtype, instance_prefix "
                "FROM generic_template WHERE issuer_app_code=:owner"
            ),
            {"owner": client_owner},
        ).all()
    from daylily_tapdb.templates.loader import (
        find_tapdb_core_config_dir,
        load_template_configs,
    )

    core = load_template_configs(find_tapdb_core_config_dir())
    assert len(client_templates) == len(core) + 1
    assert ("content", "specimen", "sample", "SMP") in client_templates
    assert ("reference", "external_identifier", "tapdb_object", "XRF") in (
        client_templates
    )
    assert ("actor", "user", "system", "SYS") in client_templates

    runtime_dsn = (
        f"postgresql://{client_role}:@localhost:{pg_instance['port']}/"
        f"{pg_instance['database']}"
    )
    runtime_connection = TAPDBConnection(
        db_url=runtime_dsn,
        db_user=client_role,
        app_username="pytest:client-service",
        domain_code="Z",
        owner_repo_name=client_owner,
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=schema_name,
        tenant_id=str(tenant_id),
        allow_global_rows=True,
        config_identity=str(client_config.resolve()),
        engine_type="local",
    )
    manager = TemplateManager()
    factory = InstanceFactory(manager, domain_code="Z")
    with runtime_connection as connection:
        with connection.session_scope(commit=True) as session:
            login_identifier = f"client-user-{uuid.uuid4().hex}@example.test"
            actor, actor_created = create_or_get(
                session,
                login_identifier=login_identifier,
                email=login_identifier,
                display_name="Client User",
            )
            replayed_actor, replay_created = create_or_get(
                session,
                login_identifier=login_identifier,
                email=login_identifier,
                display_name="Ignored Replay Name",
            )
            actor_scope = (
                session.execute(
                    text(
                        "SELECT gi.issuer_app_code AS instance_owner, "
                        "gt.issuer_app_code AS template_owner, "
                        "gt.instance_prefix AS template_prefix "
                        "FROM generic_instance gi "
                        "JOIN generic_template gt ON gt.uid = gi.template_uid "
                        "WHERE gi.uid = :uid"
                    ),
                    {"uid": actor.uid},
                )
                .mappings()
                .one()
            )
            assert actor_created is True
            assert replay_created is False
            assert replayed_actor.uid == actor.uid
            assert actor_scope["instance_owner"] == client_owner
            assert actor_scope["template_owner"] == client_owner
            assert actor_scope["template_prefix"] == "SYS"

            source = factory.create_instance(
                session,
                template_code="content/specimen/sample/1.0/",
                name="Client source",
                tenant_id=tenant_id,
                create_children=False,
            )
            child = factory.create_instance(
                session,
                template_code="content/specimen/sample/1.0/",
                name="Client child",
                tenant_id=tenant_id,
                create_children=False,
            )
            ordinary_lineage = factory.link_instances(
                session, source, child, relationship_type="contains"
            )
            ordinary_edge = _v2_edge(ordinary_lineage, service_id="client-service")
            result = ExternalReferenceService(session).attach(
                source,
                ExternalLinkSpec(
                    target=TapDBObjectTarget(
                        target_service_id="owning-service",
                        target_object_euid=str(target_euid),
                        target_euid_spec_version="1.0.1",
                    ),
                    relationship_type="references",
                    assertion_authority="client-service",
                    asserted_at=datetime.now(timezone.utc),
                    assertion_provenance="authenticated exact ownership lookup",
                ),
                expected_source_revision=source.record_revision,
            )
            session.refresh(source)
            projection = _project_outbound_external_references(source)["external_refs"]
            assert result.reference.issuer_app_code == client_owner
            assert result.reference.tenant_id is None
            assert result.lineage.issuer_app_code == client_owner
            assert result.lineage.tenant_id == tenant_id
            assert (
                ordinary_edge["data"]["presentation"]["assertion_provenance"]
                == f"tapdb.lineage:{ordinary_lineage.euid}"
            )
            assert projection[0]["target_object_euid"] == target_euid
            assert projection[0]["external_reference_euid"] == result.reference.euid
            assert projection[0]["lineage_euid"] == result.lineage.euid
