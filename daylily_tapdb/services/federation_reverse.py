"""Batch reverse lookup of typed TapDB-object assertions in one owner."""

from __future__ import annotations

import hashlib
import json
from functools import cached_property
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session, aliased, joinedload

from daylily_tapdb.euid import binding_spec_version
from daylily_tapdb.external_references import (
    TapDBObjectTarget,
    _canonical_xrf_filter,
    _projection,
    _target_template_version,
)
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.services.combined_search import _after, _exact, _position_key


class ReverseTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    target_service_id: str
    target_object_euid: str
    target_euid_spec_version: str

    @cached_property
    def coordinates(self) -> tuple[str, str]:
        target = TapDBObjectTarget(**self.model_dump())
        return target.identity_key, _target_template_version(target)


class ReverseReferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    targets: list[ReverseTarget] = Field(min_length=1, max_length=100)
    relationship_type: str | None = Field(default=None, min_length=1, max_length=128)
    assertion_authority: str | None = Field(default=None, min_length=1, max_length=256)
    limit: int = Field(default=50, ge=1, le=100)
    max_edges: int = Field(default=500, ge=1, le=5000)
    cursor: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("relationship_type", "assertion_authority")
    @classmethod
    def exact_filter(cls, value: str | None) -> str | None:
        return None if value is None else _exact(value)

    @model_validator(mode="after")
    def distinct_bindings(self):
        keys = [target.coordinates[0] for target in self.targets]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate or contradictory target binding")
        return self


def reverse_references(
    session: Session,
    *,
    request: ReverseReferenceRequest,
    service_name: str,
    principal: str,
    tenant_scope: frozenset[str | None] | None = None,
) -> dict[str, Any]:
    """One bounded revision scan, then one page hydration in the same RLS snapshot."""
    if not principal or not service_name:
        raise ValueError("authenticated principal and service are required")
    edge = generic_instance_lineage
    source = aliased(generic_instance, name="local_source")
    reference = aliased(generic_instance, name="local_xrf")
    props = edge.json_addl["properties"]
    primary = select(func.tapdb_current_tenant_id()).scalar_subquery()
    allowed = source.tenant_id.is_not_distinct_from(primary)
    if tenant_scope is not None:
        allowed = source.tenant_id.in_([t for t in tenant_scope if t is not None])
        if None in tenant_scope:
            allowed = or_(allowed, source.tenant_id.is_(None))
    conditions = [
        allowed,
        edge.tenant_id.is_not_distinct_from(source.tenant_id),
        reference.tenant_id.is_(None),
        _canonical_xrf_filter(reference),
        reference.subtype == "tapdb_object",
        tuple_(reference.identity_key, reference.version).in_(
            [target.coordinates for target in request.targets]
        ),
        props["approved_global_link"].as_boolean().is_(True),
    ]
    for model in (source, reference, edge):
        conditions.extend(
            (
                model.is_deleted.is_(False),
                model.domain_code
                == select(func.tapdb_current_domain_code()).scalar_subquery(),
                model.issuer_app_code
                == select(func.tapdb_current_owner_repo_name()).scalar_subquery(),
            )
        )
    if request.relationship_type is not None:
        conditions.append(edge.relationship_type == request.relationship_type)
    if request.assertion_authority is not None:
        conditions.append(
            props["assertion_authority"].as_string() == request.assertion_authority
        )

    def scoped(*columns):
        return (
            select(*columns)
            .select_from(edge)
            .join(source, source.uid == edge.parent_instance_uid)
            .join(reference, reference.uid == edge.child_instance_uid)
            .where(*conditions)
            .order_by(edge.uid)
        )

    key = _position_key(
        [
            "dag:reverse:v1",
            service_name,
            principal,
            None if tenant_scope is None else sorted(t or "" for t in tenant_scope),
            request.model_dump(exclude={"cursor"}),
        ]
    )
    with session.no_autoflush:
        rows = session.execute(
            scoped(
                edge.uid,
                edge.record_revision,
                source.uid,
                source.record_revision,
                reference.uid,
                reference.record_revision,
            ).limit(request.max_edges + 1)
        ).all()
        truncated = len(rows) > request.max_edges
        revisions = [tuple(row) for row in rows[: request.max_edges]]
        revision = hashlib.sha256(
            json.dumps([revisions, truncated], separators=(",", ":")).encode()
        ).hexdigest()
        after = _after(request.cursor, key, revision)
        page = [row[0] for row in revisions if row[0] > after]
        ids = page[: request.limit]
        items = []
        if ids:
            details = (
                scoped(
                    edge,
                    reference,
                    source.euid,
                    source.euid_spec_version,
                    source.record_revision,
                )
                .where(edge.uid.in_(ids))
                .options(joinedload(reference.parent_template))
            )
            for lineage, xrf, euid, spec, record_revision in session.execute(details):
                _, assertion = _projection(lineage, xrf)
                items.append(
                    {
                        **assertion,
                        "source_service_id": service_name,
                        "source_euid": euid,
                        "source_euid_spec_version": binding_spec_version(spec),
                        "source_revision": record_revision,
                        "lineage_revision": lineage.record_revision,
                        "external_reference_revision": xrf.record_revision,
                    }
                )
    more = len(page) > request.limit
    return {
        "meta": {
            "contract": "dag:reverse:v1",
            "service_id": service_name,
            "owner_revision": revision,
            "truncated": truncated,
            "truncation_reason": "max_edges" if truncated else None,
        },
        "items": items,
        "page": {
            "limit": request.limit,
            "returned": len(items),
            "next_cursor": f"v2.{key}.{revision}.{ids[-1]}" if more else None,
        },
    }
