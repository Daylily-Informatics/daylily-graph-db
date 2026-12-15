"""
daylily-tapdb: Templated Abstract Polymorphic Database Library

A reusable library for building template-driven database applications
with PostgreSQL and SQLAlchemy.

Example:
    from pathlib import Path

    from daylily_tapdb import TAPDBConnection, TemplateManager, InstanceFactory
    from daylily_tapdb.security_context import Attribution
    from uuid import uuid4
    from daylily_tapdb.cli.db_config import get_db_config

    # Connect using an explicit TapDB target config.
    config_path = Path("/abs/path/to/tapdb-config.yaml")
    cfg = get_db_config(config_path=config_path)
    db = TAPDBConnection(
        db_hostname=f"{cfg['host']}:{cfg['port']}",
        db_user=cfg["user"],
        db_pass=cfg["password"],
        db_name=cfg["database"],
        engine_type=cfg["engine_type"],
        schema_name=cfg["schema_name"],
        domain_code=cfg["domain_code"],
        owner_repo_name=cfg["owner_repo_name"],
        issuance_profile=cfg["issuance_profile"],
        app_username="my_app",
        config_identity=str(config_path),
        attribution=Attribution("service", "my_app", "operator-import",
            "my_app", str(uuid4()), str(uuid4())),
    )

    templates = TemplateManager()
    factory = InstanceFactory(templates, domain_code=cfg["domain_code"])

    with db.session_scope(commit=True) as session:
        user = factory.create_instance(
            session=session,
            template_code="actor/user/system/1.0/",
            name="alice",
        )

Note:
    ``engine_type``, ``app_username``, ``domain_code``, ``owner_repo_name``, and
    ``config_identity`` are all required by PostgreSQL ``TAPDBConnection``
    sessions; every target value comes from one explicit absolute config.

    The package bundles only the twelve substrate templates documented in
    ``docs/template-authoring.md``, including the two canonical external
    reference templates. Application-domain packs are supplied externally and
    seeded via ``tapdb db data seed``.
"""

try:
    from daylily_tapdb._version import __version__
except ImportError:
    __version__ = "0.0.0.dev0"
from daylily_tapdb.actions import ActionDispatcher
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.euid import EUIDConfig
from daylily_tapdb.execution import ExecutionConfig
from daylily_tapdb.factory import (
    BatchInstance,
    BatchLink,
    IdentityScope,
    InstanceFactory,
)
from daylily_tapdb.lineage import (
    LineageQueryProxy,
    get_child_lineages,
    get_parent_lineages,
    resolve_child_instance,
    resolve_parent_instance,
)
from daylily_tapdb.models.base import Base, tapdb_core
from daylily_tapdb.models.instance import (
    action_instance,
    actor_instance,
    container_instance,
    content_instance,
    data_instance,
    equipment_instance,
    file_instance,
    generic_instance,
    health_event_instance,
    subject_instance,
    test_requisition_instance,
    workflow_instance,
    workflow_step_instance,
)
from daylily_tapdb.models.lineage import (
    action_instance_lineage,
    actor_instance_lineage,
    container_instance_lineage,
    content_instance_lineage,
    data_instance_lineage,
    equipment_instance_lineage,
    file_instance_lineage,
    generic_instance_lineage,
    health_event_instance_lineage,
    subject_instance_lineage,
    test_requisition_instance_lineage,
    workflow_instance_lineage,
    workflow_step_instance_lineage,
)
from daylily_tapdb.models.template import (
    action_template,
    actor_template,
    container_template,
    content_template,
    data_template,
    equipment_template,
    file_template,
    generic_template,
    health_event_template,
    subject_template,
    test_requisition_template,
    workflow_step_template,
    workflow_template,
)
from daylily_tapdb.performance import PostgreSQLTuning
from daylily_tapdb.query_window import QueryWindow
from daylily_tapdb.services.combined_search import (
    CombinedSearchRequest,
    PropertyFilter,
    search_combined,
)
from daylily_tapdb.templates.loader import (
    ConfigIssue,
    SeedSummary,
    find_config_dir,
    find_duplicate_template_keys,
    find_tapdb_core_config_dir,
    load_template_configs,
    normalize_config_dirs,
    resolve_seed_config_dirs,
    seed_templates,
    validate_template_configs,
)
from daylily_tapdb.templates.manager import TemplateManager
from daylily_tapdb.templates.mutation import (
    TemplateMutationGuardError,
    allow_template_mutations,
)
from daylily_tapdb.templates.requirements import (
    MissingSeededTemplateError,
    require_seeded_template,
    require_seeded_templates,
)
from daylily_tapdb.timezone_utils import (
    DEFAULT_DISPLAY_TIMEZONE,
    is_valid_display_timezone,
    normalize_display_timezone,
    utc_now,
    utc_now_iso,
)
from daylily_tapdb.timing import debug_timing

__all__ = [
    "__version__",
    # Core classes
    "TAPDBConnection",
    "ExecutionConfig",
    "QueryWindow",
    "CombinedSearchRequest",
    "PropertyFilter",
    "search_combined",
    "debug_timing",
    "PostgreSQLTuning",
    "TemplateManager",
    "InstanceFactory",
    "BatchInstance",
    "BatchLink",
    "IdentityScope",
    "ActionDispatcher",
    "EUIDConfig",
    "ConfigIssue",
    "SeedSummary",
    "MissingSeededTemplateError",
    "TemplateMutationGuardError",
    "allow_template_mutations",
    "find_config_dir",
    "find_duplicate_template_keys",
    "find_tapdb_core_config_dir",
    "load_template_configs",
    "normalize_config_dirs",
    "resolve_seed_config_dirs",
    "require_seeded_template",
    "require_seeded_templates",
    "seed_templates",
    "validate_template_configs",
    # Base
    "tapdb_core",
    "Base",
    # Generic classes
    "generic_template",
    "generic_instance",
    "generic_instance_lineage",
    # Typed templates
    "workflow_template",
    "workflow_step_template",
    "container_template",
    "content_template",
    "equipment_template",
    "data_template",
    "test_requisition_template",
    "actor_template",
    "action_template",
    "health_event_template",
    "file_template",
    "subject_template",
    # Typed instances
    "workflow_instance",
    "workflow_step_instance",
    "container_instance",
    "content_instance",
    "equipment_instance",
    "data_instance",
    "test_requisition_instance",
    "actor_instance",
    "action_instance",
    "health_event_instance",
    "file_instance",
    "subject_instance",
    # Typed lineages
    "workflow_instance_lineage",
    "workflow_step_instance_lineage",
    "container_instance_lineage",
    "content_instance_lineage",
    "equipment_instance_lineage",
    "data_instance_lineage",
    "test_requisition_instance_lineage",
    "actor_instance_lineage",
    "action_instance_lineage",
    "health_event_instance_lineage",
    "file_instance_lineage",
    "subject_instance_lineage",
    # Lineage traversal
    "LineageQueryProxy",
    "get_parent_lineages",
    "get_child_lineages",
    "resolve_parent_instance",
    "resolve_child_instance",
    # Timezone helpers
    "DEFAULT_DISPLAY_TIMEZONE",
    "normalize_display_timezone",
    "is_valid_display_timezone",
    "utc_now",
    "utc_now_iso",
]
