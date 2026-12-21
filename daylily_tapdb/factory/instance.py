"""Instance factory for TAPDB."""

import copy
import logging
import re
import unicodedata
import uuid
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import ValidationError
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from daylily_tapdb.issuance import owner_for_session
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.timing import enabled, instrument, phase, timed
from daylily_tapdb.validation.instantiation_layouts import (
    format_validation_error,
    normalize_template_code_str,
    validate_instantiation_layouts,
)

logger = logging.getLogger(__name__)

_SYSTEM_USER_COORDS = ("actor", "user", "system")
_RESERVED_EXTERNAL_REFERENCE_TYPES = {
    ("reference", "external_identifier", "tapdb_object"),
    ("reference", "external_identifier", "opaque"),
}
_EXTERNAL_REFERENCE_WRITER_TOKEN = object()
_CORRECTION_WRITER_TOKEN = object()
_IDENTITY_NAMESPACE_RE = re.compile(r"^[a-z][a-z0-9._/-]*$")


def _instance_model_for_template(template: generic_template) -> type[generic_instance]:
    """Resolve the native mapped class, preserving the optional template hint.

    The existing native contract derives the instance identity from the exact
    template class when the hint is absent. Unknown declared identities never
    become a generic instance.
    """
    discriminator = template.instance_polymorphic_identity
    if discriminator is None:
        discriminator = template.polymorphic_discriminator.replace(
            "_template", "_instance"
        )
    mapper = generic_instance.__mapper__.polymorphic_map.get(discriminator)
    if mapper is None:
        raise ValueError(
            f"Unknown native instance polymorphic identity: {discriminator!r}"
        )
    return mapper.class_


class TemplateVersionError(ValueError):
    """The requested definition cannot be used for a new instance."""


@contextmanager
def _creation_errors():
    """Translate only the allocator's named error. Never expose SQL or row data."""
    try:
        yield
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if getattr(diag, "constraint_name", None) != "tapdb_template_version":
            raise
        raise TemplateVersionError(diag.message_primary) from exc


class SingletonRetiredError(RuntimeError):
    """The lifetime singleton is retired. Its original identity is retained."""

    def __init__(self, instance: generic_instance):
        super().__init__("The singleton for this template and scope is retired")
        self.instance = instance


class IdentityClaimOutcome(str, Enum):
    """Outcome of an exact natural-identity claim."""

    CREATED = "created"
    EXISTING = "existing"


class IdentityScope(str, Enum):
    """Explicit persistence scope for a natural identity claim."""

    GLOBAL = "global"
    TENANT = "tenant"


@dataclass(frozen=True)
class InstanceIdentityClaim:
    """Result of claiming one explicitly scoped typed instance identity."""

    instance: generic_instance
    outcome: IdentityClaimOutcome


@dataclass(frozen=True, slots=True)
class BatchInstance:
    """One explicit object. Batch creation does not expand child layouts."""

    template_code: str
    name: str
    properties: dict[str, Any] | None = None
    tenant_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class BatchLink:
    """Zero-based positions in this batch, never database identifiers."""

    parent_index: int
    child_index: int
    relationship_type: str = "contains"


def validate_identity_key(identity_key: str) -> str:
    """Validate an identity key without trimming, case-folding, or inference."""
    if not isinstance(identity_key, str):
        raise ValueError("identity_key must be a string")
    if len(identity_key) > 512:
        raise ValueError("identity_key must contain at most 512 characters")
    namespace, separator, suffix = identity_key.partition(":")
    if separator != ":" or not _IDENTITY_NAMESPACE_RE.fullmatch(namespace):
        raise ValueError(
            "identity_key must start with a lowercase ASCII namespace followed by ':'"
        )
    if not suffix:
        raise ValueError("identity_key suffix must be non-empty")
    if any(unicodedata.category(character) == "Cc" for character in suffix):
        raise ValueError("identity_key suffix must not contain control characters")
    return identity_key


