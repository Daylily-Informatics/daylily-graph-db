"""Read-only template catalog, authoring and creation inputs."""

from __future__ import annotations

from typing import Any

from daylily_tapdb.euid import exact_euid_key
from daylily_tapdb.external_references import _is_xrf_coordinates
from daylily_tapdb.factory.instance import _instance_model_for_template
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.services.saved_queries import is_saved_definition
from daylily_tapdb.validation.governance import normalize_validator_ref


def _record_to_dict(obj: Any, record_type: str) -> dict[str, Any]:
    return {
        "uid": getattr(obj, "uid", None),
        "record_revision": getattr(obj, "record_revision", None),
        "euid": getattr(obj, "euid", None),
        "record_type": record_type,
        "name": getattr(obj, "name", None),
        "category": getattr(obj, "category", None),
        "type": getattr(obj, "type", None),
        "subtype": getattr(obj, "subtype", None),
        "version": getattr(obj, "version", None),
        "bstatus": getattr(obj, "bstatus", None),
        "json_addl": getattr(obj, "json_addl", None),
        "created_dt": getattr(obj, "created_dt", None),
        "modified_dt": getattr(obj, "modified_dt", None),
    }


def _template_code(template: Any) -> str:
    return f"{template.category}/{template.type}/{template.subtype}/{template.version}/"


def _template_row(template: generic_template) -> dict[str, Any]:
    return {
        "uid": template.uid,
        "euid": template.euid,
        "name": template.name,
        "category": template.category,
        "type": template.type,
        "subtype": template.subtype,
        "version": template.version,
        "instance_prefix": template.instance_prefix,
        "validator_ref": normalize_validator_ref(
            getattr(template, "validator_ref", None)
        ),
        "bstatus": template.bstatus,
        "code": _template_code(template),
        "manual_create_allowed": not (
            _is_xrf_coordinates(template) or is_saved_definition(template)
        ),
    }


def _template_seed_pack(template: generic_template) -> dict[str, Any]:
    return {
        "templates": [
            {
                "name": template.name,
                "polymorphic_discriminator": getattr(
                    template, "polymorphic_discriminator", "generic_template"
                ),
                "category": template.category,
                "type": template.type,
                "subtype": template.subtype,
                "version": template.version,
                "instance_prefix": template.instance_prefix,
                "instance_polymorphic_identity": _instance_model_for_template(
                    template
                ).__mapper__.polymorphic_identity,
                "validator_ref": normalize_validator_ref(
                    getattr(template, "validator_ref", None)
                ),
                "json_addl": template.json_addl or {},
                "json_addl_schema": template.json_addl_schema,
                "bstatus": template.bstatus,
                "is_singleton": template.is_singleton,
            }
        ]
    }


def _example_template_pack(*, instance_prefix: str) -> dict[str, Any]:
    """Visible authoring starter; canonical mode requires an explicit prefix."""
    return {
        "templates": [
            {
                "name": "New Template",
                "polymorphic_discriminator": "generic_template",
                "category": "object",
                "type": "generic",
                "subtype": "generic",
                "version": "1.0",
                "instance_prefix": instance_prefix,
                "instance_polymorphic_identity": "generic_instance",
                "json_addl": {"properties": {}, "instantiation_layouts": []},
            }
        ],
    }


def template_catalog(session: Any, *, category: str = "") -> dict[str, Any]:
    """Return the first 500 active templates in coordinate order."""
    query = session.query(generic_template).filter_by(is_deleted=False)
    if category:
        query = query.filter_by(category=category)
    items = (
        query.order_by(
            generic_template.category,
            generic_template.type,
            generic_template.subtype,
            generic_template.version,
            generic_template.uid,
        )
        .limit(501)
        .all()
    )
    return {
        "items": [_template_row(item) for item in items[:500]],
        "category": category,
        "truncated": len(items) > 500,
    }


def _active_template(session: Any, euid: str, label: str) -> generic_template:
    template = (
        session.query(generic_template)
        .filter_by(euid=exact_euid_key(euid), is_deleted=False)
        .one_or_none()
    )
    if template is None:
        raise LookupError(f"{label} not found: {euid}")
    return template


def seed_template_pack(session: Any, *, seed_euid: str) -> dict[str, Any]:
    """Return authoring inputs from an existing visible template."""
    template = _active_template(session, seed_euid, "Template seed")
    return {
        "payload": _template_seed_pack(template),
        "seed_template": _template_row(template),
    }


def creation_template(session: Any, *, template_euid: str) -> dict[str, Any]:
    """Return inputs for a generic create operation without creating anything."""
    template = _active_template(session, template_euid, "Template")
    if _is_xrf_coordinates(template) or is_saved_definition(template):
        raise PermissionError("This template requires its dedicated native API")
    return {
        "template": _record_to_dict(template, "template"),
        "template_code": _template_code(template),
    }
