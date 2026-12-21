"""Explicitly configured, scoped ingestion with an atomic local commit."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from daylily_tapdb.euid import exact_euid_key
from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    _target_from_reference,
)
from daylily_tapdb.revisions import (
    RevisionConflict,
    apply_guarded_fields,
    require_revision,
)

from .contracts import IngestionError, SourceSpec, source_schema
from .mapping import map_record
from .readers import SourceRegistry, read_records
from .templates import SOURCE_RELATION, source_template
from .write import Edge, ImportScope, ImportWriter, Instance, key, replace_json, token


def _exact(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.strip() != value
        or len(value) > 256
    ):
        raise IngestionError(f"an exact {label} of 1 to 256 characters is required")
    return value


def _source_for(writer: ImportWriter, binding: Instance, *, lock: bool):
    query = writer.query(Edge).filter_by(
        parent_instance_uid=binding.uid,
        relationship_type=SOURCE_RELATION,
        is_deleted=False,
    )
    edges = (query.with_for_update() if lock else query).limit(2).all()
    if len(edges) != 1:
        raise RevisionConflict("an adapter requires one active source reference")
    target_query = writer.query().filter_by(
        uid=edges[0].child_instance_uid, is_deleted=False
    )
    ref = (target_query.with_for_update() if lock else target_query).one_or_none()
    if ref is None:
        raise LookupError("source is unavailable")
    target = _target_from_reference(ref)
    if not isinstance(target, ExternalIdentifierTarget) or target.scope != "tenant":
        raise IngestionError("a tenant-scoped external source is required")
    return target


def _binding(writer: ImportWriter, euid: str, *, lock: bool = False):
    query = writer.query().filter_by(
        category="integration",
        type="source",
        version="1.0",
        euid=exact_euid_key(euid),
        is_deleted=False,
    )
    obj = (query.with_for_update() if lock else query).one_or_none()
    if obj is None:
        raise LookupError("adapter is unavailable")
    spec = SourceSpec.from_json_addl(obj.json_addl)
    if obj.subtype != spec.source_type:
        raise IngestionError("reader and installed template disagree")
    target = _source_for(writer, obj, lock=lock)
    return obj, spec, target


def _validate_edit(old: SourceSpec, new: SourceSpec) -> None:
    if (old.source_type, old.connection_key, old.record_key) != (
        new.source_type,
        new.connection_key,
        new.record_key,
    ):
        raise RevisionConflict(
            "a change of source or key requires an explicit migration"
        )
    new_mappings = {item.name: item for item in new.mappings}
    for previous in old.mappings:
        current = new_mappings.get(previous.name)
        if current is None or (
            current.template_code != previous.template_code
            or current.change_policy != previous.change_policy
        ):
            raise RevisionConflict(
                "mapping identity or policy requires explicit migration"
            )


def _read_unit(spec, sources, scope):
    rows = []
    continuation = None
    for index, record in enumerate(read_records(spec, sources), start=1):
        continuation = record.continuation
        for mapping in spec.mappings:
            row = map_record(record, mapping, ordinal=index)
            scope.require("cast", spec=spec, row=row)
            rows.append(row)
    keys = {(r.mapping_name, r.record_key) for r in rows}
    for row in rows:
        for edge in row.relationships:
            if (edge.target_mapping, edge.target_key) not in keys:
                raise IngestionError(f"unresolved relationship in {row.mapping_name}")
    return rows, continuation


class IngestionService:
    """One authenticated caller. Session scopes own attribution, commit and rollback.

    session_for(None) is a read scope. session_for(operation_id) is a transaction
    attributed to that operation and commits on normal context exit. The registry
    function receives the actual bound source, after authorization.
    """

    def __init__(
        self,
        *,
        scope: ImportScope,
        session_for: Callable[[str | None], AbstractContextManager[Session]],
        registry_for: Callable[[ExternalIdentifierTarget], SourceRegistry],
    ):
        self.scope = scope
        self.session_for = session_for
        self.registry_for = registry_for

    def schema(self, source_type: str):
        self.scope.require("schema", source_type=source_type)
        return {
            "template": source_template(source_type),
            "properties_schema": source_schema(source_type),
        }

    def configure(
        self,
        *,
        name: str,
        namespace: str,
        kind: str,
        value: str,
        json_addl: dict[str, Any],
        operation_id: str,
    ):
        """Register an input and its adapter without contacting the external system."""
        name = _exact(name, "adapter name")
        operation_id = _exact(operation_id, "operation id")
        target = ExternalIdentifierTarget(
            namespace, kind, value, scope="tenant", tenant_id=self.scope.tenant_id
        )
        spec = SourceSpec.from_json_addl(json_addl)
        self.scope.require("configure", source=target, spec=spec)
        code = source_template(spec.source_type)
        properties = spec.model_dump(mode="json", by_alias=True)
        request = token(
            "configure", self.scope.principal, target.identity_key, properties, name
        )
        with self.session_for(operation_id) as session:
            writer = ImportWriter(session, self.scope)
            writer.lock_operation(operation_id)
            if result := writer.replay(operation_id, request):
                return result
            for mapping in spec.mappings:
                writer.writable_template(mapping.template_code)
            binding, created = writer.claim(
                code,
                key("adapter", target.identity_key, name),
                name,
                properties,
                internal=True,
            )
            if not created:
                raise RevisionConflict(
                    "adapter already exists, supply its revision to edit"
                )
            writer.references.attach(
                binding,
                ExternalLinkSpec(
                    target=target,
                    relationship_type=SOURCE_RELATION,
                    assertion_authority=self.scope.owner,
                    asserted_at=datetime.now(UTC),
                    assertion_provenance=operation_id,
                ),
                expected_source_revision=binding.record_revision,
            )
            return writer.receipt(
                binding,
                operation_id,
                request,
                {
                    "operation_id": operation_id,
                    "adapter": binding.euid,
                    "revision": binding.record_revision,
                    "template": code,
                },
            )

    def definition(self, euid: str):
        with self.session_for(None) as session:
            binding, spec, source = _binding(ImportWriter(session, self.scope), euid)
            self.scope.require("definition", source=source, spec=spec)
            return {
                "adapter": binding.euid,
                "revision": binding.record_revision,
                "json_addl": {
                    "properties": spec.model_dump(mode="json", by_alias=True)
                },
            }

    def revise(
        self, euid: str, *, expected_revision: int, operation_id: str, json_addl: dict
    ):
        operation_id = _exact(operation_id, "operation id")
        spec = SourceSpec.from_json_addl(json_addl)
        properties = spec.model_dump(mode="json", by_alias=True)
        request = token(
            "revise", self.scope.principal, euid, expected_revision, properties
        )
        with self.session_for(operation_id) as session:
            writer = ImportWriter(session, self.scope)
            writer.lock_operation(operation_id)
            binding, old, source = _binding(writer, euid, lock=True)
            self.scope.require("revise", source=source, previous=old, spec=spec)
            if result := writer.replay(operation_id, request):
                return result
            require_revision(binding, expected_revision)
            _validate_edit(old, spec)
            for mapping in spec.mappings:
                writer.writable_template(mapping.template_code)
            replace_json(
                session,
                binding,
                {**binding.json_addl, "properties": properties},
                expected_revision=expected_revision,
            )
            return writer.receipt(
                binding,
                operation_id,
                request,
                {
                    "operation_id": operation_id,
                    "adapter": binding.euid,
                    "revision": binding.record_revision,
                },
            )

    def preview(self, euid: str, *, expected_revision: int):
        with self.session_for(None) as session:
            binding, spec, source = _binding(ImportWriter(session, self.scope), euid)
            self.scope.require("preview", source=source, spec=spec)
            require_revision(binding, expected_revision)
        self.scope.require("read_source", source=source, spec=spec)
        rows, continuation = _read_unit(spec, self.registry_for(source), self.scope)
        return {
            "rows": [asdict(r) for r in rows],
            "continuation": continuation,
            "revision": expected_revision,
        }

    def receipt(self, operation_id: str):
        from .templates import RECEIPT

        operation_id = _exact(operation_id, "operation id")
        with self.session_for(None) as session:
            writer = ImportWriter(session, self.scope)
            self.scope.require("receipt", operation_id=operation_id)
            category, kind, subtype, version = RECEIPT.rstrip("/").split("/")
            receipt = (
                writer.query()
                .filter_by(
                    category=category,
                    type=kind,
                    subtype=subtype,
                    version=version,
                    identity_key=key("operation", operation_id),
                    is_deleted=False,
                )
                .one_or_none()
            )
            if (
                receipt is None
                or receipt.json_addl["properties"]["actor"] != self.scope.principal
            ):
                raise LookupError("receipt is unavailable")
            return {
                "receipt_euid": receipt.euid,
                **receipt.json_addl["properties"]["result"],
            }

    def apply(self, euid: str, *, expected_revision: int, operation_id: str):
        operation_id = _exact(operation_id, "operation id")
        request = token("apply", self.scope.principal, euid, expected_revision)
        with self.session_for(None) as session:
            reader = ImportWriter(session, self.scope)
            binding, spec, source = _binding(reader, euid)
            self.scope.require("apply", source=source, spec=spec)
            if result := reader.replay(operation_id, request):
                return result
            require_revision(binding, expected_revision)

        # Source I/O happens outside the local transaction. Exhaust the reader
        # before committing anything, including an empty or interrupted input.
        self.scope.require("read_source", source=source, spec=spec)
        rows, continuation = _read_unit(spec, self.registry_for(source), self.scope)
        with self.session_for(operation_id) as session:
            writer = ImportWriter(session, self.scope)
            writer.lock_operation(operation_id)
            binding, current, bound_source = _binding(writer, euid, lock=True)
            self.scope.require("apply", source=bound_source, spec=current)
            if result := writer.replay(operation_id, request):
                return result
            require_revision(binding, expected_revision)
            if source != bound_source or current != spec:
                raise RevisionConflict("source definition changed while reading")
            targets, counts = writer.write_rows(source, rows, operation_id)
            # One ordered checkpoint per binding prevents an older concurrently
            # extracted unit from overtaking a committed unit.
            checkpoint = {"operation_id": operation_id, "continuation": continuation}
            apply_guarded_fields(
                session,
                binding,
                {"json_addl": {**binding.json_addl, "checkpoint": checkpoint}},
                expected_revision=expected_revision,
            )
            return writer.receipt(
                binding,
                operation_id,
                request,
                {
                    **checkpoint,
                    "adapter": euid,
                    "applied_revision": expected_revision,
                    "revision": binding.record_revision,
                    "outcomes": counts,
                    "records": len(rows) // len(spec.mappings),
                },
                targets,
            )
