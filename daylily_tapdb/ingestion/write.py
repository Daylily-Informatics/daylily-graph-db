"""Transactional, caller-scoped writes for an explicitly authorized import.

A mapping state has one lifetime identity per source and record. It owns a
sequence of observations or one revisable object. The relationship itself
is always a native lineage row. Operation receipts share the transaction.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified

from daylily_tapdb.advisory_locks import acquire_transaction_advisory_lock
from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    ExternalReferenceService,
    _is_xrf_coordinates,
)
from daylily_tapdb.factory import IdentityClaimOutcome, IdentityScope, InstanceFactory
from daylily_tapdb.graph_contracts.v0 import is_strict_canonical_edge_type
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.revisions import (
    RevisionConflict,
    apply_guarded_fields,
    lock_records,
    require_revision,
)
from daylily_tapdb.services.saved_queries import is_saved_definition
from daylily_tapdb.templates.manager import TemplateManager

from .contracts import IngestionError, MappedRow
from .templates import PROJECTION_RELATION, RECEIPT, RECORD, WRITER_TOKEN, managed

Instance = generic_instance
Edge = generic_instance_lineage


def token(*values: Any) -> str:
    data = json.dumps(
        values,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(data.encode()).hexdigest()


def key(kind: str, *values: Any) -> str:
    return f"tapdb.import.{kind}:" + token(*values)


@dataclass(frozen=True)
class ImportScope:
    """Supplied by the owner, never selected in an HTTP body."""

    tenant_id: UUID
    domain: str
    owner: str
    actor_issuer: str
    actor: str
    authorize: Callable[[str, dict[str, Any]], bool]

    @property
    def principal(self) -> list[str]:
        return [self.actor_issuer, self.actor]

    def require(self, operation: str, **context: Any) -> None:
        if not all(self.principal) or self.authorize(operation, context) is not True:
            raise PermissionError("operation is not permitted")


def version_change(previous: dict[str, Any], row: MappedRow, fingerprint: str) -> bool:
    """Detect conflicting replays independently from the location of a row."""
    if (
        previous["template"] != row.template_code
        or previous["policy"] != row.change_policy
    ):
        raise RevisionConflict("template or policy change requires explicit migration")
    if previous["fingerprint"] == fingerprint:
        return False
    if (
        row.source_revision is not None
        and row.source_revision == previous["source_revision"]
    ):
        raise RevisionConflict("conflicting values for the same source revision")
    return True


def _same_json_value(left: Any, right: Any) -> bool:
    """Match JSONB values, keeping booleans distinct from numbers at any depth."""
    if left is right:
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if isinstance(left, dict):
        return (
            isinstance(right, dict)
            and left.keys() == right.keys()
            and all(_same_json_value(value, right[k]) for k, value in left.items())
        )
    if isinstance(left, list):
        return (
            isinstance(right, list)
            and len(left) == len(right)
            and all(_same_json_value(a, b) for a, b in zip(left, right, strict=True))
        )
    return left == right


def replace_json(session, obj, payload: dict[str, Any], *, expected_revision: int):
    """Preserve typed changes even when Python and the ORM consider them equal."""
    if _same_json_value(obj.json_addl, payload):
        return
    # SQLAlchemy normally compares JSON using dict equality. Mark the loaded
    # attribute dirty so a nested change from true to 1 reaches PostgreSQL.
    flag_modified(obj, "json_addl")
    apply_guarded_fields(
        session, obj, {"json_addl": payload}, expected_revision=expected_revision
    )


class ImportWriter:
    def __init__(self, session, scope: ImportScope):
        self.session = session
        self.scope = scope
        domain, owner, tenant = session.execute(
            select(
                func.tapdb_current_domain_code(),
                func.tapdb_current_owner_repo_name(),
                func.tapdb_current_tenant_id(),
            )
        ).one()
        if (domain, owner, str(tenant)) != (
            scope.domain,
            scope.owner,
            str(scope.tenant_id),
        ):
            raise PermissionError("import scope does not match the active session")
        self.factory = InstanceFactory(TemplateManager(), domain_code=domain)
        self.references = ExternalReferenceService(session)

    def query(self, model=Instance):
        return self.session.query(model).filter_by(
            domain_code=self.scope.domain,
            issuer_app_code=self.scope.owner,
            tenant_id=self.scope.tenant_id,
        )

    def claim(self, code, identity, name, properties, *, internal=False):
        claim = self.factory.claim_instance_by_identity(
            self.session,
            template_code=code,
            name=name,
            properties=properties,
            identity_key=identity,
            scope=IdentityScope.TENANT,
            tenant_id=self.scope.tenant_id,
            _writer_token=WRITER_TOKEN if internal else None,
        )
        if claim.instance.is_deleted:
            raise RevisionConflict("a retired identity requires owner resolution")
        return claim.instance, claim.outcome == IdentityClaimOutcome.CREATED

    def lock_operation(self, operation_id):
        attribution = self.session.execute(
            select(func.tapdb_current_attribution())
        ).scalar_one()
        if (
            attribution["operation_id"] != operation_id
            or [attribution["actor_issuer"], attribution["actor_subject"]]
            != self.scope.principal
        ):
            raise PermissionError("import attribution does not match this operation")
        acquire_transaction_advisory_lock(
            self.session,
            "tapdb.ingest",
            self.scope.domain,
            self.scope.owner,
            str(self.scope.tenant_id),
            operation_id,
        )

    def replay(self, operation_id: str, request: str):
        obj = (
            self.query()
            .filter_by(
                category="integration",
                type="import",
                subtype="receipt",
                version="1.0",
                identity_key=key("operation", operation_id),
            )
            .one_or_none()
        )
        if obj is None:
            return None
        self.scope.require("receipt", operation_id=operation_id)
        props = obj.json_addl["properties"]
        if props["actor"] != self.scope.principal:
            raise PermissionError("import receipt is unavailable")
        if obj.is_deleted or props["request"] != request:
            raise RevisionConflict("operation identity already used for another import")
        return {"receipt_euid": obj.euid, **props["result"]}

    def receipt(self, binding, operation_id, request, result, targets=()):
        receipt, created = self.claim(
            RECEIPT,
            key("operation", operation_id),
            "Import receipt",
            {"request": request, "result": result, "actor": self.scope.principal},
            internal=True,
        )
        if not created:
            raise RevisionConflict("concurrent receipt conflict")
        self.factory.link_instances(
            self.session, receipt, binding, "uses_adapter", _writer_token=WRITER_TOKEN
        )
        for target in {o.uid: o for o in targets}.values():
            self.factory.link_instances(
                self.session,
                receipt,
                target,
                "import_result",
                _writer_token=WRITER_TOKEN,
            )
        return {"receipt_euid": receipt.euid, **result}

    def writable_template(self, code):
        template = self.factory.template_manager.get_template(
            self.session, code, domain_code=self.scope.domain
        )
        if template is None or template.bstatus != "active" or template.is_singleton:
            raise IngestionError("a current nonsingleton target template is required")
        if (
            template.issuer_app_code != self.scope.owner
            or managed(template)
            or _is_xrf_coordinates(template)
            or is_saved_definition(template)
            or template.category in {"governance", "actor", "reference"}
        ):
            raise PermissionError("target requires its dedicated writer")
        return template

    def _prior_projection(self, state, template, projection_id):
        """Lock the currently recorded projection and its active ownership edge."""
        matches = (
            self.query()
            .add_entity(Edge)
            .join(Edge, Edge.child_instance_uid == Instance.uid)
            .filter(
                Edge.domain_code == self.scope.domain,
                Edge.issuer_app_code == self.scope.owner,
                Edge.tenant_id == self.scope.tenant_id,
                Edge.parent_instance_uid == state.uid,
                Edge.relationship_type == PROJECTION_RELATION,
                Edge.is_deleted.is_(False),
                Instance.is_deleted.is_(False),
                Instance.template_uid == template.uid,
                Instance.identity_key == projection_id,
            )
            .populate_existing()
            .with_for_update(of=(Instance, Edge))
            .limit(2)
            .all()
        )
        if len(matches) != 1:
            raise RevisionConflict("the prior projection is unavailable or ambiguous")
        return matches[0][0]

    def materialize(self, source, row: MappedRow, template, operation_id):
        identity = key("record", source.identity_key, row.record_key, row.mapping_name)
        # The exact native key and target type outlive any selector or file ordering.
        links = sorted(
            (
                link.relationship_type,
                link.direction,
                link.target_mapping,
                link.target_key,
            )
            for link in row.relationships
        )
        fingerprint = token(row.properties, row.units, links)
        signature = {
            "record_key": row.record_key,
            "mapping": row.mapping_name,
            "template": row.template_code,
            "policy": row.change_policy,
            "source_revision": row.source_revision,
            "fingerprint": fingerprint,
            "links": token(links),
            "observed_at": row.observed_at.isoformat(),
        }
        state, first = self.claim(
            RECORD,
            identity,
            row.mapping_name,
            {**signature, "generation": 1},
            internal=True,
        )
        append = row.change_policy == "append_observation"
        if first:
            self.references.attach(
                state,
                ExternalLinkSpec(
                    target=source,
                    relationship_type="record_source",
                    assertion_authority=self.scope.owner,
                    asserted_at=row.observed_at,
                    assertion_provenance=operation_id,
                ),
                expected_source_revision=state.record_revision,
            )
            generation = 1
            changed = True
        else:
            lock_records(self.session, [state])
            previous = state.json_addl["properties"]
            if (
                previous["links"] != signature["links"]
                and row.change_policy == "update_with_history"
            ):
                raise RevisionConflict(
                    "changing mapped links requires an explicit correction"
                )
            changed = version_change(previous, row, fingerprint)
            previous_slot = previous["generation"] if append else 1
            target = self._prior_projection(
                state, template, key("projection", identity, previous_slot)
            )
            # An append retains the previous observation. Its local history
            # must still match before advancing the current generation.
            action = "update" if changed and not append else "retain"
            self.scope.require(action, target=target, row=row)
            require_revision(target, previous["target_revision"])
            generation = previous["generation"] + int(changed)
        if first or (changed and append):
            projection_id = key("projection", identity, generation if append else 1)
            target, created = self.claim(
                row.template_code,
                projection_id,
                row.mapping_name,
                row.properties,
            )
            if not created:
                raise RevisionConflict("an existing object requires explicit adoption")
            self.factory.link_instances(
                self.session,
                state,
                target,
                PROJECTION_RELATION,
                _writer_token=WRITER_TOKEN,
            )
            status = "created"
        else:
            status = "updated" if changed else "unchanged"
        if changed:
            payload = target.json_addl
            merged = {**payload["properties"], **row.properties}
            # Retain the template actions, identity claim and all unmapped local fields.
            units = {
                k: v
                for k, v in payload.get("import_units", {}).items()
                if k not in row.properties
            }
            updated = {**payload, "properties": merged}
            if units or row.units or "import_units" in payload:
                updated["import_units"] = {**units, **row.units}
            replace_json(
                self.session, target, updated, expected_revision=target.record_revision
            )
        if first or changed or previous["source_revision"] != row.source_revision:
            props = {
                **signature,
                "generation": generation,
                "target_revision": target.record_revision,
            }
            apply_guarded_fields(
                self.session,
                state,
                {"json_addl": {**state.json_addl, "properties": props}},
                expected_revision=state.record_revision,
            )
        return target, status

    def link(self, parent, child, relationship):
        if parent.uid == child.uid or is_strict_canonical_edge_type(relationship):
            raise IngestionError(
                "self-links and governed assertions require owner resolution"
            )
        self.scope.require(
            "link", parent=parent, child=child, relationship=relationship
        )
        lock_records(self.session, [parent, child])
        if parent.is_deleted or child.is_deleted:
            raise RevisionConflict("inactive relationship endpoint")
        matches = (
            self.query(Edge)
            .filter_by(
                parent_instance_uid=parent.uid,
                child_instance_uid=child.uid,
                relationship_type=relationship,
            )
            .all()
        )
        if not matches:
            self.factory.link_instances(self.session, parent, child, relationship)
        elif len(matches) != 1 or matches[0].is_deleted:
            raise RevisionConflict("ambiguous or withdrawn relationship")

    def write_rows(self, source: ExternalIdentifierTarget, rows, operation_id):
        targets, counts = {}, Counter()
        templates = {
            code: self.writable_template(code)
            for code in sorted({r.template_code for r in rows})
        }
        # Stable lock order across overlapping imports. A failure aborts this unit.
        for row in sorted(rows, key=lambda item: (item.mapping_name, item.record_key)):
            self.scope.require("write", source=source, row=row)
            target, outcome = self.materialize(
                source, row, templates[row.template_code], operation_id
            )
            targets[row.mapping_name, row.record_key] = target
            counts[outcome] += 1
        for row in rows:
            here = targets[row.mapping_name, row.record_key]
            for edge in row.relationships:
                other = targets[edge.target_mapping, edge.target_key]
                parent, child = (
                    (here, other) if edge.direction == "child" else (other, here)
                )
                self.link(parent, child, edge.relationship_type)
        return targets.values(), dict(counts)
