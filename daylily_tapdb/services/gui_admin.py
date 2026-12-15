"""Scoped management reads for API and command-line callers."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from sqlalchemy import text

from daylily_tapdb.models.audit import audit_log
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.security_context import Attribution


def overview(session: Any) -> dict[str, Any]:
    """Active records visible to the current database principal."""
    counts = {
        "templates": session.query(generic_template)
        .filter_by(is_deleted=False)
        .count(),
        "instances": session.query(generic_instance)
        .filter_by(is_deleted=False)
        .count(),
        "lineages": session.query(generic_instance_lineage)
        .filter_by(is_deleted=False)
        .count(),
    }
    return {"counts": counts, "total": sum(counts.values())}


def inventory(session: Any) -> dict[str, Any]:
    """Schema inventory for an authorized operator session."""
    from daylily_tapdb.schema_inventory import load_live_schema_inventory

    database_name = str(
        session.execute(text("SELECT current_database() ")).scalar() or ""
    )
    active_schema = str(
        session.execute(text("SELECT current_schema() ")).scalar() or ""
    ).strip()
    if not active_schema:
        raise RuntimeError("Active PostgreSQL schema is not configured")
    search_path = [
        str(item)
        for item in (
            session.execute(
                text("SELECT current_schemas(false) AS schema_names")
            ).scalar()
            or []
        )
    ]
    schemas = [
        str(row["schema_name"])
        for row in session.execute(
            text(
                """
                SELECT nspname AS schema_name
                FROM pg_namespace
                WHERE nspname NOT IN ('pg_catalog', 'information_schema')
                  AND nspname NOT LIKE 'pg_toast%'
                  AND nspname NOT LIKE 'pg_temp_%'
                ORDER BY nspname
                """
            )
        ).mappings()
    ]
    live = load_live_schema_inventory(session, schema_name=active_schema)
    views = [
        str(row["view_name"])
        for row in session.execute(
            text(
                """
                SELECT viewname AS view_name
                FROM pg_views
                WHERE schemaname = :schema_name
                ORDER BY viewname
                """
            ),
            {"schema_name": active_schema},
        ).mappings()
    ]
    materialized_views = [
        str(row["view_name"])
        for row in session.execute(
            text(
                """
                SELECT matviewname AS view_name
                FROM pg_matviews
                WHERE schemaname = :schema_name
                ORDER BY matviewname
                """
            ),
            {"schema_name": active_schema},
        ).mappings()
    ]
    trigger_rows = [
        {"table": table_name, "name": trigger_name}
        for table_name, trigger_names in sorted(live.triggers.items())
        for trigger_name in sorted(trigger_names)
    ]
    index_rows = [
        {"table": table_name, "name": index_name}
        for table_name, index_names in sorted(live.indexes.items())
        for index_name in sorted(index_names)
    ]
    counts = live.counts() | {
        "schemas": len(schemas),
        "views": len(views),
        "materialized_views": len(materialized_views),
    }
    return {
        "database_name": database_name,
        "active_schema": active_schema,
        "search_path": search_path,
        "schemas": schemas,
        "counts": counts,
        "tables": sorted(live.tables),
        "columns": {
            table_name: sorted(column_names)
            for table_name, column_names in sorted(live.columns.items())
        },
        "views": views,
        "materialized_views": materialized_views,
        "sequences": sorted(live.sequences),
        "functions": sorted(live.functions),
        "triggers": trigger_rows,
        "indexes": index_rows,
    }


def audit(
    session: Any,
    *,
    is_admin: bool,
    current_identifier: str,
    initiator: Attribution | None,
    euid: str,
    changed_by: str,
    operation_type: str,
    limit: int,
    cursor: str | None,
) -> dict[str, Any]:
    """An empty cursor starts pagination. None requests a fixed recent summary."""
    from daylily_tapdb.audit import query_audit_page, query_audit_trail

    if not is_admin and initiator is None:
        raise ValueError("An authenticated actor is required for scoped audit reads")
    requested_actor = changed_by.strip()
    effective_actor = requested_actor if is_admin else current_identifier
    warning = None
    if not is_admin and requested_actor and requested_actor != current_identifier:
        warning = "Non-admin users can view only their own audit activity."
    operation = operation_type.strip().upper()
    if operation in {"", "ALL"}:
        operation = ""
    elif operation not in {"INSERT", "UPDATE", "DELETE"}:
        raise ValueError("operation_type must be ALL, INSERT, UPDATE, or DELETE")
    filters = {
        "changed_by": (effective_actor or None) if is_admin else None,
        "actor_issuer": initiator.actor_issuer if initiator else None,
        "actor_subject": initiator.actor_subject if initiator else None,
        "euid": euid or None,
        "operation_type": operation or None,
    }
    result: dict[str, Any] = {
        "filters": {
            "euid": euid,
            "changed_by": effective_actor,
            "operation_type": operation or "ALL",
            "limit": limit,
        },
        "can_query_any_actor": is_admin,
        "warning": warning,
    }
    if cursor is None:
        entries = query_audit_trail(session, limit=limit, **filters)
    else:
        position = None
        if cursor:
            try:
                position = json.loads(cursor)
            except json.JSONDecodeError as exc:
                raise ValueError("Invalid audit page cursor") from exc
            if not isinstance(position, dict):
                raise ValueError("Invalid audit page cursor")
        page = query_audit_page(session, limit=limit, cursor=position, **filters)
        entries = page.entries
        result["page"] = {
            "limit": limit,
            "returned": len(entries),
            "next_cursor": (
                json.dumps(page.next_cursor, separators=(",", ":"))
                if page.next_cursor is not None
                else None
            ),
        }
    result["items"] = [asdict(entry) for entry in entries]
    return result


def object_audit(
    session: Any,
    euid: str,
    *,
    is_admin: bool,
    initiator: Attribution | None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Apply the audit explorer's actor scope to the object's recent activity."""
    query = session.query(audit_log).filter_by(rel_table_euid_fk=euid, is_deleted=False)
    if not is_admin:
        if initiator is None:
            raise ValueError(
                "An authenticated actor is required for scoped audit reads"
            )
        actor = audit_log.json_addl["attribution"]
        query = query.filter(
            actor["actor_issuer"].astext == initiator.actor_issuer,
            actor["actor_subject"].astext == initiator.actor_subject,
        )
    rows = (
        query.order_by(audit_log.changed_at.desc(), audit_log.uid.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "euid": row.euid,
            "table": row.rel_table_name,
            "column": row.column_name,
            "operation": row.operation_type,
            "old_value": row.old_value,
            "new_value": row.new_value,
            "changed_by": row.changed_by,
            "changed_at": row.changed_at,
        }
        for row in rows
    ]


def backup_receipt(settings: dict[str, Any], receipt_id: str) -> dict[str, Any]:
    """Read an existing receipt using the backup service's configured store."""
    from daylily_tapdb.backup import service
    from daylily_tapdb.backup.receipts import read_receipts
    from daylily_tapdb.backup.views import validate_backup_ref

    wanted = validate_backup_ref(receipt_id)
    for receipt in read_receipts(service.receipts_directory(settings)):
        if receipt.receipt_id == wanted:
            return dict(receipt.to_payload())
    raise LookupError("no such receipt")