def _require_active_postgresql_transaction(
    session: Session, operation: str = "natural identity claims"
) -> None:
    bind = session.get_bind()
    dialect = str(getattr(getattr(bind, "dialect", None), "name", "") or "")
    if dialect != "postgresql":
        raise RuntimeError(f"{operation} require PostgreSQL")
    if not session.in_transaction():
        raise RuntimeError(f"{operation} require an active transaction")


def _external_reference_writer_token() -> object:
    """Return the private capability used only by ExternalReferenceService."""

    return _EXTERNAL_REFERENCE_WRITER_TOKEN


def _require_generic_template_write_allowed(
    template: generic_template, *, writer_token: object | None = None
) -> None:
    from daylily_tapdb.ingestion.templates import WRITER_TOKEN, managed

    if managed(template) and writer_token is not WRITER_TOKEN:
        raise PermissionError("ingestion templates require IngestionService")
    if (template.category, template.type, template.subtype, template.version) == (
        "governance",
        "correction_receipt",
        "generic",
        "1.0",
    ) and writer_token is not _CORRECTION_WRITER_TOKEN:
        raise PermissionError("correction receipts require HistoryService")
    coordinates = (
        template.category,
        template.type,
        template.subtype,
    )
    if (
        coordinates in _RESERVED_EXTERNAL_REFERENCE_TYPES
        and writer_token is not _EXTERNAL_REFERENCE_WRITER_TOKEN
    ):
        raise PermissionError(
            "core external-reference templates are writable only through "
            "daylily_tapdb.external_references.ExternalReferenceService"
        )


def _normalize_domain_code(domain_code: Any) -> Optional[str]:
    if domain_code is None:
        return None
    text = str(domain_code).strip().upper()
    return text or None


def _norm_text(value: Any, *, lowercase: bool = False) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text.lower() if lowercase else text


def _parse_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    if text in {"false", "0", "no", "off"}:
        return False
    return default


