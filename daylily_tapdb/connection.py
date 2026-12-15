"""TAPDB Database Connection Manager.

Moonshot Phase 2 policy:
- No surprise commits inside the library
- Callers control transaction boundaries
- Audit username is set per-transaction using `SET LOCAL session.current_username`
- Domain code is set per-session using `session.current_domain_code`
- Repo ownership is set per-session using `session.current_owner_repo_name`

Recommended usage:

    with TAPDBConnection(
        db_url=postgresql_url,
        db_user=runtime_role,
        engine_type="local",
        app_username="catalog-api",
        domain_code="Z",
        owner_repo_name="catalog-service",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="catalog",
        config_identity="/abs/path/to/tapdb-config.yaml",
    ) as conn:
        with conn.session_scope(commit=False) as session:
            rows = session.query(...).all()

For write operations:

    with TAPDBConnection(
        db_url=postgresql_url,
        db_user=runtime_role,
        engine_type="local",
        app_username="catalog-api",
        domain_code="Z",
        owner_repo_name="catalog-service",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="catalog",
        config_identity="/abs/path/to/tapdb-config.yaml",
    ) as conn:
        with conn.session_scope(commit=True) as session:
            session.add(obj)
"""

import logging
from contextlib import contextmanager
from multiprocessing.context import BaseContext
from threading import Lock
from typing import TYPE_CHECKING, Any, Generator, Optional

from daylily_tapdb import timing
from daylily_tapdb.execution import ExecutionConfig, IndependentReader
from daylily_tapdb.performance import PostgreSQLTuning, engine_options

if TYPE_CHECKING:
    from daylily_tapdb.services.object_operations import ObjectSelector
from urllib.parse import quote

from sqlalchemy import MetaData, create_engine
from sqlalchemy.ext.automap import automap_base
from sqlalchemy.orm import Session, sessionmaker

from daylily_tapdb.issuance import IssuanceProfile, install_engine_profile
from daylily_tapdb.security_context import (
    Attribution,
    TapdbTransactionContext,
    apply_transaction_context,
    assert_operator_role,
    invocation_attribution,
    is_postgresql_session,
)

logger = logging.getLogger(__name__)


