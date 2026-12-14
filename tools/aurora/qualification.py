"""Opt-in application cases for an isolated TapDB qualification database.

Use the released Python environment for the source and the candidate for the
two Aurora cases. All durable identifiers come from the installed library.
Delivery terminates in an in-process synthetic receiver.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import event, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from daylily_tapdb import InstanceFactory, TemplateManager
from daylily_tapdb.audit import query_audit_trail
from daylily_tapdb.cli.context import set_cli_context
from daylily_tapdb.cli.db import Environment, _tapdb_connection_for_env
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.models.outbox import outbox_event
from daylily_tapdb.outbox.contracts import DeliveryResult
from daylily_tapdb.outbox.repository import enqueue_event
from daylily_tapdb.outbox.worker import dispatch_batch
from daylily_tapdb.security_context import Attribution
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    soft_delete_object,
    update_object,
)

TEMPLATE = "set/generic/generic/1.0/"
ACTOR = "tapdb-qualification"


def exercise_runtime(conn, factory, primary, other, case, source):
    def create(session, tenant, name):
        return factory.create_instance(
            session, TEMPLATE, name, create_children=False, tenant_id=tenant
        )

    # Keep the denial attempt in its own transaction. Unexpected errors fail.
    third = uuid4()
    try:
        with conn.session_scope() as session:
            create(session, third, "outside the allowed tenant set")
            session.flush()
    except DBAPIError as exc:
        if exc.orig.pgcode != "42501":
            raise
    else:
        raise AssertionError("an unbound tenant was writable")

    with conn.session_scope(commit=True) as session:
        if session.scalar(
            select(func.has_database_privilege(func.current_database(), "CREATE"))
        ):
            raise AssertionError("runtime can create database objects")
        if session.scalar(
            select(func.has_database_privilege(func.current_database(), "TEMP"))
        ):
            raise AssertionError("runtime can create temporary tables")
        if case == "restored":
            for tenant, key in ((primary, "parent"), (other, "child")):
                obj = session.scalars(
                    select(generic_instance).filter_by(euid=source[key])
                ).one()
                if str(obj.tenant_id) != str(tenant):
                    raise AssertionError("restored runtime tenant changed")
            issued = create(session, primary, "post-restore issuance")
            if not issued.euid or issued.euid in source.values():
                raise AssertionError("identifier reuse after restore")
            return {"new_object": issued.euid, "source_parent": source["parent"]}

        parent = create(session, primary, "synthetic parent")
        child = create(session, other, "synthetic child")
        deleted = create(session, primary, "preserved history")
        edge = generic_instance_lineage(
            name="synthetic containment",
            parent_instance_uid=parent.uid,
            child_instance_uid=child.uid,
            tenant_id=primary,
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
        ids = dict(
            parent=parent.euid,
            child=child.euid,
            deleted=deleted.euid,
            lineage=edge.euid,
        )
        if not all(ids.values()) or len(set(ids.values())) != len(ids):
            raise AssertionError("missing or duplicate native identifiers")
        update_object(
            session,
            ObjectSelector(euid=parent.euid),
            {"name": "edited synthetic parent"},
            actor=ACTOR,
            dry_run=False,
            expected_revision=parent.record_revision,
        )
        soft_delete_object(
            session,
            ObjectSelector(euid=deleted.euid),
            actor=ACTOR,
            dry_run=False,
            expected_revision=deleted.record_revision,
        )
        changes = query_audit_trail(session, euid=parent.euid, actor_subject=ACTOR)
        if not any(row.operation_type == "UPDATE" for row in changes):
            raise AssertionError("attributed edit missing from audit history")
        if case == "source":
            return ids
        key = str(uuid4())
        message = enqueue_event(
            session,
            primary,
            "qualification.created",
            parent.euid,
            {"case": case},
            "qualification-local",
            key,
        )

    sessions = sessionmaker(bind=conn.engine)

    @event.listens_for(sessions, "after_begin")
    def attach_context(_session, _transaction, connection):
        conn.install_transaction_context(connection)

    received = []

    def deliver(item):
        if item.dedupe_key != key or item.message.machine_uuid != message:
            raise AssertionError("unexpected delivery")
        received.append(item.message.machine_uuid)
        return DeliveryResult.processed(uuid4())

    dispatch_batch(
        sessions,
        deliver,
        batch_size=1,
        domain_code=conn.domain_code,
        issuer_app_code=conn.owner_repo_name,
    )
    with conn.session_scope() as session:
        state = session.scalars(select(outbox_event).filter_by(dedupe_key=key)).one()
        if received != [message] or state.status != "processed":
            raise AssertionError("outbox did not record the synthetic receipt")
        return {**ids, "outbox": state.status}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument(
        "--case", required=True, choices=("fresh", "source", "restored")
    )
    parser.add_argument("--source-result", type=Path)
    args = parser.parse_args()
    if (args.case == "restored") != bool(args.source_result):
        parser.error(
            "--source-result applies only to the restored case and is required there"
        )
    set_cli_context(config_path=args.config)
    cfg = get_db_config()
    source = json.loads(args.source_result.read_text()) if args.source_result else None
    primary = UUID(cfg["tenant_id"])
    (other,) = (UUID(value) for value in cfg["additional_tenant_ids"])
    actor = Attribution(
        "service", "daylily-tapdb", ACTOR, ACTOR, str(uuid4()), args.case
    )
    factory = InstanceFactory(TemplateManager(), domain_code=cfg["domain_code"])
    with _tapdb_connection_for_env(
        Environment.target, app_username=ACTOR, attribution=actor
    ) as conn:
        result = exercise_runtime(conn, factory, primary, other, args.case, source)
    print(json.dumps({"case": args.case, **result}, sort_keys=True))


if __name__ == "__main__":
    main()
