"""One explicitly configured TapDB target, shared by every benchmark phase."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.security_context import (
    Attribution,
    reset_invocation_attribution,
    set_invocation_attribution,
)
from daylily_tapdb.target_identity import target_identity
from daylily_tapdb.templates import TemplateManager


class Runtime:
    """Resolve a dedicated v4 target once, without opening a database session."""

    def __init__(self, config: Path, state: Path):
        if not config.is_absolute() or not state.is_absolute():
            raise ValueError("Both --config and --state must be absolute paths")
        cfg = get_db_config(config_path=config)
        if cfg["safety_tier"] == "production":
            raise ValueError("Use a dedicated non-production TapDB target")
        if not cfg["tenant_id"]:
            raise ValueError("Benchmark data requires an explicit target.tenant_id")

        self.config = Path(cfg["config_path"])
        self.state = state.resolve()
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.identity = target_identity(cfg)
        self.database = cfg["database"]
        self.schema = cfg["schema_name"]
        self.domain = cfg["domain_code"]
        self.owner = cfg["owner_repo_name"]
        self.engine_type = cfg["engine_type"]
        self.region = cfg["region"]
        self.issuance_version = cfg["issuance_profile"]["version"]
        self.tenant = UUID(cfg["tenant_id"])
        self.name = cfg["user"]
        self.client_id = cfg["client_id"]

        # Match TapDB's native runtime credential and transport selection. Keep
        # operator credentials out of the worker and all persisted study state.
        self._connection = dict(
            db_hostname=f"{cfg['host']}:{cfg['port']}",
            db_hostaddr=cfg.get("hostaddr") or None,
            db_user=self.name,
            db_pass=cfg["password"],
            secret_arn=cfg["secret_arn"] or None,
            db_name=self.database,
            engine_type=self.engine_type,
            region=cfg["region"],
            iam_auth=cfg["iam_auth"].strip().lower() in {"true", "1", "yes", "on"},
            aws_profile=cfg["aws_profile"] or None,
            sslrootcert=cfg["sslrootcert"] or None,
            server_port=int(cfg["server_port"]) if "server_port" in cfg else None,
            app_username=self.name,
            domain_code=self.domain,
            owner_repo_name=self.owner,
            issuance_profile=cfg["issuance_profile"],
            schema_name=self.schema,
            tenant_id=str(self.tenant),
            additional_tenant_ids=tuple(cfg["additional_tenant_ids"]),
            allow_global_rows=cfg["allow_global_claims"],
            config_identity=str(self.config),
            connection_role="runtime",
        )

    def connect(
        self, pool: int, *, execution=None, tuning=None, query_cache_size=None
    ) -> TAPDBConnection:
        if pool <= 0:
            raise ValueError("The connection pool must have positive capacity")
        # Keep the 16.0.0 constructor and its imports usable for the control arm.
        options = {}
        if execution is not None:
            options["execution"] = execution
        if tuning is not None:
            options["tuning"] = tuning
        if query_cache_size is not None:
            options["query_cache_size"] = query_cache_size
        return TAPDBConnection(
            pool_size=pool, max_overflow=0, **options, **self._connection
        )

    @contextmanager
    def actor(self, op: str) -> Iterator[None]:
        """Attribute one operation to this target's configured runtime service."""
        token = set_invocation_attribution(
            Attribution(
                actor_kind="service",
                actor_issuer=self.owner,
                actor_subject=self.name,
                service_identity=self.client_id,
                request_id=str(uuid4()),
                operation_id=op,
            )
        )
        try:
            yield
        finally:
            reset_invocation_attribution(token)

    def factory(self) -> InstanceFactory:
        return InstanceFactory(TemplateManager(), domain_code=self.domain)
