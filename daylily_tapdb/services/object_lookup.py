"""Reusable exact-object lookup helpers."""

from __future__ import annotations

from typing import Any

from daylily_tapdb.euid import binding_spec_version, exact_euid_key, parse_euid
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.models.template import generic_template


def find_object_by_euid(session: Any, euid: str) -> tuple[Any | None, str | None]:
    """Resolve one active, visible binding. Never choose among collisions."""
    if not euid:
        return None, None
    exact_euid_key(euid)
    match: tuple[Any, str] | None = None
    for kind, model in (
        ("template", generic_template),
        ("instance", generic_instance),
        ("lineage", generic_instance_lineage),
    ):
        row = session.query(model).filter_by(euid=euid, is_deleted=False).one_or_none()
        if row is not None:
            if match is not None:
                raise RuntimeError("euid selector is ambiguous across record types")
            match = row, kind
    if match is None:
        return None, None
    row, kind = match
    parse_euid(row.euid, spec_version=binding_spec_version(row.euid_spec_version))
    return row, kind