class TAPDBConnection:
    """
    TAPDB Database Connection Manager.

    Construct connections from one explicit TapDB config. PostgreSQL sessions
    require the runtime role, audit actor, domain, owner, schema, and exact
    absolute config identity. Callers then choose a read-only or committing
    ``session_scope`` and retain control of the transaction boundary.
    """

    def __init__(
        self,
        db_url: Optional[str] = None,
        db_url_prefix: str = "postgresql://",
        db_hostname: Optional[str] = None,
        db_hostaddr: Optional[str] = None,
        db_pass: Optional[str] = None,
        db_user: Optional[str] = None,
        db_name: str = "tapdb",
        app_username: Optional[str] = None,
        echo_sql: bool = False,
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_timeout: int = 30,
        pool_recycle: int = 1800,
        engine_type: Optional[str] = None,
        region: str = "us-west-2",
        iam_auth: bool = False,
        secret_arn: Optional[str] = None,
        domain_code: Optional[str] = None,
        owner_repo_name: Optional[str] = None,
        schema_name: Optional[str] = None,
        tenant_id: Optional[str] = None,
        allow_global_rows: bool = False,
        config_identity: Optional[str] = None,
        connection_role: str = "runtime",
        aws_profile: Optional[str] = None,
        sslrootcert: Optional[str] = None,
        server_port: Optional[int] = None,
        additional_tenant_ids: tuple[str, ...] = (),
        attribution: Attribution | None = None,
        issuance_profile: IssuanceProfile | dict | None = None,
        *,
        execution: ExecutionConfig | None = None,
        mp_context: BaseContext | None = None,
        tuning: PostgreSQLTuning | None = None,
        query_cache_size: int | None = None,
        debug_timing: bool = False,
    ):
        """
        Initialize database connection.

        Args:
            db_url: Full database URL (overrides other db_* params)
            db_url_prefix: Database URL prefix. Required when db_url is not supplied.
            db_hostname: Database host:port. Required when db_url is not supplied.
            db_hostaddr: Optional explicit network address for Aurora SSM tunnels.
            db_pass: Database password
            db_user: Database user. Required when db_url is not supplied.
            db_name: Database name. Required when db_url is not supplied.
            app_username: Username for audit logging. Required.
            echo_sql: Log every SQL statement the engine emits. Defaults to
                False; callers generally want this off outside debugging.
            execution: Resource shares for independent reads. Omit for automatic sizing.
            mp_context: Application-provided spawn or forkserver context.
            tuning: Optional physical connection settings for this runtime.
            query_cache_size: SQL compilation cache size per engine, zero disables it.
            pool_size: Connection pool size
            max_overflow: Max connections above pool_size
            pool_timeout: Seconds to wait for connection
            pool_recycle: Seconds before connection recycled
            engine_type: Connection type — "local" for local PG, "compose" for
                explicit Docker Compose PostgreSQL, or "aurora" for Aurora
                PostgreSQL with SSL + IAM auth.
            region: AWS region (only used when engine_type="aurora").
            iam_auth: Use IAM database authentication (Aurora only).
            secret_arn: Secrets Manager ARN for Aurora password retrieval.
            domain_code: Domain code for session scoping (1-4 chars). Required.
            owner_repo_name: Repo-name for session ownership scoping. Required.
            issuance_profile: Explicit native profile from the selected config.
                Required; canonical and single_prefix are separate policies.
            schema_name: PostgreSQL schema to use as this session's search_path.
            tenant_id: Fixed tenant UUID for this runtime principal, or ``None``
                for a deliberately global principal.
            additional_tenant_ids: Explicit finite UUID allowlist bound to the
                same principal; never inferred from request state or database rows.
            allow_global_rows: Permit the fixed principal to access deliberate
                global rows in its own domain and owner scope.
            config_identity: Exact absolute config path bound to the database
                principal. Required for PostgreSQL sessions.
            connection_role: ``runtime`` for normal access or ``operator`` for
                the distinct migration/DDL role.
            aws_profile: Explicit AWS profile for Aurora credentials.
            sslrootcert: Explicit absolute CA bundle path for Aurora TLS.
            server_port: Explicit remote Aurora port for IAM signing when the
                connection port is a forward. Does not alter the socket port.
        """
        self.logger = logging.getLogger(__name__ + ".TAPDBConnection")

        self.issuance_profile = (
            issuance_profile
            if isinstance(issuance_profile, IssuanceProfile)
            else IssuanceProfile.from_mapping(issuance_profile)
        )

        if not db_user:
            raise ValueError("db_user is required")
        if not app_username:
            raise ValueError("app_username is required")
        self.attribution = attribution
        self.app_username = app_username
        self.domain_code = domain_code
        self.owner_repo_name = owner_repo_name
        self.schema_name = (schema_name or "").strip() or None
        self.tenant_id = tenant_id
        self.additional_tenant_ids = additional_tenant_ids
        self.allow_global_rows = allow_global_rows
        self.config_identity = str(config_identity or "").strip()
        postgres_target = (
            engine_type == "aurora"
            or not db_url
            or str(db_url).startswith(("postgresql://", "postgresql+"))
        )
        if postgres_target and not self.config_identity:
            raise ValueError(
                "config_identity is required for PostgreSQL TAPDB sessions"
            )
        if connection_role not in {"runtime", "operator"}:
            raise ValueError("connection_role must be 'runtime' or 'operator'")
        self.connection_role = connection_role
        if not self.domain_code:
            raise ValueError("domain_code is required")
        if not self.owner_repo_name:
            raise ValueError("owner_repo_name is required")

        if engine_type not in {"local", "compose", "aurora"}:
            raise ValueError("engine_type must be 'local', 'compose', or 'aurora'")

        # Build database URL
        if db_url:
            if engine_type == "aurora":
                raise ValueError(
                    "Aurora requires an explicit endpoint and credential mode"
                )
            self._db_url = db_url
        elif engine_type == "aurora":
            from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

            # The transport port may differ from the IAM signing port.
            if not db_hostname:
                raise ValueError(
                    "db_hostname (Aurora cluster endpoint) is required "
                    "when engine_type='aurora'."
                )
            if ":" not in db_hostname:
                raise ValueError("db_hostname must include an explicit port for Aurora")
            host, port_str = db_hostname.rsplit(":", 1)
            port = int(port_str)

            self._db_url = AuroraConnectionBuilder.build_connection_url(
                host=host,
                port=port,
                database=db_name,
                user=db_user,
                region=region,
                iam_auth=iam_auth,
                secret_arn=secret_arn,
                password=db_pass,
                hostaddr=db_hostaddr,
                profile=aws_profile,
                sslrootcert=sslrootcert,
                server_port=server_port,
                defer_credentials=True,
            )
        else:
            if not db_hostname:
                raise ValueError(
                    f"db_hostname is required when engine_type={engine_type!r}"
                )
            if db_pass is None:
                raise ValueError(
                    f"db_pass is required when engine_type={engine_type!r}"
                )
            if not db_name:
                raise ValueError(
                    f"db_name is required when engine_type={engine_type!r}"
                )
            # Credentials can contain URL delimiters. Never let them change
            # the configured endpoint or get interpreted as URL parameters.
            self._db_url = (
                f"{db_url_prefix}{quote(db_user, safe='')}:{quote(db_pass, safe='')}"
                f"@{db_hostname}/{db_name}"
            )

        if execution is not None and not isinstance(execution, ExecutionConfig):
            raise ValueError("execution must be an ExecutionConfig")
        if connection_role != "runtime" and (
            execution is not None or tuning is not None
        ):
            raise ValueError("Execution and tuning require a runtime connection")
        if type(debug_timing) is not bool:
            raise ValueError("debug_timing must be a boolean")
        self._debug_timing = debug_timing
        self._reader: IndependentReader | None = None
        self._allocation_lock = Lock()
        self._active_scopes = 0
        self._pool_size = pool_size
        self._overflow = max_overflow
        self._mp_context = mp_context
        self._reader_closed = False
        self._reader_identity = self._scope_identity()
        # Only plain construction inputs cross the process boundary. IAM tokens
        # and secrets are fetched by the child's own connection provider.
        self._reader_kwargs = (
            dict(
                db_url=db_url,
                db_url_prefix=db_url_prefix,
                db_hostname=db_hostname,
                db_hostaddr=db_hostaddr,
                db_user=db_user,
                db_pass=None
                if engine_type == "aurora" and (iam_auth or secret_arn)
                else db_pass,
                db_name=db_name,
                app_username=app_username,
                echo_sql=echo_sql,
                pool_timeout=pool_timeout,
                pool_recycle=pool_recycle,
                engine_type=engine_type,
                region=region,
                iam_auth=iam_auth,
                secret_arn=secret_arn,
                domain_code=domain_code,
                owner_repo_name=owner_repo_name,
                schema_name=self.schema_name,
                tenant_id=tenant_id,
                allow_global_rows=allow_global_rows,
                config_identity=self.config_identity,
                aws_profile=aws_profile,
                sslrootcert=sslrootcert,
                server_port=server_port,
                additional_tenant_ids=additional_tenant_ids,
                issuance_profile=self.issuance_profile.to_dict(),
                tuning=tuning,
                query_cache_size=query_cache_size,
                debug_timing=debug_timing,
            )
            if connection_role == "runtime"
            else {}
        )
        self._engine_options = dict(
            echo=echo_sql,
            pool_timeout=pool_timeout,
            pool_recycle=pool_recycle,
            pool_pre_ping=True,
            poolclass=timing.TracedQueuePool,
            **engine_options(tuning, query_cache_size),
        )
        self._provider_args = (
            dict(
                region=region,
                host=host,
                port=server_port if server_port is not None else port,
                user=db_user,
                aws_profile=aws_profile,
                iam_auth=iam_auth,
                secret_arn=secret_arn,
                password=db_pass,
            )
            if engine_type == "aurora"
            else None
        )
        if execution is not None:
            plan = execution.resolve(pool_size=pool_size, max_overflow=max_overflow)
            pool_size, max_overflow = plan.pool_sizes[0], plan.overflows[0]
            self._reader = IndependentReader(
                self,
                connection_kwargs=self._reader_kwargs,
                plan=plan,
                mp_context=mp_context,
            )
        self._bind_engine(pool_size, max_overflow)
        self.AutomapBase = automap_base(metadata=MetaData())

    def _bind_engine(self, pool_size: int, max_overflow: int) -> None:
        engine = create_engine(
            self._db_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            **self._engine_options,
        )
        if self._provider_args is not None:
            from daylily_tapdb.aurora.connection import _attach_aurora_password_provider

            _attach_aurora_password_provider(engine, **self._provider_args)
        install_engine_profile(
            engine, self.issuance_profile, owner_repo_name=self.owner_repo_name
        )
        # The dialect belongs to this engine. Preserve the original ping and
        # SQLAlchemy disconnect handling including reconnect and retry behavior.
        from sqlalchemy.engine import Engine

        if isinstance(engine, Engine):
            engine.dialect.do_ping = timing.timed("session.pre_ping")(
                engine.dialect.do_ping
            )
        self.engine = engine
        self._Session = sessionmaker(bind=engine)

    def _scope_identity(self) -> tuple[Any, ...]:
        """Scope fixed for all participant engines. Attribution is request-specific."""
        return (
            self.connection_role,
            self.config_identity,
            self.schema_name,
            self.domain_code,
            self.owner_repo_name,
            self.app_username,
            self.tenant_id,
            tuple(self.additional_tenant_ids),
            self.allow_global_rows,
            self.issuance_profile,
        )

    def _independent_reader(self) -> IndependentReader:
        # The session-only API must keep its entire original pool, including
        # existing unlimited pool configurations. Partition only on adoption.
        with self._allocation_lock:
            if self._reader_closed:
                raise RuntimeError("Independent reader is closed")
            if self._scope_identity() != self._reader_identity:
                raise ValueError(
                    "Independent read scope changed. Open a new connection."
                )
            if self._reader is None:
                plan = ExecutionConfig().resolve(
                    pool_size=self._pool_size, max_overflow=self._overflow
                )
                reader = IndependentReader(
                    self,
                    connection_kwargs=self._reader_kwargs,
                    plan=plan,
                    mp_context=self._mp_context,
                )
                if plan.processes > 1:
                    if self._active_scopes or self.engine.pool.checkedout():
                        raise RuntimeError(
                            "Cannot partition an active pool. Configure execution on the "
                            "connection before mixing concurrent sessions and independent reads."
                        )
                    old = self.engine
                    self._bind_engine(plan.pool_sizes[0], plan.overflows[0])
                    old.dispose()
                self._reader = reader
            return self._reader

    @property
    def execution_metadata(self) -> dict[str, Any]:
        """Allocation and worker CPU usage without starting an executor."""
        if self._reader is None:
            return {
                "processes": 1,
                "pool_sizes": (self._pool_size,),
                "overflows": (self._overflow,),
                "child_cpu_seconds": 0.0,
            }
        return self._reader.metadata

    @timing.timed("reader.dispatch")
    def read_object(
        self,
        selector: "ObjectSelector",
        *,
        include_deleted: bool = False,
        tuning: PostgreSQLTuning | None = None,
    ) -> dict[str, Any]:
        """Read committed data in a fresh transaction, returning a plain payload."""
        return self._independent_reader().read_object(
            selector, include_deleted=include_deleted, tuning=tuning
        )

    def read_objects(
        self,
        selectors: list["ObjectSelector"],
        *,
        include_deleted: bool = False,
        tuning: PostgreSQLTuning | None = None,
    ) -> list[dict[str, Any]]:
        """One caller and one read transaction, preserving order and duplicate selectors."""
        from daylily_tapdb.services.object_operations import get_grouped_objects

        if not selectors:
            return []
        with self.session_scope(tuning=tuning) as session:
            with timing.phase("reader.group", batch_size=len(selectors)):
                return get_grouped_objects(
                    session, selectors, include_deleted=include_deleted
                )

    @staticmethod
    def _is_postgresql_session(session: Session) -> bool:
        return is_postgresql_session(session)

    def get_session(self) -> Session:
        """Reject unscoped sessions. Use session_scope for transaction attribution."""
        raise RuntimeError(
            "get_session() cannot establish a fail-closed transaction context; "
            "use session_scope()"
        )

    def transaction_context(self) -> TapdbTransactionContext:
        """Return the complete immutable context for one database transaction."""
        return TapdbTransactionContext(
            config_identity=self.config_identity,
            schema_name=self.schema_name or "",
            domain_code=self.domain_code or "",
            owner_repo_name=self.owner_repo_name or "",
            tenant_id=self.tenant_id,
            additional_tenant_ids=self.additional_tenant_ids,
            actor=self.app_username,
            attribution=self.attribution
            if self.attribution is not None
            else invocation_attribution(),
            allow_global_rows=self.allow_global_rows,
        )

    def install_transaction_context(
        self, session: object, *, tuning: PostgreSQLTuning | None = None
    ) -> None:
        """Install this connection's context on a Session or Connection."""
        if tuning is not None and self.connection_role != "runtime":
            raise ValueError("Workload tuning requires a runtime connection")
        apply_transaction_context(
            session,
            self.transaction_context(),
            assert_runtime_role=self.connection_role == "runtime",
            tuning=tuning,
        )
        if self.connection_role == "operator" and is_postgresql_session(session):
            assert_operator_role(session)

    @contextmanager
    def session_scope(
        self,
        commit: bool = False,
        *,
        tuning: PostgreSQLTuning | None = None,
        read_snapshot: bool = False,
    ) -> Generator[Session, None, None]:
        """
        Context manager for scoped session operations.

        Args:
            commit: If True, commit on success. If False, caller manages transaction.

        Yields:
            SQLAlchemy Session

        Example:
            with conn.session_scope(commit=True) as session:
                session.add(obj)
                # Auto-commits on success, rolls back on exception
        """
        if read_snapshot and commit:
            raise ValueError("read_snapshot cannot commit writes")
        if self._debug_timing and not timing.enabled():
            with (
                timing.debug_timing(retain_events=False),
                self._session(commit, tuning, read_snapshot) as active,
            ):
                yield active
        else:
            with self._session(commit, tuning, read_snapshot) as active:
                yield active

    @contextmanager
    def _session(self, commit, tuning, read_snapshot=False):
        # Reserve the pool generation under the lock. Construct the ORM session
        # outside it so one caller's constructor cannot serialize all readers.
        with timing.phase("session.reserve"), self._allocation_lock:
            factory = self._Session
            self._active_scopes += 1
        session = trans = None
        try:
            with timing.phase("session.construct"):
                session = factory()
            with timing.phase("session.begin"):
                trans = session.begin()
            if self._is_postgresql_session(session):
                if not self.schema_name:
                    raise ValueError(
                        "schema_name is required for PostgreSQL TAPDB sessions."
                    )
                if read_snapshot or timing.enabled():
                    with timing.phase("session.checkout"):
                        conn = (
                            session.connection(
                                execution_options={
                                    "isolation_level": "REPEATABLE READ",
                                    "postgresql_readonly": True,
                                }
                            )
                            if read_snapshot
                            else session.connection()
                        )
                        if timing.enabled():
                            timing.instrument(conn)
                with timing.phase("session.context"):
                    self.install_transaction_context(session, tuning=tuning)
            yield session
            if commit:
                with timing.phase("session.commit"):
                    trans.commit()
            else:
                with timing.phase("session.rollback"):
                    trans.rollback()
        except Exception:
            if trans is not None:
                with timing.phase("session.rollback"):
                    trans.rollback()
            raise
        finally:
            try:
                if session is not None:
                    with timing.phase("session.close"):
                        session.close()
            finally:
                with self._allocation_lock:
                    self._active_scopes -= 1

    def reflect_tables(self) -> None:
        """Reflect database tables into AutomapBase."""
        self.AutomapBase.prepare(autoload_with=self.engine)

    def __enter__(self) -> "TAPDBConnection":
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        """Context manager exit - cleanup resources."""
        if exc_type is not None:
            self.logger.warning(f"Exception in context: {exc_type.__name__}: {exc_val}")
        self.close()
        return False

    def close(self) -> None:
        """Dispose engine resources."""
        with self._allocation_lock:
            self._reader_closed = True
            reader = self._reader
        if reader is not None:
            reader.close()
        if self.engine:
            try:
                self.engine.dispose()
            except Exception as e:
                self.logger.warning(f"Error disposing engine: {e}")
