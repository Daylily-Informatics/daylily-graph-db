"""One PostgreSQL issuance transaction shared by source and installed-wheel tests."""

import uuid

from meridian_euid import base23
from sqlalchemy import text

from daylily_tapdb.audit_storage import grant_audit_sequences
from daylily_tapdb.issuance import issuance_profile_binding_sql, profile_from_config
from daylily_tapdb.security_context import Attribution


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


def exercise_registered_issuance(connection, cfg, database):
    """Exercise the native registered allocator and its attached audit triggers."""
    profile = profile_from_config(cfg)
    _set_operator_context(connection, cfg["schema_name"], "pytest:registered-issuance")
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
    grant_audit_sequences(connection, database=database, schema=cfg["schema_name"])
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
            # The pinned formatter emits exactly SITE-APP-BODYCHECK, including
            # both hyphens and the checksum computed over the allocated draw.
            assert row.euid == base23.format(row.euid_site, prefix, row.euid_seq)
