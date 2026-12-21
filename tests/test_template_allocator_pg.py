"""Operator and runtime template scope under the actual PostgreSQL allocator."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from importlib.resources import files
from uuid import UUID

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from daylily_tapdb import runtime_principal as rp
from daylily_tapdb.external_references import (
    ExternalLinkSpec,
    ExternalReferenceContractError,
    ExternalReferenceService,
    TapDBObjectTarget,
    _target_from_reference,
)
from daylily_tapdb.factory import InstanceFactory, TemplateVersionError
from daylily_tapdb.issuance import install_engine_profile, profile_from_config
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.security_context import apply_transaction_context
from daylily_tapdb.templates import TemplateManager
from tests.test_runtime_principal_pg import (
    _context,
    _install_schema,
    _runtime_engine,
)
from tests.test_runtime_principal_pg import governed_tenant as governed_tenant
from tests.test_runtime_principal_pg import principal_database as principal_database

UNAVAILABLE = (
    "Template unavailable for generic_instance allocation in the current domain "
    "and issuer scope"
)


def test_historical_issuer_round_trips_a_persisted_base23_target(
    principal_database, governed_tenant
):
    """The remote key has a declaration independent of its local reference."""
    remote, _, templates = governed_tenant
    local = principal_database
    resource = files("daylily_tapdb").joinpath(
        "core_config", "system", "external_reference_base23.json"
    )
    (definition,) = json.loads(resource.read_text())["templates"]
    with rp.operator_connection(local) as db, Session(db) as session:
        apply_transaction_context(
            session,
            replace(_context(local), allow_global_rows=True),
            assert_runtime_role=False,
        )
        db.exec_driver_sql("CREATE SEQUENCE xrf_instance_seq")
        db.execute(insert(generic_template.__table__).values(**definition))
        source = InstanceFactory(
            TemplateManager(), domain_code=local["domain_code"]
        ).create_instance(
            session,
            "set/scope-0/generic/1.0/",
            "Historical source",
            tenant_id=UUID(local["tenant_id"]),
            create_children=False,
        )
        target = TapDBObjectTarget(
            remote["owner_repo_name"],
            templates["3.0"].euid,
            target_euid_spec_version="2.0.0",
            target_object_kind="template",
        )
        outcome = ExternalReferenceService(session).attach(
            source,
            ExternalLinkSpec(
                target=target,
                relationship_type="references",
                assertion_authority="tests.issuer",
                asserted_at=datetime.now(UTC),
                assertion_provenance="Cross-version template reference",
            ),
            expected_source_revision=source.record_revision,
        )
        reference = outcome.reference
        session.refresh(reference)
        assert reference.version == "3.0"
        assert reference.euid_spec_version in (None, "1.0.1")
        assert _target_from_reference(reference) == target
        # Simulate bad input to the reader without writing a damaged row.
        with session.no_autoflush:
            props = dict(reference.json_addl["properties"])
            props["target_euid_spec_version"] = "1.0.1"
            reference.json_addl = {"properties": props}
            with pytest.raises(ExternalReferenceContractError, match="VERSION"):
                _target_from_reference(reference)
            session.expire(reference, ["json_addl"])


def _allocation_failure(db, template_uid, *, reference=False):
    # Bypass selection only to exercise the allocator's own owner check.
    coordinates = (
        ("reference", "external_identifier", "tapdb_object", "3.0")
        if reference
        else ("set", "scope-0", "generic", "1.0")
    )
    category, type_, subtype, version = coordinates
    with pytest.raises(DBAPIError) as raised, db.begin_nested():
        db.execute(
            text("""
                INSERT INTO generic_instance
                    (name, category, type, subtype, version, polymorphic_discriminator,
                     template_uid, bstatus)
                VALUES ('Allocation request', :category, :type, :subtype, :version,
                        'generic_instance', :uid, 'active')
            """),
            {
                "uid": template_uid,
                "category": category,
                "type": type_,
                "subtype": subtype,
                "version": version,
            },
        )
    return raised.value.orig.diag.message_primary


def _attach(session, cfg, target_euid, template_uid):
    source = InstanceFactory(
        TemplateManager(), domain_code=cfg["domain_code"]
    ).create_instance(
        session,
        "set/scope-3/generic/1.0/",
        "Referencing object",
        tenant_id=UUID(cfg["tenant_id"]),
        create_children=False,
    )
    spec = ExternalLinkSpec(
        target=TapDBObjectTarget(
            "lab-owner",
            target_euid,
            target_euid_spec_version="2.0.0",
            target_object_kind="template",
        ),
        relationship_type="references",
        assertion_authority="tests.issuer",
        asserted_at=datetime.now(UTC),
        assertion_provenance="Cross-issuer reference",
    )
    result = ExternalReferenceService(session).attach(
        source, spec, expected_source_revision=source.record_revision
    )
    assert result.status == "created"
    assert result.reference.template_uid == template_uid
    assert result.reference.issuer_app_code == cfg["owner_repo_name"]
    assert result.reference.euid_prefix == "XRF"
    assert result.reference.identity_key == spec.target.identity_key
    assert result.lineage.issuer_app_code == cfg["owner_repo_name"]
    assert result.lineage.parent_instance_uid == source.uid
    assert result.lineage.child_instance_uid == result.reference.uid
    assert result.lineage.relationship_type == spec.relationship_type


def test_same_xrf_coordinates_select_owner_for_operator_and_runtime(
    principal_database, tmp_path, current_reference_targets
):
    cfg = {**principal_database, "owner_repo_name": "another-owner"}
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(principal_database)
    resource = files("daylily_tapdb").joinpath(
        "core_config", "system", "external_reference_base23.json"
    )
    (definition,) = json.loads(resource.read_text())["templates"]
    seed = (
        insert(generic_template.__table__)
        .values(**definition)
        .returning(generic_template.uid)
    )
    visible = text("""
        SELECT uid FROM generic_template
        WHERE (category, type, subtype, version) =
            ('reference', 'external_identifier', 'tapdb_object', '3.0')
        AND NOT is_deleted
    """)
    # Installing global templates is an operator operation. The bound runtime
    # below can register only the canonical reference for its own issuer.
    with rp.operator_connection(principal_database) as db, Session(db) as session:
        apply_transaction_context(
            session,
            replace(_context(principal_database), allow_global_rows=True),
            assert_runtime_role=False,
        )
        db.exec_driver_sql("CREATE SEQUENCE xrf_instance_seq")
        first = db.scalar(seed)
        targets = current_reference_targets

    with rp.operator_connection(cfg) as db, Session(db) as session:
        apply_transaction_context(
            session,
            replace(_context(cfg), allow_global_rows=True),
            assert_runtime_role=False,
        )
        second = db.scalar(seed)
        assert set(session.scalars(visible)) == {first, second}
        assert _allocation_failure(session, first, reference=True) == UNAVAILABLE
        _attach(session, cfg, targets[0], second)

    binding = tmp_path / "binding.json"
    rp.bind_runtime_principal(cfg, receipt_path=binding)
    rp.bind_runtime_principal(cfg, receipt_path=binding, apply=True)
    engine = _runtime_engine(cfg)
    install_engine_profile(
        engine, profile_from_config(cfg), owner_repo_name=cfg["owner_repo_name"]
    )
    try:
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, _context(cfg))
            assert session.scalars(visible).all() == [second]
            assert _allocation_failure(session, first, reference=True) == UNAVAILABLE
            _attach(session, cfg, targets[1], second)
    finally:
        engine.dispose()


def test_tenant_writer_registers_one_audited_reference_without_global_writes(
    governed_tenant, current_reference_targets
):
    cfg, _, templates = governed_tenant
    target = TapDBObjectTarget(
        "lab-owner",
        current_reference_targets[1],
        target_euid_spec_version="2.0.0",
        target_object_kind="template",
    )
    engine = _runtime_engine(cfg)
    install_engine_profile(
        engine, profile_from_config(cfg), owner_repo_name=cfg["owner_repo_name"]
    )
    try:
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, _context(cfg))
            service = ExternalReferenceService(session)
            reference = service.register(target)
            assert reference.template_uid == templates["3.0"].uid
            assert _target_from_reference(reference) == target
            assert service.register(target).uid == reference.uid
            assert session.scalar(text("SELECT NOT tapdb_allow_global_rows()"))
            assert (
                session.scalar(
                    text("""
                    SELECT count(*) FROM audit_log
                    WHERE rel_table_name = 'generic_instance' AND operation_type = 'INSERT'
                      AND rel_table_uid_fk = :uid AND tenant_id IS NULL
                """),
                    {"uid": reference.uid},
                )
                == 1
            )
            # A real reference is the only starting point for the negative cases.
            row = session.execute(
                text("""
                    SELECT tapdb_can_register_object_reference(r),
                           tapdb_can_register_object_reference(r || jsonb_build_object(
                               'template_uid', CAST(:historical AS bigint))),
                           tapdb_can_register_object_reference(r - 'identity_key'),
                           tapdb_can_register_object_reference(r || jsonb_build_object(
                               'issuer_app_code', 'different-owner')),
                           tapdb_can_register_object_reference(jsonb_set(
                               r, '{json_addl,properties,extra}', 'true'::jsonb))
                    FROM (SELECT to_jsonb(i) r FROM generic_instance i WHERE uid = :uid) actual
                """),
                {"uid": reference.uid, "historical": templates["2.0"].uid},
            ).one()
            assert row[0] is True and not any(row[1:])
            uid = reference.uid

        # The service template and binding remain in place when write authority ends.
        with rp.operator_connection(cfg) as db:
            db.exec_driver_sql(
                f'REVOKE INSERT ON TABLE "{cfg["schema_name"]}".generic_instance '
                f'FROM "{cfg["user"]}"'
            )
        with Session(engine) as session, session.begin():
            apply_transaction_context(session, _context(cfg))
            assert (
                session.scalar(
                    text("""
                    SELECT tapdb_can_register_object_reference(to_jsonb(i))
                    FROM generic_instance i WHERE uid = :uid
                """),
                    {"uid": uid},
                )
                is False
            )
    finally:
        engine.dispose()


def test_retiring_the_maximum_does_not_reopen_an_older_template(principal_database):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as db, Session(db) as session:
        apply_transaction_context(db, _context(cfg), assert_runtime_role=False)
        db.execute(
            text("""
                INSERT INTO generic_template
                    (name, tenant_id, category, type, subtype, version,
                     polymorphic_discriminator, instance_prefix, bstatus, is_singleton)
                SELECT name, tenant_id, category, type, subtype, versions.value,
                       polymorphic_discriminator, instance_prefix, 'active', FALSE
                  FROM generic_template
                  CROSS JOIN (VALUES ('1.9'), ('1.10')) AS versions(value)
                 WHERE type = 'scope-0' AND version = '1.0'
                   AND issuer_app_code = tapdb_current_owner_repo_name()
            """)
        )
        factory = InstanceFactory(TemplateManager(), domain_code=cfg["domain_code"])
        latest = factory.create_instance(
            session,
            "set/scope-0/generic/1.10/",
            "Created before retirement",
            tenant_id=UUID(cfg["tenant_id"]),
            create_children=False,
        )
        assert latest.version == "1.10"
        db.execute(
            text("UPDATE generic_template SET bstatus = 'retired' WHERE uid = :uid"),
            {"uid": latest.template_uid},
        )
        for version, reason in (("1.9", "superseded"), ("1.10", "retired")):
            with (
                pytest.raises(TemplateVersionError, match=reason),
                session.begin_nested(),
            ):
                factory.create_instance(
                    session,
                    f"set/scope-0/generic/{version}/",
                    "Closed for writes",
                    tenant_id=UUID(cfg["tenant_id"]),
                    create_children=False,
                )
        session.refresh(latest)
        assert latest.version == "1.10"


def test_visible_blank_prefix_is_distinct_from_retired_template(principal_database):
    cfg = principal_database
    rp.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    with rp.operator_connection(cfg) as db:
        apply_transaction_context(db, _context(cfg), assert_runtime_role=False)
        # instance_prefix is NOT NULL. A blank value represents a damaged
        # definition without removing any constraints from the real schema.
        uid = db.execute(
            text("""
                UPDATE generic_template SET instance_prefix = ' '
                WHERE type = 'scope-0' AND issuer_app_code = tapdb_current_owner_repo_name()
                RETURNING uid
            """)
        ).scalar_one()
        assert _allocation_failure(db, uid) == (
            f"Missing template instance_prefix for generic_instance template_uid {uid} "
            f"(domain={cfg['domain_code']}, owner_repo={cfg['owner_repo_name']})"
        )
        db.execute(
            text("UPDATE generic_template SET is_deleted = TRUE WHERE uid = :uid"),
            {"uid": uid},
        )
        assert (
            _allocation_failure(db, uid)
            == "Template version 1.0 is retired or inactive"
        )


def test_role_routing_cannot_allocate_from_foreign_template(governed_tenant):
    cfg, _, _ = governed_tenant
    with rp.operator_connection(cfg) as db:
        apply_transaction_context(db, _context(cfg), assert_runtime_role=False)
        foreign = db.execute(
            text("""
                SELECT uid FROM generic_template
                WHERE type = 'scope-0' AND issuer_app_code <> tapdb_current_owner_repo_name()
            """)
        ).scalar_one()
        assert _allocation_failure(db, foreign) == UNAVAILABLE
