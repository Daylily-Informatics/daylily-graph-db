"""Template management for TAPDB.

Phase 2 policy:
- DB templates are the runtime source-of-truth
- Core library methods accept an explicit SQLAlchemy Session
- Reuse only the current SQLAlchemy session's identity map
"""

import logging
from pathlib import Path
from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from daylily_tapdb.models.template import generic_template

logger = logging.getLogger(__name__)


def _normalize_domain_code(domain_code: str | None) -> str:
    if domain_code is None:
        raise ValueError("domain_code is required for template lookups")
    normalized = str(domain_code).strip().upper()
    if not normalized:
        raise ValueError("domain_code is required for template lookups")
    return normalized


class TemplateManager:
    """Resolve templates under the active transaction's authenticated owner.

    A UID is local to a target. A shared manager holds no row identifiers and
    never bypasses scope, typed coordinates, visibility or deletion predicates.
    """

    def __init__(self, config_path: Optional[Path] = None):
        """
        Initialize template manager.

        Args:
            config_path: Optional path to template configuration directory
                (used by seeding tooling; DB remains the runtime source-of-truth).
        """
        self.config_path = config_path

    @staticmethod
    def _scoped_query(session: Session, domain_code: str | None):
        domain = _normalize_domain_code(domain_code)
        return (
            session.query(generic_template)
            .filter(
                generic_template.domain_code == domain,
                generic_template.issuer_app_code
                == func.tapdb_current_owner_repo_name(),
            )
            .populate_existing()
        )

    def get_template(
        self,
        session: Session,
        template_code: str,
        *,
        domain_code: Optional[str] = None,
        include_deleted: bool = False,
    ) -> Optional[generic_template]:
        """
        Get a template by its code string.

        Template code format: {category}/{type}/{subtype}/{version}/
        Example: container/plate/fixed-plate-96/1.0/

        Args:
            template_code: Template code string.
            domain_code: Required domain code for the effective identity.
            include_deleted: Include the original binding for exact claim replays.

        Returns:
            The template object, or None if not found.
        """
        # Parse template code
        parts = template_code.strip("/").split("/")
        if len(parts) != 4:
            logger.warning(f"Invalid template code format: {template_code}")
            return None

        category, type_, subtype, version = parts

        query = self._scoped_query(session, domain_code).filter(
            generic_template.category == category,
            generic_template.type == type_,
            generic_template.subtype == subtype,
            generic_template.version == version,
        )
        if not include_deleted:
            query = query.filter(generic_template.is_deleted.is_(False))

        return query.one_or_none()

    def get_template_by_euid(
        self,
        session: Session,
        euid: str,
        *,
        domain_code: Optional[str] = None,
    ) -> Optional[generic_template]:
        """
        Get a template by its EUID.

        Args:
            euid: Exact persisted template EUID.

        Returns:
            The template object, or None if not found.
        """
        return (
            self._scoped_query(session, domain_code)
            .filter(
                generic_template.euid == euid,
                generic_template.is_deleted.is_(False),
            )
            .one_or_none()
        )

    def list_templates(
        self,
        session: Session,
        category: Optional[str] = None,
        type_: Optional[str] = None,
        include_deleted: bool = False,
        domain_code: Optional[str] = None,
    ) -> List[generic_template]:
        """
        List templates with optional filtering.

        Args:
            category: Filter by category.
            type_: Filter by type.
            include_deleted: Include soft-deleted templates.
            domain_code: Required domain code for the effective identity.

        Returns:
            List of matching templates.
        """
        query = self._scoped_query(session, domain_code)

        if not include_deleted:
            query = query.filter(generic_template.is_deleted.is_(False))
        if category:
            query = query.filter(generic_template.category == category)
        if type_:
            query = query.filter(generic_template.type == type_)

        return query.all()

    def template_code_from_template(self, template: generic_template) -> str:
        """
        Generate template code string from a template object.

        Args:
            template: Template object.

        Returns:
            Template code string.
        """
        return (
            f"{template.category}/{template.type}/"
            f"{template.subtype}/{template.version}/"
        )