def materialize_actions(
    session: Session,
    template: generic_template,
    template_manager,
    *,
    domain_code: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Materialize action_imports into action_groups for an instance.

    Reads action definitions from imported action templates and expands them
    into the format expected by ActionDispatcher. Uses canonical group naming:
    {type}_actions.

    Args:
        template: The template to materialize actions from.
        template_manager: TemplateManager for resolving action templates.

    Returns:
        Dictionary of action groups.
    """
    normalized_domain = _normalize_domain_code(domain_code)
    if normalized_domain is None:
        raise ValueError("domain_code is required to materialize template actions")
    action_groups: Dict[str, Any] = {}

    for action_key, template_code in template.json_addl.get(
        "action_imports", {}
    ).items():
        action_tmpl = template_manager.get_template(
            session, template_code, domain_code=normalized_domain
        )
        if action_tmpl is None:
            continue

        definition = action_tmpl.json_addl.get("action_definition")
        if not isinstance(definition, dict) or not definition:
            logger.warning(
                "materialize_actions skipped %s: missing non-empty action_definition",
                template_code,
            )
            continue

        # Canonical group naming: {type}_actions
        group_name = f"{action_tmpl.type}_actions"
        if group_name not in action_groups:
            action_groups[group_name] = {}

        # Runtime identity comes from the resolved template. Each instance
        # owns its mutable action parameters and execution history.
        action_groups[group_name][action_key] = {
            **copy.deepcopy(definition),
            "action_template_uid": action_tmpl.uid,
            "action_template_euid": action_tmpl.euid,
            "action_template_code": template_code,
            "action_executed": "0",
            "executed_datetime": [],
            "action_enabled": "1",
        }

    return action_groups


@dataclass
class _SiblingTemplates:
    """Resolve a repeated child and its imports only within its creation scope."""

    manager: Any
    tenant_id: uuid.UUID | None
    resolved: dict[tuple, generic_template]

    def get_template(self, session: Session, template_code: str, **scope: Any):
        transaction = session.get_nested_transaction() or session.get_transaction()
        if transaction is None:
            return self.manager.get_template(session, template_code, **scope)
        key = (
            transaction,
            owner_for_session(session),
            scope.get("domain_code"),
            self.tenant_id,
            template_code,
        )
        if key in self.resolved:
            return self.resolved[key]
        template = self.manager.get_template(session, template_code, **scope)
        if template is not None:
            self.resolved[key] = template
        return template


class InstanceFactory:
    """
    Factory for creating instances from templates.

    Handles:
    - Instance creation from templates
    - Property merging (template defaults + custom properties)
    - Action materialization
    - Child object creation from instantiation_layouts
    - Cycle detection in recursive instantiation
    """

    # Maximum recursion depth for instantiation_layouts
    MAX_INSTANTIATION_DEPTH = 10

    def __init__(
        self,
        template_manager,
        *,
        domain_code: Optional[str] = None,
    ):
        """
        Initialize instance factory.

        Args:
            template_manager: TemplateManager for template resolution.
            domain_code: Required domain code for template resolution.
        """
        self.template_manager = template_manager
        self.domain_code = _normalize_domain_code(domain_code)

    @property
    def _scope_kwargs(self) -> Dict[str, str]:
        """Domain scope kwargs for get_template calls."""
        kw: Dict[str, str] = {}
        if self.domain_code is not None:
            kw["domain_code"] = self.domain_code
        return kw

    @_creation_errors()
    def create_instance(
        self,
        session: Session,
        template_code: str,
        name: str,
        properties: Optional[Dict[str, Any]] = None,
        create_children: bool = True,
        _depth: int = 0,
        _visited: Optional[set] = None,
        tenant_id: Optional[uuid.UUID] = None,
    ) -> generic_instance:
        """
        Create an instance from a template.

        Args:
            template_code: Template code string.
            name: Name for the new instance.
            properties: Custom properties to merge with template defaults.
            create_children: Whether to create child objects from instantiation_layouts.
            _depth: Internal recursion depth tracker.
            _visited: Internal visited set for cycle detection.
            tenant_id: Optional tenant UUID; if provided, persists only to the
                canonical generic_instance.tenant_id column.

        Returns:
            The created instance.

        Raises:
            ValueError: If template not found, max depth exceeded, or cycle detected.
        """
        return self._create_instance(
            session=session,
            template_code=template_code,
            name=name,
            properties=properties,
            create_children=create_children,
            _depth=_depth,
            _visited=_visited,
            tenant_id=tenant_id,
            sibling_templates=None,
        )

    @timed("factory.create_batch")
    @_creation_errors()
    def create_batch(
        self,
        session: Session,
        instances: Sequence[BatchInstance],
        links: Sequence[BatchLink] = (),
    ) -> tuple[list[generic_instance], list[generic_instance_lineage]]:
        """Create explicit objects and their links in input order in one savepoint.

        The caller owns the transaction. As with any SQLAlchemy savepoint,
        unrelated pending work is flushed before entering the savepoint.
        Template reuse lasts only for this call and its authorization scope.
        """
        _require_active_postgresql_transaction(session, "batch writes")
        nodes, edges = tuple(instances), tuple(links)
        if not nodes or any(not isinstance(item, BatchInstance) for item in nodes):
            raise ValueError("instances must contain one or more BatchInstance objects")
        for edge in edges:
            if not isinstance(edge, BatchLink):
                raise ValueError("links must contain BatchLink objects")
            for index in (edge.parent_index, edge.child_index):
                if type(index) is not int or not 0 <= index < len(nodes):
                    raise ValueError("BatchLink endpoint must index this batch")
        # Tracing may have started *inside* a caller-owned transaction.
        if enabled():
            instrument(session.connection())
        resolved: dict[tuple, generic_template] = {}
        with session.begin_nested(), session.no_autoflush:
            created = [
                self._create_instance(
                    session=session,
                    template_code=item.template_code,
                    name=item.name,
                    properties=item.properties,
                    create_children=False,
                    _depth=0,
                    _visited=None,
                    tenant_id=item.tenant_id,
                    sibling_templates=resolved,
                    defer_flush=True,
                )
                for item in nodes
            ]
            with phase("factory.flush_instances", batch_size=len(created)):
                session.flush()
            relations = [
                self._create_lineage(
                    session,
                    created[link.parent_index],
                    created[link.child_index],
                    link.relationship_type,
                    defer_flush=True,
                )
                for link in edges
            ]
            if relations:
                with phase("factory.flush_links", batch_size=len(relations)):
                    session.flush()
        return created, relations

    def _create_instance(
        self,
        *,
        session: Session,
        template_code: str,
        name: str,
        create_children: bool,
        _depth: int,
        _visited: Optional[set],
        tenant_id: Optional[uuid.UUID],
        sibling_templates: dict[tuple, generic_template] | None,
        properties: Optional[Dict[str, Any]] = None,
        defer_flush: bool = False,
    ) -> generic_instance:
        template_code = normalize_template_code_str(template_code)

        # Initialize visited set on first call
        if _visited is None:
            _visited = set()

        # Check recursion depth
        if _depth > self.MAX_INSTANTIATION_DEPTH:
            max_d = self.MAX_INSTANTIATION_DEPTH
            raise ValueError(
                f"Maximum instantiation depth ({max_d})"
                " exceeded. Check for cycles in"
                " instantiation_layouts."
            )

        # Check for cycles
        if template_code in _visited:
            raise ValueError(
                f"Cycle detected in instantiation_layouts: {template_code} "
                f"already visited in this instantiation chain."
            )
        _visited.add(template_code)

        # Only template lookups are shared. Every child gets independent
        # action arguments and execution history, including nested parameters.
        manager = self.template_manager
        if sibling_templates is not None:
            manager = _SiblingTemplates(manager, tenant_id, sibling_templates)
        with phase("factory.resolve_template"):
            template = manager.get_template(
                session, template_code, **self._scope_kwargs
            )
        if not template:
            raise ValueError(f"Template not found: {template_code}")
        _require_generic_template_write_allowed(template)
        json_addl = self._build_json_addl(session, template, properties, manager)
        self._normalize_system_user_json_addl(template, json_addl)

        # Create instance
        instance_model = _instance_model_for_template(template)
        instance = instance_model(
            name=name,
            tenant_id=tenant_id,
            category=template.category,
            type=template.type,
            subtype=template.subtype,
            version=template.version,
            template_uid=template.uid,
            json_addl=json_addl,
            bstatus=template.json_addl.get("default_status", "created"),
            is_singleton=bool(template.is_singleton),
        )

        session.add(instance)
        if not defer_flush:
            with phase("factory.flush_instances", batch_size=1):
                session.flush()  # Get ID/EUID assigned

        # Create children if requested
        if create_children and "instantiation_layouts" in template.json_addl:
            self._create_children(session, instance, template, _depth, _visited.copy())

        return instance

    @_creation_errors()
    def claim_instance_by_identity(
        self,
        session: Session,
        *,
        template_code: str,
        identity_key: str,
        name: str,
        scope: IdentityScope,
        tenant_id: Optional[uuid.UUID] = None,
        properties: Optional[Dict[str, Any]] = None,
        command_evidence: Optional[Dict[str, Any]] = None,
        create_children: bool = False,
        _writer_token: object | None = None,
    ) -> InstanceIdentityClaim:
        """Atomically create or replay an explicitly scoped natural identity claim.

        The attempted insert is isolated in a nested savepoint. This method
        never commits or rolls back the caller's outer transaction.
        """
        _require_active_postgresql_transaction(session)
        validated_key = validate_identity_key(identity_key)
        if not isinstance(scope, IdentityScope):
            raise ValueError(
                "scope must be IdentityScope.GLOBAL or IdentityScope.TENANT"
            )
        if scope is IdentityScope.GLOBAL:
            if tenant_id is not None:
                raise ValueError("GLOBAL identity scope forbids tenant_id")
            persisted_tenant_id = None
        else:
            if not isinstance(tenant_id, uuid.UUID):
                raise ValueError("TENANT identity scope requires a tenant UUID")
            persisted_tenant_id = tenant_id
        if self.domain_code is None:
            raise ValueError("domain_code is required for natural identity claims")

        normalized_template_code = normalize_template_code_str(template_code)
        template = self.template_manager.get_template(
            session,
            normalized_template_code,
            include_deleted=True,
            **self._scope_kwargs,
        )
        if template is None:
            raise ValueError(f"Template not found: {normalized_template_code}")
        _require_generic_template_write_allowed(template, writer_token=_writer_token)

        # A committed replay must not invoke the allocation trigger. The
        # partial unique index still arbitrates concurrent first claims.
        lookup = (
            select(generic_instance)
            .where(
                generic_instance.domain_code == func.tapdb_current_domain_code(),
                generic_instance.issuer_app_code
                == func.tapdb_current_owner_repo_name(),
                generic_instance.template_uid == template.uid,
                generic_instance.identity_key == validated_key,
                generic_instance.tenant_id == persisted_tenant_id,
            )
            .execution_options(populate_existing=True)
        )
        existing = session.execute(lookup).scalar_one_or_none()
        if existing is not None:
            return InstanceIdentityClaim(existing, IdentityClaimOutcome.EXISTING)

        json_addl = self._build_json_addl(
            session, template, properties, self.template_manager
        )
        self._normalize_system_user_json_addl(template, json_addl)
        json_addl["identity_claim"] = {
            "scope": scope.value,
            "tenant_id": (
                str(persisted_tenant_id) if persisted_tenant_id is not None else None
            ),
            "command_evidence": copy.deepcopy(command_evidence or {}),
            "create_children": bool(create_children),
        }
        discriminator = _instance_model_for_template(
            template
        ).__mapper__.polymorphic_identity
        expected = {
            "name": name,
            "tenant_id": persisted_tenant_id,
            "polymorphic_discriminator": discriminator,
            "category": template.category,
            "type": template.type,
            "subtype": template.subtype,
            "version": template.version,
            "template_uid": template.uid,
            "identity_key": validated_key,
            "json_addl": json_addl,
            "bstatus": template.json_addl.get("default_status", "created"),
            "is_singleton": bool(template.is_singleton),
        }

        index_elements = [
            "domain_code",
            "issuer_app_code",
            "template_uid",
            "identity_key",
        ]
        if scope is IdentityScope.GLOBAL:
            index_where = and_(
                generic_instance.identity_key.is_not(None),
                generic_instance.tenant_id.is_(None),
            )
        else:
            index_elements.insert(2, "tenant_id")
            index_where = and_(
                generic_instance.identity_key.is_not(None),
                generic_instance.tenant_id.is_not(None),
            )
        statement = (
            pg_insert(generic_instance.__table__)
            .values(**expected)
            .on_conflict_do_nothing(
                index_elements=index_elements,
                index_where=index_where,
            )
            .returning(*generic_instance.__table__.c)
        )
        # PostgreSQL returns the inserted row including the trigger-assigned
        # identity. Hydrate the mapped subclass without a second lookup.
        returning = select(generic_instance).from_statement(statement)
        with session.begin_nested():
            instance = session.execute(returning).scalar_one_or_none()
            if instance is not None:
                if create_children:
                    self._create_children(
                        session, instance, template, 0, {normalized_template_code}
                    )
                return InstanceIdentityClaim(instance, IdentityClaimOutcome.CREATED)

        instance = session.execute(lookup).scalar_one_or_none()
        if instance is None:
            raise RuntimeError(
                "natural identity conflict winner disappeared before replay lookup"
            )

        return InstanceIdentityClaim(instance, IdentityClaimOutcome.EXISTING)

    def _normalize_system_user_json_addl(
        self, template: generic_template, json_addl: Dict[str, Any]
    ) -> None:
        """Normalize actor/user/system payload shape for auth/user-store compatibility."""
        if (
            template.category,
            template.type,
            template.subtype,
        ) != _SYSTEM_USER_COORDS:
            return

        props = json_addl.get("properties")
        if not isinstance(props, dict):
            props = {}
            json_addl["properties"] = props

        def _pick(key: str) -> Any:
            top = json_addl.get(key)
            if top is not None and str(top).strip():
                return top
            return props.get(key)

        login_identifier = _norm_text(_pick("login_identifier"), lowercase=True)
        email = _norm_text(_pick("email"), lowercase=True)
        cognito_username = _norm_text(_pick("cognito_username"), lowercase=True)
        if not login_identifier:
            login_identifier = email or cognito_username
        if not login_identifier:
            raise ValueError(
                "system_user requires a non-empty login_identifier "
                "(or email/cognito_username)."
            )

        role = (_norm_text(_pick("role"), lowercase=True) or "user").lower()
        if role not in {"admin", "user"}:
            raise ValueError("system_user role must be 'admin' or 'user'.")

        normalized = {
            "login_identifier": login_identifier,
            "email": email or "",
            "display_name": _norm_text(_pick("display_name")) or "",
            "role": role,
            "is_active": _parse_bool(_pick("is_active"), default=True),
            "require_password_change": _parse_bool(
                _pick("require_password_change"), default=False
            ),
            "password_hash": _norm_text(_pick("password_hash")),
            "last_login_dt": _norm_text(_pick("last_login_dt")),
            "cognito_username": cognito_username or "",
        }

        # Keep both top-level keys (used by auth/user-store SQL and unique index)
        # and nested properties (used by generic template rendering/edit flows).
        for key, value in normalized.items():
            json_addl[key] = value
            props[key] = value

    def _build_json_addl(
        self,
        session: Session,
        template: generic_template,
        properties: Optional[Dict[str, Any]],
        template_manager: Any,
    ) -> Dict[str, Any]:
        """
        Build json_addl for a new instance.

        Merges template defaults with custom properties and materializes actions.

        Args:
            template: Source template.
            properties: Custom properties to merge.
            template_manager: Resolver scoped to the current operation.

        Returns:
            Complete json_addl dictionary.
        """
        json_addl = {
            "properties": copy.deepcopy(template.json_addl.get("properties", {})),
            "action_groups": materialize_actions(
                session, template, template_manager, **self._scope_kwargs
            ),
            "audit_log": [],
        }

        # Merge custom properties
        if properties:
            json_addl["properties"].update(copy.deepcopy(properties))

        return json_addl

    def _create_children(
        self,
        session: Session,
        parent: generic_instance,
        template: generic_template,
        depth: int,
        visited: set,
    ):
        """
        Create child instances from instantiation_layouts.

        Args:
            parent: Parent instance.
            template: Parent's template.
            depth: Current recursion depth.
            visited: Set of visited template codes.
        """
        raw_layouts = template.json_addl.get("instantiation_layouts", [])
        try:
            layouts = validate_instantiation_layouts(raw_layouts)
        except ValidationError as e:
            raise ValueError(
                f"Invalid instantiation_layouts: {format_validation_error(e)}"
            ) from e

        if not layouts:
            return

        for layout_index, layout in enumerate(layouts):
            relationship_type = layout.relationship_type
            layout_name_pattern = layout.name_pattern

            for child_index, child in enumerate(layout.child_templates):
                root = child.root
                if isinstance(root, str):
                    child_template_code = root
                    count = 1
                    name_pattern = layout_name_pattern
                    child_overrides: dict[str, Any] = {}
                else:
                    child_template_code = root.template_code
                    count = root.count
                    name_pattern = root.name_pattern or layout_name_pattern
                    child_overrides = dict(getattr(root, "model_extra", {}) or {})

                child_template_code = self._resolve_template_code_pattern(
                    session, child_template_code
                )

                if not name_pattern:
                    override_json = child_overrides.get("json_addl")
                    if isinstance(override_json, dict):
                        properties = override_json.get("properties")
                        if isinstance(properties, dict):
                            candidate_name = _norm_text(properties.get("name"))
                            if candidate_name:
                                name_pattern = candidate_name

                # child_template_code is validated as category/type/subtype/version
                child_subtype = child_template_code.split("/")[2]
                name_pattern = name_pattern or "{parent_name}_{child_subtype}_{index}"

                sibling_templates: dict[tuple, generic_template] | None = (
                    {} if count > 1 else None
                )
                for i in range(count):
                    child_name = name_pattern.format(
                        parent_name=parent.name,
                        parent_euid=parent.euid,
                        index=i + 1,
                        layout_index=layout_index,
                        child_index=child_index,
                        child_subtype=child_subtype,
                        child_template_code=child_template_code,
                    )

                    child_obj = self._create_instance(
                        session=session,
                        template_code=child_template_code,
                        name=child_name,
                        create_children=True,
                        _depth=depth + 1,
                        _visited=visited.copy(),
                        tenant_id=getattr(parent, "tenant_id", None),
                        sibling_templates=sibling_templates,
                    )

                    override_json = child_overrides.get("json_addl")
                    if isinstance(override_json, dict):
                        payload = dict(getattr(child_obj, "json_addl", {}) or {})
                        payload.update(copy.deepcopy(override_json))
                        child_obj.json_addl = payload
                        session.flush()

                    self._create_lineage(session, parent, child_obj, relationship_type)

    def _resolve_template_code_pattern(
        self, session: Session, template_code: str
    ) -> str:
        """Resolve wildcard template-code patterns against seeded templates."""

        normalized = normalize_template_code_str(str(template_code or ""))
        if "*" not in normalized:
            return f"{normalized}/"

        if self.domain_code is None:
            raise ValueError("domain_code is required to resolve template patterns")

        parts = [part for part in normalized.split("/") if part]
        if len(parts) != 4:
            raise ValueError(f"Invalid child template pattern: {template_code!r}")

        category, type_name, subtype, version = parts
        query = session.query(generic_template).filter(
            generic_template.is_deleted.is_(False),
            generic_template.domain_code == self.domain_code,
            generic_template.issuer_app_code == func.tapdb_current_owner_repo_name(),
        )
        if category != "*":
            query = query.filter(generic_template.category == category)
        if type_name != "*":
            query = query.filter(generic_template.type == type_name)
        if subtype != "*":
            query = query.filter(generic_template.subtype == subtype)
        if version != "*":
            query = query.filter(generic_template.version == version)

        # A second match already proves ambiguity. Do not collect or sort
        # an entire catalog to decide whether a wildcard is usable.
        matches = query.limit(2).all()
        if len(matches) != 1:
            raise ValueError(
                "Template pattern must resolve to exactly one seeded template: "
                f"{template_code!r} -> {'multiple' if matches else 'no'} matches"
            )

        match = matches[0]
        return f"{match.category}/{match.type}/{match.subtype}/{match.version}/"

    def _create_lineage(
        self,
        session: Session,
        parent: generic_instance,
        child: generic_instance,
        relationship_type: str = "contains",
        *,
        defer_flush: bool = False,
    ) -> generic_instance_lineage:
        """
        Create a lineage relationship between two instances.

        Args:
            parent: Parent instance.
            child: Child instance.
            relationship_type: Type of relationship.

        Returns:
            The created lineage record.
        """
        # A shared global parent does not make its private child relationship
        # global. The database still authorizes both endpoints and this scope.
        parent_tenant = getattr(parent, "tenant_id", None)
        lineage_tenant = (
            parent_tenant
            if parent_tenant is not None
            else getattr(child, "tenant_id", None)
        )
        lineage = generic_instance_lineage(
            name=f"{parent.euid}->{child.euid}",
            tenant_id=lineage_tenant,
            polymorphic_discriminator="generic_instance_lineage",
            category="generic",
            type="lineage",
            subtype="instance_lineage",
            version="1.0.0",
            bstatus="active",
            parent_instance_uid=parent.uid,
            child_instance_uid=child.uid,
            relationship_type=relationship_type,
            parent_type=parent.polymorphic_discriminator,
            child_type=child.polymorphic_discriminator,
        )

        session.add(lineage)
        if not defer_flush:
            with phase("factory.flush_links", batch_size=1):
                session.flush()

        return lineage

    def link_instances(
        self,
        session: Session,
        parent: generic_instance,
        child: generic_instance,
        relationship_type: str = "generic",
        *,
        _writer_token: object | None = None,
    ) -> generic_instance_lineage:
        """
        Create a lineage link between two existing instances.

        Args:
            parent: Parent instance.
            child: Child instance.
            relationship_type: Type of relationship.

        Returns:
            The created lineage record.
        """
        from daylily_tapdb.ingestion.templates import WRITER_TOKEN, managed

        if (managed(parent) or managed(child)) and _writer_token is not WRITER_TOKEN:
            raise PermissionError("ingestion lineage requires IngestionService")
        return self._create_lineage(session, parent, child, relationship_type)

    @_creation_errors()
    def get_or_create_singleton_instance(
        self,
        session: Session,
        template_code: str,
        name: str,
        properties: Optional[Dict[str, Any]] = None,
        create_children: bool = True,
        *,
        tenant_id: Optional[uuid.UUID] = None,
    ) -> generic_instance:
        """Claim one lifetime singleton in this template, owner and tenant scope.

        Retiring the singleton never releases its identity. On a concurrent
        insert the unique index selects the winner and only that caller creates
        children. The caller owns the transaction, including serialization retry.
        """
        code = normalize_template_code_str(template_code)
        template = self.template_manager.get_template(
            session, code, include_deleted=True, **self._scope_kwargs
        )
        if template is None:
            raise ValueError(f"Template not found: {code}")
        if not bool(template.is_singleton):
            raise ValueError(f"Template is not singleton: {code}")
        _require_generic_template_write_allowed(template)
        _require_active_postgresql_transaction(session)
        if tenant_id is not None and not isinstance(tenant_id, uuid.UUID):
            raise ValueError("tenant_id must be a UUID or None for a global singleton")

        key = ["domain_code", "issuer_app_code", "template_uid"]
        if tenant_id is not None:
            key.append("tenant_id")
        predicate = and_(
            generic_instance.is_singleton == True,  # noqa: E712 - partial index predicate
            generic_instance.tenant_id.is_(None)
            if tenant_id is None
            else generic_instance.tenant_id.is_not(None),
        )
        lookup = (
            select(generic_instance)
            .where(
                predicate,
                generic_instance.domain_code == self.domain_code,
                generic_instance.issuer_app_code
                == func.tapdb_current_owner_repo_name(),
                generic_instance.template_uid == template.uid,
                generic_instance.tenant_id == tenant_id,
            )
            .execution_options(populate_existing=True)
        )

        def current() -> generic_instance | None:
            row = session.execute(lookup).scalar_one_or_none()
            if row is not None and row.is_deleted:
                raise SingletonRetiredError(row)
            return row

        existing = current()
        if existing is not None:
            return existing
        payload = self._build_json_addl(
            session, template, properties, self.template_manager
        )
        self._normalize_system_user_json_addl(template, payload)
        model = _instance_model_for_template(template)
        claim = (
            pg_insert(generic_instance.__table__)
            .values(
                name=name,
                tenant_id=tenant_id,
                polymorphic_discriminator=model.__mapper__.polymorphic_identity,
                category=template.category,
                type=template.type,
                subtype=template.subtype,
                version=template.version,
                template_uid=template.uid,
                json_addl=payload,
                bstatus=template.json_addl.get("default_status", "created"),
                is_singleton=True,
            )
            .on_conflict_do_nothing(index_elements=key, index_where=predicate)
            .returning(generic_instance.uid)
        )
        # A failed layout must not leave a lifetime singleton with only some
        # children when a caller catches the error and commits unrelated work.
        has_layout = create_children and "instantiation_layouts" in template.json_addl
        with session.begin_nested() if has_layout else nullcontext():
            inserted = session.execute(claim).scalar_one_or_none()
            instance = current()
            if instance is None:
                raise RuntimeError(
                    "The singleton claim is not visible in this transaction"
                )
            if inserted is not None and create_children:
                self._create_children(session, instance, template, 0, {code})
            return instance
