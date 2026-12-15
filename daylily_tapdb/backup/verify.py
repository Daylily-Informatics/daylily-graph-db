"""Restore preflight, staging, and execution.

The organising rule: **every check runs before anything is mutated.** A restore
that is going to fail should fail while the target is still untouched, so the
corruption gate, version gate, identity gate, and capacity gate all complete
before the first `CREATE DATABASE` or `ALTER SCHEMA`.

Two restore shapes:

* ``isolated`` (default) restores into an explicitly named separate database,
  leaving live data alone. Failure retains the target and its recovery evidence.
* ``in_place`` replaces the configured schema, and is the only path that can
  destroy data. It never does so directly: the live schema is renamed aside,
  the replacement is restored and verified beside it, and only then is the
  previous schema dropped. Every failure path renames the original back.

Staging is stateless. ``plan_restore`` returns a fingerprint over everything
that would affect the outcome; apply re-plans and compares, so an operator can
never confirm one thing and have another happen -- and no server-side session
state is needed, which keeps it correct under multiple workers.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from uuid import uuid4

from sqlalchemy import text

from daylily_tapdb import community_observer
from daylily_tapdb.backup import (
    eckman_owner,
    engine,
    historical,
    introspect,
    service,
    simulation_owner,
)
from daylily_tapdb.backup.errors import (
    BackupPolicyBlockedError,
    BackupVerificationError,
    RestoreConfirmationError,
    RestoreStageStaleError,
)
from daylily_tapdb.backup.introspect import quote_ident, quote_literal
from daylily_tapdb.backup.manifest import (
    BACKUP_CLASS_FULL,
    PROVENANCE_RESTORE,
    BackupManifest,
    canonical_bytes,
    canonical_sha256,
    sha256_hex,
)
from daylily_tapdb.backup.owner_policy import OwnerTransition
from daylily_tapdb.backup.receipts import (
    OPERATION_REHEARSE,
    OPERATION_RESTORE,
    STATUS_FAILED,
    STATUS_SUCCEEDED,
    SURFACE_CLI,
    Actor,
    write_receipt,
)
from daylily_tapdb.backup.recovery import _recovery_reads
from daylily_tapdb.backup.service import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    CheckResult,
)
from daylily_tapdb.postgres_versions import POSTGRES_VERSION

MODE_ISOLATED = "isolated"
MODE_IN_PLACE = "in_place"
RESTORE_MODES = (MODE_ISOLATED, MODE_IN_PLACE)

POLICY_BLOCKED = "blocked"
POLICY_ALLOWED = "allowed"
POLICY_CONFIRM_REQUIRED = "confirm_required"

#: PostgreSQL truncates identifiers past this silently, which would discard
#: the digest that makes an isolated target unique per backup.
_PG_IDENTIFIER_LIMIT = 63

#: Headroom over the artifact size before a local restore is attempted.
DISK_HEADROOM_FACTOR = 1.2


class _PreflightSessionError(RuntimeError):
    """Target could not be inspected during preflight.

    A private wrapper so the surrounding staging ``try`` only converts genuine
    session failures into a check, rather than swallowing bugs in the checks
    themselves.
    """


@dataclass(frozen=True, repr=False)
class RelocationSource:
    """Separate live source sessions for a fenced move to a new database."""

    config: Mapping[str, Any]
    control: Mapping[str, Any]
    provider_contract: Mapping[str, Any] | None = None
    observer_config: Path | None = None
    local_socket_dir: Path | None = None
    map_eckman_operator: str | None = None
    map_simulation_operator: str | None = None

    def binding(self) -> dict[str, Any]:
        # Project explicit identities only. Connection secrets must never be
        # serialized into plans, fingerprints or journal receipts.
        return {
            "target": service.inventory_target(self.config),
            "operator": self.config["operator_user"],
            "control_target": service.inventory_target(self.control),
            "control_operator": self.control["operator_user"],
            **(
                {"local_socket_dir": str(self.local_socket_dir)}
                if self.local_socket_dir is not None
                else {}
            ),
            **(
                {"map_eckman_operator": self.map_eckman_operator}
                if self.map_eckman_operator is not None
                else {}
            ),
            **(
                {"map_simulation_operator": self.map_simulation_operator}
                if self.map_simulation_operator is not None
                else {}
            ),
            "provider_contract": dict(self.provider_contract)
            if self.provider_contract is not None
            else None,
        }


def _same_operator_endpoint(cfg: Mapping[str, Any], control: Mapping[str, Any]) -> bool:
    return all(
        cfg.get(key) == control.get(key)
        for key in (
            "engine_type",
            "host",
            "hostaddr",
            "port",
            "cluster_identifier",
            "region",
            "operator_user",
        )
    )


@dataclass(frozen=True)
class RestoreOptions:
    """Everything an operator can vary about a restore."""

    mode: str = MODE_ISOLATED
    target_database: Optional[str] = None
    target_schema: Optional[str] = None
    allow_identity_mismatch: bool = False
    allow_unknown_migrations: bool = False
    #: Proceed even when the backup carries EUID prefixes this target's
    #: governance context cannot claim. Off by default: restoring one client's
    #: identifiers into another client's target is a real hazard. But every
    #: TapDB schema carries the base `TPX` prefix *plus* client prefixes, and
    #: those live in different registries -- so without an override the gate
    #: blocked every restore in a real deployment, with no way through.
    allow_unclaimable_prefixes: bool = False
    keep_superseded: bool = False

    def normalized_mode(self) -> str:
        mode = str(self.mode or MODE_ISOLATED).strip().lower().replace("-", "_")
        if mode not in RESTORE_MODES:
            raise ValueError(
                f"Unknown restore mode {self.mode!r}; expected one of: "
                + ", ".join(RESTORE_MODES)
            )
        return mode

    def validated_target_database(self) -> Optional[str]:
        """Return the requested database name, rejecting anything unsafe.

        These names reach DDL and a catalog lookup, so they are validated as
        PostgreSQL identifiers rather than trusted. Quoting at the call sites
        is the second layer; this is the first.
        """
        if not self.target_database:
            return None
        from daylily_tapdb.cli.db_config import validate_postgres_identifier_component

        return validate_postgres_identifier_component(
            self.target_database, field_name="restore.target_database"
        )

    def validated_target_schema(self) -> Optional[str]:
        """Return the requested schema name, rejecting anything unsafe."""
        if not self.target_schema:
            return None
        from daylily_tapdb.cli.db_config import validate_postgres_identifier_component

        return validate_postgres_identifier_component(
            self.target_schema, field_name="restore.target_schema"
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "mode": self.normalized_mode(),
            "target_database": self.target_database,
            "target_schema": self.target_schema,
            "allow_identity_mismatch": self.allow_identity_mismatch,
            "allow_unknown_migrations": self.allow_unknown_migrations,
            "allow_unclaimable_prefixes": self.allow_unclaimable_prefixes,
            "keep_superseded": self.keep_superseded,
        }


@dataclass(frozen=True)
class RestorePlan:
    """A staged restore: what would happen, and the token that pins it."""

    backup_id: str
    mode: str
    target_database: str
    target_schema: str
    source_label: Optional[str]
    required_confirm_target: str
    plan_fingerprint: str
    #: The schema name baked into the archive. A custom-format dump recreates
    #: the schema it was captured from, so restoring under a different name is
    #: a rename *after* the restore -- which means the executor has to know
    #: both names. Without this the rename could not happen at all, and
    #: ``--target-schema`` silently restored under the original name while
    #: verification ran against a schema that did not exist.
    source_schema: str = ""
    #: Whether apply will actually check ``required_confirm_target``. Surfaces
    #: render the typed-label control from this rather than deciding for
    #: themselves, so no surface can imply a check the service does not make.
    confirmation_required: bool = True
    steps: list[str] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    recovery: dict[str, Any] = field(default_factory=dict)
    owner_transition: OwnerTransition | None = None
    pg16_relocation: bool = False

    @property
    def blocking(self) -> list[CheckResult]:
        return [check for check in self.checks if check.failed]

    @property
    def ok(self) -> bool:
        return not self.blocking

    def to_payload(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "mode": self.mode,
            "target_database": self.target_database,
            "target_schema": self.target_schema,
            "source_schema": self.source_schema,
            "source_label": self.source_label,
            "required_confirm_target": self.required_confirm_target,
            "confirmation_required": self.confirmation_required,
            "plan_fingerprint": self.plan_fingerprint,
            "ok": self.ok,
            "steps": self.steps,
            "checks": [check.to_payload() for check in self.checks],
            "options": self.options,
            "recovery": self.recovery,
        }


@dataclass(frozen=True)
class RestoreResult:
    """Outcome of an applied restore."""

    backup_id: str
    mode: str
    target_database: str
    target_schema: str
    checks: list[CheckResult] = field(default_factory=list)
    receipt_id: Optional[str] = None
    safety_backup_id: Optional[str] = None
    superseded_schema: Optional[str] = None
    #: Sequences pushed forward past what the target had already issued, so an
    #: in-place restore cannot reissue an EUID a consumer already holds.
    #: ``{name: {"from_next": int, "to_next": int}}``.
    sequences_advanced: dict[str, Any] = field(default_factory=dict)
    quarantined: bool = False
    principal_binding_required: bool = True
    historical_copy: bool = False
    dry_run: bool = False
    plan: Optional[RestorePlan] = None

    @property
    def ok(self) -> bool:
        return not self.quarantined and not any(c.failed for c in self.checks)

    def to_payload(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "mode": self.mode,
            "target_database": self.target_database,
            "target_schema": self.target_schema,
            "ok": self.ok,
            "quarantined": self.quarantined,
            "principal_binding_required": self.principal_binding_required,
            "historical_copy": self.historical_copy,
            "dry_run": self.dry_run,
            "receipt_id": self.receipt_id,
            "safety_backup_id": self.safety_backup_id,
            "superseded_schema": self.superseded_schema,
            "sequences_advanced": self.sequences_advanced,
            "checks": [check.to_payload() for check in self.checks],
            "plan": self.plan.to_payload() if self.plan else None,
        }


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------


def _stamp(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def isolated_database_name(cfg: dict[str, Any], *, backup_id: str) -> str:
    """Name for the throwaway database an isolated restore creates.

    Derived from the backup id, **not** from the clock. The name is part of
    the plan fingerprint, so a timestamp here would make every re-stage
    produce a different fingerprint: staging and applying a second apart would
    then fail as ``stale_stage``, which is exactly what a human using the
    review page would hit every time.

    Re-staging the same backup always yields the same target, so the plan
    tells the truth about what apply will create.

    The database prefix is truncated so the digest always survives. Only the
    backup id was hashed before, and the docstring claimed the result stayed
    within PostgreSQL's 63-character identifier limit -- it did not. For a
    database name of 43 characters or more, PostgreSQL's silent truncation cut
    the digest off entirely and *every* backup's isolated restore collided on
    one target name.
    """
    digest = sha256_hex(str(backup_id).encode("utf-8"))[:12]
    suffix = f"_restore_{digest}"
    database = str(cfg["database"])
    return f"{database[: _PG_IDENTIFIER_LIMIT - len(suffix)]}{suffix}"


def superseded_schema_name(schema: str, *, now: Optional[datetime] = None) -> str:
    """Name the live schema is renamed to before an in-place restore."""
    return f"{schema}_superseded_{_stamp(now)}"


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def _check_artifact_integrity(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    backup_id: str,
) -> list[CheckResult]:
    """Corruption gate: full deep verification before anything is touched."""
    report = service.verify_backup(
        cfg,
        settings,
        backup_id=backup_id,
        level=service.VERIFY_DEEP,
        record_receipt=False,
    )
    return list(report.checks)


def _check_version_compatibility(
    manifest: BackupManifest,
    target_versions: dict[str, Any],
) -> CheckResult:
    """PostgreSQL only restores forward; catch a backward restore early."""
    source = manifest.postgres.get("server_version")
    target = target_versions.get("server_version")
    try:
        engine.assert_restore_target_is_new_enough(
            source_server_version=source,
            target_server_version=target,
        )
    except Exception as exc:
        return CheckResult(
            id="version.compatible",
            status=STATUS_FAIL,
            detail=str(exc),
            data={"source": source, "target": target},
        )
    return CheckResult(
        id="version.compatible",
        status=STATUS_PASS,
        detail=f"source {source} -> target {target}",
    )


def _check_restore_client_version(manifest: BackupManifest) -> CheckResult:
    """The local ``pg_restore`` must be at least as new as the dump.

    An older client cannot read a newer archive format, and finds out only
    after it has begun writing to the target.
    """
    client = engine.client_version("pg_restore")
    dumped_by = manifest.content_inventory.get("dumped_by_version")
    client_major = engine.parse_version_major(client)
    dump_major = engine.parse_version_major(dumped_by)

    if client is None:
        return CheckResult(
            id="client.pg_restore",
            status=STATUS_FAIL,
            detail="pg_restore not found on PATH",
        )
    if client_major is None or dump_major is None:
        return CheckResult(id="client.pg_restore", status=STATUS_PASS, detail=client)
    return CheckResult(
        id="client.pg_restore",
        status=STATUS_PASS if client_major >= dump_major else STATUS_FAIL,
        detail=(
            f"pg_restore {client_major} can read an archive written by "
            f"pg_dump {dump_major}"
            if client_major >= dump_major
            else f"pg_restore {client_major} is older than the pg_dump "
            f"{dump_major} that wrote this archive"
        ),
        data={"client_major": client_major, "dump_major": dump_major},
    )


def _check_prefix_claimability(
    cfg: dict[str, Any],
    manifest: BackupManifest,
    *,
    allow_unclaimable: bool = False,
    historical_copy: bool = False,
    relocation_config: Mapping[str, Any] | None = None,
    source_contract: Mapping[str, Any] | None = None,
) -> CheckResult:
    """Check recorded identity evidence before evaluating current claim rights.

    An operator-only copy preserves the original bindings without issuance.

    Only an admitted, fenced PostgreSQL 16 relocation carries the full
    evidence needed to distinguish v1 native core history from a foreign
    application claim. Retaining that history grants no new issuance rights.
    """
    from daylily_tapdb.governance import (
        GovernanceContext,
        resolve_prefix_owner_repo_name,
    )
    from daylily_tapdb.issuance import profile_from_config

    prefixes = sorted(
        {
            str(sample.get("euid_prefix"))
            for sample in manifest.representative_objects
            if sample.get("euid_prefix")
        }
    )
    profile = profile_from_config(cfg)
    unresolved: dict[str, str] = {}
    for sample in manifest.representative_objects:
        # Historical native manifests did not serialize a version. This
        # storage contract has never applied to third-party relations.
        if (
            profile.version == 1
            and sample.get("table") in introspect.NATIVE_EUID_TABLES
            and "euid_spec_version" not in sample
        ):
            continue
        prefix = sample.get("euid_prefix")
        if not prefix:
            unresolved["sample"] = "Missing original issuance prefix"
            continue
        try:
            introspect.declared_euid_version(
                sample.get("euid_spec_version"),
                sample.get("euid_site"),
                sample.get("euid_registry_revision"),
            )
        except ValueError as exc:
            unresolved[str(prefix)] = str(exc)
    if unresolved:
        return CheckResult(
            id="governance.prefixes",
            status=STATUS_FAIL,
            detail="Unresolved original issuance evidence",
            data={"prefixes": prefixes, "unclaimable": unresolved},
        )
    if historical_copy:
        return historical.check_provenance(cfg, manifest)
    if not prefixes and profile.version == 1:
        return CheckResult(
            id="governance.prefixes",
            status=STATUS_SKIP,
            detail="backup records no EUID prefixes",
        )

    registry_path = cfg.get("prefix_ownership_registry_path")
    if (
        profile.version == 1
        and relocation_config is not None
        and (not registry_path or not cfg.get("domain_registry_path"))
    ):
        return CheckResult(
            id="governance.prefixes",
            status=STATUS_FAIL,
            detail="Writer relocation requires the original registered domain and owners",
            data={
                "prefixes": prefixes,
                "unclaimable": {
                    prefix: "Both registry paths are required" for prefix in prefixes
                },
            },
        )
    if not registry_path and profile.version == 1:
        return CheckResult(
            id="governance.prefixes",
            status=STATUS_WARN,
            detail="no prefix ownership registry configured",
        )

    domain_code = str(cfg.get("domain_code") or "")
    owner = str(cfg.get("owner_repo_name") or "")
    unclaimable: dict[str, str] = {}
    retained_core: dict[str, str] = {}
    if profile.version == 2:
        # Historical bindings survive changes of assignment. Only the active
        # role policy authorizes new issuance on the restored database.
        try:
            if not registry_path or not cfg.get("domain_registry_path"):
                raise ValueError(
                    "Versioned issuance requires both explicit registry paths"
                )
            governance = GovernanceContext.for_config(cfg, profile)
            governance.require_profile(profile)
        except (OSError, ValueError, RuntimeError) as exc:
            unclaimable["issuance_profile"] = str(exc)
        if (
            manifest.governance.get("domain_code") != domain_code
            or manifest.governance.get("owner_repo_name") != owner
        ):
            unclaimable["scope"] = "Stored domain and owner differ from the target"
    else:
        shared = set()
        for prefix in prefixes:
            try:
                resolved = resolve_prefix_owner_repo_name(
                    domain_code, prefix, path=registry_path
                )
            except Exception as exc:
                unclaimable[prefix] = str(exc)
                continue
            if owner and resolved and resolved != owner:
                unclaimable[prefix] = f"owned by {resolved}, target is {owner}"
                if (
                    profile.mode == "canonical"
                    and resolved == profile.core_prefix_owner(owner)
                ):
                    shared.add(prefix)
        if (
            shared
            and relocation_config is not None
            and source_contract is not None
            and not allow_unclaimable
        ):
            from daylily_tapdb.backup.retained_core import historical_roles

            try:
                retained_core = historical_roles(
                    cfg, profile, manifest, relocation_config, source_contract, shared
                )
            except (AttributeError, KeyError, TypeError):
                for prefix in shared:
                    unclaimable[prefix] = "Incomplete historical core evidence"
            except (OSError, ValueError, RuntimeError) as exc:
                for prefix in shared:
                    unclaimable[prefix] = f"Unresolved historical core role: {exc}"
            else:
                for prefix in retained_core:
                    del unclaimable[prefix]

    evidence: dict[str, Any] = {"prefixes": prefixes, "unclaimable": unclaimable}
    if retained_core:
        evidence["retained_core"] = retained_core
    if unclaimable:
        detail = f"{len(unclaimable)} prefix(es) not claimable by this target"
    elif retained_core:
        detail = (
            f"Retaining {len(retained_core)} historical core prefix(es) "
            f"with unchanged issuance for {domain_code}/{owner}"
        )
    else:
        detail = f"all {len(prefixes)} prefix(es) claimable by {domain_code}/{owner}"
    return CheckResult(
        id="governance.prefixes",
        status=(
            STATUS_PASS
            if not unclaimable
            else (
                STATUS_WARN
                if profile.version == 1 and allow_unclaimable
                else STATUS_FAIL
            )
        ),
        detail=detail,
        data=evidence,
    )


def _check_migration_inventory(
    manifest: BackupManifest,
    *,
    allow_unknown: bool,
) -> CheckResult:
    """Refuse a backup carrying migrations this build does not know about.

    A migration the tool has never seen means the artifact came from a newer
    schema than this code understands, so its post-restore expectations would
    be wrong.
    """
    from daylily_tapdb.schema_inventory import find_schema_root, schema_asset_files

    try:
        schema_root = find_schema_root(Path("tapdb_schema.sql"))
    except FileNotFoundError as exc:
        return CheckResult(id="migrations.known", status=STATUS_WARN, detail=str(exc))

    known = {path.name for path in schema_asset_files(schema_root)}
    recorded = {
        str(entry.get("name"))
        for entry in (manifest.migrations.get("asset_checksums") or [])
        if entry.get("name")
    }
    unknown = sorted(recorded - known)

    if not unknown:
        return CheckResult(
            id="migrations.known",
            status=STATUS_PASS,
            detail=f"{len(recorded)} schema asset(s) recognised",
        )
    return CheckResult(
        id="migrations.known",
        status=STATUS_WARN if allow_unknown else STATUS_FAIL,
        detail=(
            "backup references schema assets this build does not know: "
            + ", ".join(unknown)
        ),
        data={"unknown": unknown},
    )


def _check_identity(
    cfg: dict[str, Any],
    manifest: BackupManifest,
    *,
    allow_mismatch: bool,
) -> CheckResult:
    """Refuse to restore one domain's data over another's."""
    identity = manifest.target_identity
    mismatches = {}
    for key in ("domain_code", "owner_repo_name"):
        recorded = identity.get(key)
        current = cfg.get(key)
        if recorded and current and str(recorded) != str(current):
            mismatches[key] = {"backup": recorded, "target": current}

    if not mismatches:
        return CheckResult(
            id="identity.match",
            status=STATUS_PASS,
            detail=f"{identity.get('domain_code')}/{identity.get('owner_repo_name')}",
        )
    return CheckResult(
        id="identity.match",
        status=STATUS_WARN if allow_mismatch else STATUS_FAIL,
        detail="backup identity differs from the configured target",
        data=mismatches,
    )


def _check_governance(cfg: dict[str, Any], manifest: BackupManifest) -> CheckResult:
    """Compare governance registry checksums to what the backup recorded."""
    from daylily_tapdb.backup.manifest import sha256_file

    drifted: dict[str, Any] = {}
    compared: list[str] = []
    for key in ("prefix_ownership_registry_path", "domain_registry_path"):
        recorded = manifest.governance.get(key)
        if not isinstance(recorded, dict) or not recorded.get("sha256"):
            continue
        current_path = cfg.get(key)
        if not current_path:
            continue
        path = Path(str(current_path)).expanduser()
        current = sha256_file(path) if path.is_file() else None
        compared.append(key)
        if current != recorded.get("sha256"):
            drifted[key] = {"backup": recorded.get("sha256"), "target": current}

    if not drifted:
        # Distinguish "compared them and they match" from "had nothing to
        # compare". Reporting both as a bare pass let an unverifiable state
        # read as a verified one.
        if not compared:
            return CheckResult(
                id="governance.registries",
                status=STATUS_SKIP,
                detail="backup recorded no registry checksums to compare",
            )
        return CheckResult(
            id="governance.registries",
            status=STATUS_PASS,
            detail=f"{len(compared)} registry checksum(s) match the backup",
            data={"compared": compared},
        )
    # A warning, not a failure: registries legitimately gain entries over time,
    # and refusing a restore because a prefix was added elsewhere would block
    # recovery for a reason unrelated to the data.
    return CheckResult(
        id="governance.registries",
        status=STATUS_WARN,
        detail="governance registries changed since the backup was taken",
        data=drifted,
    )


def _check_disk_space(
    manifest: BackupManifest,
    settings: dict[str, Any],
    storage: Any,
) -> CheckResult:
    """Require headroom over the artifact size for a local restore."""
    import shutil as _shutil

    if storage.describe().get("backend") != "local":
        return CheckResult(
            id="storage.capacity",
            status=STATUS_SKIP,
            detail="remote storage; capacity is not checked locally",
        )
    needed = int(
        sum(asset.bytes for asset in manifest.included_assets) * DISK_HEADROOM_FACTOR
    )
    try:
        free = _shutil.disk_usage(Path(settings["config_dir"])).free
    except OSError as exc:
        return CheckResult(id="storage.capacity", status=STATUS_WARN, detail=str(exc))
    return CheckResult(
        id="storage.capacity",
        status=STATUS_PASS if free >= needed else STATUS_FAIL,
        detail=f"{free // (1024 * 1024)} MiB free, {needed // (1024 * 1024)} MiB needed",
        data={"free_bytes": free, "needed_bytes": needed},
    )


def _check_rls_roles(
    session: Any,
    manifest: BackupManifest,
    *,
    archive_path: Optional[Path] = None,
    require_resolution: bool = False,
    owner_transition: OwnerTransition | None = None,
) -> CheckResult:
    """When the archive carries policies, the roles they name must exist.

    Roles are cluster-scoped and deliberately excluded from the artifact, so a
    policy referencing a missing role fails partway through a restore, after
    mutation has begun. This reads the policy statements out of the archive and
    resolves each named role against the target, so that failure happens in
    preflight instead.

    Counting policies would prove nothing -- the roles are not in the table of
    contents, only in the statements themselves.
    """
    counts = manifest.content_inventory.get("counts_by_kind") or {}
    policy_count = int(counts.get("POLICY") or 0)
    if not policy_count:
        if owner_transition is not None:
            raise BackupVerificationError("Missing original operator policies")
        return CheckResult(
            id="rls.roles",
            status=STATUS_SKIP,
            detail="archive contains no policies",
        )
    if archive_path is None:
        return CheckResult(
            id="rls.roles",
            status=STATUS_FAIL if require_resolution else STATUS_WARN,
            detail=f"{policy_count} policies present but the archive was not read",
        )

    rendered = engine.run_command(
        engine.build_pg_restore_sql_command(archive_path, section="post-data")
    )
    if not rendered.ok:
        return CheckResult(
            id="rls.roles",
            status=STATUS_FAIL if require_resolution else STATUS_WARN,
            detail=f"could not render policy statements: {rendered.output[:160]}",
        )

    required = (
        owner_transition.required_roles(rendered.stdout)
        if owner_transition is not None
        else engine.policy_roles(rendered.stdout)
    )
    if not required:
        return CheckResult(
            id="rls.roles",
            status=STATUS_PASS,
            detail=(
                f"{policy_count} policies apply to PUBLIC; no target roles required"
            ),
        )

    present = {
        str(name)
        for name in session.execute(text("SELECT rolname FROM pg_roles")).scalars()
    }
    missing = sorted(required - present)
    return CheckResult(
        id="rls.roles",
        status=STATUS_PASS if not missing else STATUS_FAIL,
        detail=(
            f"all {len(required)} policy role(s) exist on the target"
            if not missing
            else "policies reference roles the target does not have: "
            + ", ".join(missing)
        ),
        data={"required": sorted(required), "missing": missing},
    )


def _check_target_emptiness(
    cfg: dict[str, Any],
    *,
    mode: str,
    target_database: str,
    target_schema: str,
    require_new: bool = False,
) -> CheckResult:
    """An isolated restore must not land on top of existing data.

    This inspects the **restore target** database, not the one currently
    configured -- they are different databases, and asking the wrong one would
    always see the live schema and refuse every restore.

    A database that does not exist yet is fine: it is created from
    ``template0`` and is therefore empty by construction. The case worth
    guarding is a pre-created ``--target-database``, which is how Aurora
    restores work when the role lacks CREATEDB.
    """
    if mode == MODE_IN_PLACE:
        return CheckResult(
            id="target.empty",
            status=STATUS_SKIP,
            detail="in-place replaces the configured schema by design",
        )

    if not _database_exists(cfg, target_database):
        return CheckResult(
            id="target.empty",
            status=STATUS_PASS,
            detail=f"{target_database} will be created from template0",
        )

    if require_new:
        return CheckResult(
            id="target.empty",
            status=STATUS_FAIL,
            detail="Historical copy or relocation requires a new database",
        )
    operator_cfg = service.connection_config_for_role(cfg, "operator")
    probe = engine.run_command(
        engine.build_psql_command(
            operator_cfg,
            sql=(
                "SELECT count(*) FROM information_schema.schemata "
                "WHERE schema_name = " + quote_literal(target_schema)
            ),
            database=target_database,
        ),
        env=engine.client_env(operator_cfg),
    )
    if not probe.ok:
        return CheckResult(
            id="target.empty",
            status=STATUS_WARN,
            detail=f"could not inspect {target_database}: {probe.output[:160]}",
        )
    occupied = probe.stdout.strip() not in ("", "0")
    return CheckResult(
        id="target.empty",
        status=STATUS_FAIL if occupied else STATUS_PASS,
        detail=(
            f"{target_database} already contains schema {target_schema}"
            if occupied
            else f"{target_database} exists and is free of {target_schema}"
        ),
    )


def _check_active_connections(session: Any, database: str) -> CheckResult:
    """Report other sessions on the target.

    Advisory, not blocking: the operator chooses the moment. An in-place
    restore renames the schema out from under anything connected.
    """
    try:
        count = session.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = :db AND pid <> pg_backend_pid()"
            ),
            {"db": database},
        ).scalar()
    except Exception as exc:  # pragma: no cover - permission dependent
        return CheckResult(id="target.connections", status=STATUS_SKIP, detail=str(exc))
    count = int(count or 0)
    return CheckResult(
        id="target.connections",
        status=STATUS_PASS if count == 0 else STATUS_WARN,
        detail=f"{count} other session(s) connected to {database}",
        data={"connections": count},
    )


def _check_createdb_privilege(
    session: Any, *, mode: str, require_new: bool = False
) -> CheckResult:
    """An isolated restore creates a database, which needs the privilege."""
    if mode == MODE_IN_PLACE:
        return CheckResult(id="target.createdb", status=STATUS_SKIP)
    try:
        allowed = session.execute(
            text("SELECT rolcreatedb FROM pg_roles WHERE rolname = current_user")
        ).scalar()
    except Exception as exc:  # pragma: no cover - permission dependent
        return CheckResult(
            id="target.createdb",
            status=STATUS_FAIL if require_new else STATUS_WARN,
            detail=str(exc),
        )
    if require_new and not allowed:
        return CheckResult(
            id="target.createdb",
            status=STATUS_FAIL,
            detail="relocation requires CREATEDB to create the new isolated database",
        )
    return CheckResult(
        id="target.createdb",
        status=STATUS_PASS if allowed else STATUS_FAIL,
        detail=(
            "current role may create databases"
            if allowed
            else "current role lacks CREATEDB; supply a pre-created "
            "--target-database instead"
        ),
    )


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


def compute_plan_fingerprint(
    *,
    manifest: BackupManifest,
    target_label: str,
    mode: str,
    target_database: str,
    target_schema: str,
    tables: list[str],
    allow_identity_mismatch: bool = False,
    allow_unknown_migrations: bool = False,
    allow_unclaimable_prefixes: bool = False,
    recovery_evidence: Optional[Mapping[str, Any]] = None,
) -> str:
    """Hash everything that would change what an apply actually does.

    Re-planned at apply time and compared, so a confirmation can only ever
    authorise the exact operation it was shown.

    The override flags are part of that. They were omitted, which meant a plan
    staged with defaults -- and *blocked* on `identity.match` -- produced the
    same fingerprint as one staged with `allow_identity_mismatch`, so the
    blocked plan's fingerprint could be replayed with the override to restore
    one domain's data over another's. Anything that can turn a blocking check
    into a passing one changes what apply does and belongs in the hash.
    """
    return canonical_sha256(
        {
            "manifest_checksum": manifest.checksum(),
            "backup_id": manifest.backup_id,
            "target_label": target_label,
            "mode": mode,
            "target_database": target_database,
            "target_schema": target_schema,
            "tables": sorted(tables),
            "allow_identity_mismatch": bool(allow_identity_mismatch),
            "allow_unknown_migrations": bool(allow_unknown_migrations),
            "allow_unclaimable_prefixes": bool(allow_unclaimable_prefixes),
            "recovery_evidence": dict(recovery_evidence or {}),
        }
    )


# ---------------------------------------------------------------------------
# plan_restore
# ---------------------------------------------------------------------------


def _recovery_plan_evidence(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    target_database: str,
    target_schema: str,
    recovery_source: Optional[Mapping[str, Any]],
    writer_fence: Optional[Mapping[str, Any]],
    control_cfg: Optional[Mapping[str, Any]] = None,
    provider_contract: Optional[Mapping[str, Any]] = None,
    quarantine_receipt: Optional[Mapping[str, Any]] = None,
    relocation: RelocationSource | None = None,
    backup_id: str | None = None,
    resume_restore_receipt_id: str | None = None,
    destination_quarantine_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind supplied recovery authority and relevant external allocator history."""
    from daylily_tapdb.backup.recovery import (
        recovery_family_state,
        retained_recovery_state,
        source_recovery_state,
        validate_recovery_family,
    )

    evidence: dict[str, Any] = {
        "recovery_source": dict(recovery_source)
        if recovery_source is not None
        else None,
        "writer_fence": dict(writer_fence) if writer_fence is not None else None,
        "control_target": service.inventory_target(control_cfg)
        if control_cfg
        else None,
        "control_operator": str(control_cfg["operator_user"]) if control_cfg else None,
        "provider_contract": dict(provider_contract)
        if provider_contract is not None
        else None,
        "quarantine_receipt": dict(quarantine_receipt)
        if quarantine_receipt is not None
        else None,
    }
    if relocation is not None:
        evidence["relocation"] = relocation.binding()
        evidence["destination"] = service.inventory_target(cfg)
        evidence["destination_operator"] = cfg["operator_user"]
    if recovery_source is None:
        return evidence  # Diagnostic staging does not infer recovery authority.
    destination = service.inventory_target(
        dict(cfg, database=target_database, schema_name=target_schema)
    )
    directory = service.receipts_directory(settings)
    if (
        resume_restore_receipt_id is not None
        and destination_quarantine_receipt is not None
    ):
        from daylily_tapdb.backup.continuation import review_continuation

        if not backup_id:
            raise BackupVerificationError(
                "Continuation requires the original backup ID"
            )
        destination_state, evidence["continuation"] = review_continuation(
            directory,
            target=destination,
            target_label=service.target_label(cfg),
            backup_id=backup_id,
            receipt_id=resume_restore_receipt_id,
            quarantine=destination_quarantine_receipt,
            evidence=evidence,
        )
    else:
        destination_state = retained_recovery_state(directory, target=destination)
    evidence["destination_receipts_dir"] = str(directory)
    evidence["destination_state_sha256"] = sha256_hex(
        canonical_bytes(destination_state)
    )
    family = recovery_source.get("recovery_family")
    if family is not None:
        validate_recovery_family(family, required_directory=directory)
        family_state = recovery_family_state(family)
        heads = family_state.pop("journal_heads")
        if "continuation" in evidence:
            original_heads = evidence["continuation"].pop("original_family_heads")
            if any(
                head != original_heads[root]
                for root, head in heads.items()
                if root != str(directory)
            ):
                raise BackupVerificationError(
                    "Committed allocator continuation requires unchanged source and sibling journals"
                )
        evidence["family_state_sha256"] = sha256_hex(canonical_bytes(family_state))
    if recovery_source.get("purpose") == "fenced_source_recovery":
        source = recovery_source.get("source_contract")
        directory_value = recovery_source.get("source_receipts_dir")
        if not isinstance(source, dict) or not isinstance(directory_value, str):
            raise BackupVerificationError(
                "source recovery staging requires source_contract and source_receipts_dir"
            )
        from daylily_tapdb.backup.source_contract import validate_source_contract

        validate_source_contract(source)
        if not isinstance(family, dict) or source.get("recovery_family") != family:
            raise BackupVerificationError(
                "source recovery staging requires the unchanged source recovery family"
            )
        validate_recovery_family(family, required_directory=directory_value)
        state = source_recovery_state(
            directory_value, target=source["sequence_inventory"]["target"]
        )
        evidence["source_state_sha256"] = state["state_sha256"]
    return evidence


def _require_pg16_relocation(
    cfg: Mapping[str, Any],
    manifest: BackupManifest,
    relocation: RelocationSource,
    provider_contract: Mapping[str, Any] | None,
    recovery_source: Mapping[str, Any] | None,
    quarantine_receipt: Mapping[str, Any] | None,
) -> None:
    """Admit only the final backup from the separately quarantined writer."""
    authority = recovery_source or {}
    source = authority.get("source_contract")
    family = authority.get("recovery_family")
    engine_type = relocation.config.get("engine_type")
    original = relocation.provider_contract
    version = manifest.postgres.get("server_version_num")
    if relocation.local_socket_dir is not None:
        from daylily_tapdb.backup.local_proof import validate_source

        validate_source(
            relocation.local_socket_dir, relocation.config, relocation.control
        )
    if engine_type == "compose":
        if (
            version != 160013
            or not community_observer.selected(original)
            or original.get("server_version_num") != version
            or not relocation.observer_config
            or not relocation.observer_config.is_absolute()
            or not relocation.observer_config.is_file()
        ):
            raise BackupVerificationError(
                "Compose 16.13 requires its explicit original read-only observer"
            )
    elif relocation.observer_config is not None:
        raise BackupVerificationError("Only Compose supports a source observer")
    elif engine_type == "local":
        if version != 160016 or original is not None:
            raise BackupVerificationError("Local 16.16 requires its sole owner")
    elif (
        engine_type != "aurora"
        or version != 160013
        or not original
        or original.get("engine_version") != "16.13"
        or original.get("writer_endpoint") != relocation.config.get("host")
        or original.get("cluster_resource_id")
        == (provider_contract or {}).get("cluster_resource_id")
    ):
        raise BackupVerificationError(
            "Expected the distinct original Aurora 16.13 writer"
        )
    if (
        cfg.get("engine_type") != "aurora"
        or not provider_contract
        or provider_contract.get("engine_version") != POSTGRES_VERSION
        or provider_contract.get("writer_endpoint") != cfg.get("host")
        or not provider_contract.get("cluster_resource_id")
        or not manifest.source_contract
        or not isinstance(source, Mapping)
        or not source.get("sha256")
        or source["sha256"] != manifest.source_contract.get("sha256")
        or authority.get("purpose") != "fenced_source_recovery"
        or authority.get("writer_fence") is not None
        or not isinstance(family, Mapping)
        or family != source.get("recovery_family")
        or family != manifest.source_contract.get("recovery_family")
        or not quarantine_receipt
        or quarantine_receipt.get("phase") != "quarantined"
        or family != quarantine_receipt.get("recovery_family")
    ):
        raise BackupVerificationError(
            "PostgreSQL 16 relocation requires the final quarantined source backup, "
            "its exact recovery family and a different pinned Aurora writer"
        )


@contextmanager
def _restore_plan_session(
    cfg: dict[str, Any], *, pg16_relocation: bool
) -> Iterator[Any]:
    """Read the destination catalog without opening an uncreated service schema."""
    if pg16_relocation:
        from daylily_tapdb.runtime_principal import operator_connection

        # The admitted relocation targets an existing maintenance database. Its
        # catalog must be read as the exact operator before creating the separate
        # database that will own the service schema and FORCE-RLS policies.
        with operator_connection(cfg, read_only=True) as connection:
            yield connection
        return
    with service.open_session(
        cfg, app_username="tapdb_restore_plan", connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            yield session


@_recovery_reads()
def plan_restore(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    backup_id: str,
    options: Optional[RestoreOptions] = None,
    now: Optional[datetime] = None,
    recovery_source: Optional[Mapping[str, Any]] = None,
    writer_fence: Optional[Mapping[str, Any]] = None,
    control_cfg: Optional[Mapping[str, Any]] = None,
    provider_contract: Optional[Mapping[str, Any]] = None,
    quarantine_receipt: Optional[Mapping[str, Any]] = None,
    relocation: RelocationSource | None = None,
    resume_restore_receipt_id: str | None = None,
    destination_quarantine_receipt: Mapping[str, Any] | None = None,
) -> RestorePlan:
    """Stage a restore. Reads only -- never mutates the target."""
    resolved = options or RestoreOptions()
    mode = resolved.normalized_mode()
    resuming = resume_restore_receipt_id is not None
    if (
        resuming != (destination_quarantine_receipt is not None)
        or (resuming and relocation is None)
        or "continuation" in (recovery_source or {})
    ):
        raise BackupVerificationError(
            "Relocation continuation requires both a failed restore receipt ID "
            "and the destination quarantine receipt"
        )
    is_copy = (recovery_source or {}).get("purpose") == historical.HISTORICAL_COPY
    if (
        cfg.get("historical_copy_only")
        or (control_cfg or {}).get("historical_copy_only")
    ) and not is_copy:
        raise BackupVerificationError(
            "Historical configuration cannot authorize a writer"
        )
    if relocation is not None:
        if {"eckman_owner_transition", "simulation_owner_transition"}.intersection(
            recovery_source or {}
        ):
            raise BackupVerificationError(
                "Owner transition evidence is generated by restore only"
            )
        if (
            (recovery_source or {}).get("purpose") != "fenced_source_recovery"
            or relocation.config["database"] == relocation.control["database"]
            or not _same_operator_endpoint(relocation.config, relocation.control)
            or relocation.config.get("historical_copy_only")
            or relocation.control.get("historical_copy_only")
            or any(
                relocation.config.get(key) != cfg.get(key)
                for key in (
                    "client_id",
                    "database_name",
                    "schema_name",
                    "owner_repo_name",
                    "domain_code",
                )
            )
        ):
            raise BackupVerificationError(
                "Relocation requires fenced source recovery, a distinct source control database "
                "and the original logical identity"
            )
    if (is_copy or relocation is not None) and (
        mode != MODE_ISOLATED
        or not resolved.validated_target_database()
        or resolved.target_database
        in {cfg["database"], (control_cfg or {}).get("database")}
        or not control_cfg
        or not _same_operator_endpoint(cfg, control_cfg)
        or resolved.allow_identity_mismatch
        or resolved.allow_unclaimable_prefixes
        or resolved.allow_unknown_migrations
        or resolved.keep_superseded
        or writer_fence is not None
        or (
            is_copy
            and (
                quarantine_receipt is not None
                or set(recovery_source or {}) - {"purpose", "recovery_family"}
            )
        )
    ):
        raise BackupVerificationError(
            "A historical copy or relocation requires an explicitly named new isolated database, "
            "a control database on the same destination with the same operator, "
            "and no overrides or target writer fence"
        )
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup_id)
    manifest = service._load_manifest(storage, prefix)

    pg16_relocation = False
    if relocation is not None and (
        manifest.postgres.get("server_version_num") in (160013, 160016)
        or relocation.local_socket_dir is not None
        or relocation.observer_config is not None
        or (relocation.provider_contract or {}).get("engine_version") == "16.13"
    ):
        _require_pg16_relocation(
            cfg,
            manifest,
            relocation,
            provider_contract,
            recovery_source,
            quarantine_receipt,
        )
        pg16_relocation = True
    if resuming and not pg16_relocation:
        raise BackupVerificationError(
            "Continuation requires a fenced PostgreSQL 16 relocation"
        )

    source_schema = str(manifest.target_identity.get("schema_name") or "")
    target_schema = str(resolved.target_schema or source_schema)
    if mode == MODE_IN_PLACE:
        target_database = str(cfg["database"])
        target_schema = str(cfg["schema_name"])
    else:
        target_database = str(
            resolved.target_database or isolated_database_name(cfg, backup_id=backup_id)
        )

    owner_transition: OwnerTransition | None = None
    if relocation is not None and relocation.map_simulation_operator is not None:
        if (
            not pg16_relocation
            or relocation.local_socket_dir is None
            or relocation.map_eckman_operator is not None
        ):
            raise BackupVerificationError(
                "Simulation mapping requires only the isolated local PG16 socket relocation"
            )
        owner_transition = simulation_owner.admit(
            pair=relocation.map_simulation_operator,
            source=relocation.config,
            source_control=relocation.control,
            destination=cfg,
            target_database=target_database,
            target_schema=target_schema,
            source_contract=(recovery_source or {})["source_contract"],
            descriptor=manifest.source_contract or {},
        )
    elif relocation is not None and relocation.map_eckman_operator is not None:
        if not pg16_relocation or not relocation.observer_config:
            raise BackupVerificationError(
                "Owner mapping requires an admitted isolated Eckman PG16 relocation"
            )
        owner_transition = eckman_owner.admit(
            pair=relocation.map_eckman_operator,
            source=relocation.config,
            source_control=relocation.control,
            observer=relocation.provider_contract or {},
            destination=cfg,
            target_database=target_database,
            target_schema=target_schema,
            source_contract=(recovery_source or {})["source_contract"],
            descriptor=manifest.source_contract or {},
        )

    checks: list[CheckResult] = []
    if target_schema != source_schema:
        checks.append(
            CheckResult(
                id="target.schema_identity",
                status=STATUS_FAIL,
                detail=(
                    "identity-preserving restore requires the exact source schema name; "
                    "schema renaming needs a separately reviewed conversion contract"
                ),
            )
        )
    # Class first. This was only enforced inside `_restore_archive`, which runs
    # after the safety backup and after the live schema has been renamed aside
    # -- so restoring a template-pack in place cost a full safety backup, an
    # ACCESS EXCLUSIVE lock, and a window where the live schema name did not
    # exist, before refusing. The module's rule is that every check runs before
    # anything is mutated.
    checks.append(_check_restorable_class(manifest))
    scope_check = _check_restore_scope(cfg, manifest, mode=mode)
    checks.append(scope_check)
    checks.extend(_check_artifact_integrity(cfg, settings, backup_id))
    checks.append(
        _check_migration_inventory(
            manifest, allow_unknown=resolved.allow_unknown_migrations
        )
    )
    checks.append(
        _check_identity(cfg, manifest, allow_mismatch=resolved.allow_identity_mismatch)
    )
    checks.append(_check_governance(cfg, manifest))
    checks.append(
        _check_prefix_claimability(
            cfg,
            manifest,
            allow_unclaimable=resolved.allow_unclaimable_prefixes,
            historical_copy=is_copy,
            relocation_config=(
                relocation.config if pg16_relocation and relocation else None
            ),
            source_contract=(
                recovery_source["source_contract"]
                if pg16_relocation and recovery_source
                else None
            ),
        )
    )
    checks.append(_check_restore_client_version(manifest))
    if not resuming:
        checks.append(_check_disk_space(manifest, settings, storage))
        checks.append(
            _check_target_emptiness(
                cfg,
                mode=mode,
                target_database=target_database,
                target_schema=target_schema,
                require_new=is_copy or relocation is not None,
            )
        )

    # Stage the artifact once so policy statements can be read out of it; the
    # roles a policy grants to are not in the table of contents.
    import shutil as _shutil
    import tempfile as _tempfile

    staged_dir = Path(_tempfile.mkdtemp(prefix="tapdb-preflight-"))
    try:
        archive_path: Optional[Path] = None
        if manifest.included_assets:
            asset = manifest.included_assets[0]
            try:
                archive_path = storage.get_file(
                    f"{prefix}/{asset.name}", staged_dir / asset.name
                )
            except Exception:  # pragma: no cover - integrity check already failed
                archive_path = None

        try:
            with _restore_plan_session(cfg, pg16_relocation=pg16_relocation) as session:
                versions = introspect.server_version(session)
                checks.append(_check_version_compatibility(manifest, versions))
                checks.append(
                    _check_rls_roles(
                        session,
                        manifest,
                        archive_path=archive_path,
                        require_resolution=pg16_relocation,
                        owner_transition=owner_transition,
                    )
                )
                if not resuming:
                    checks.append(
                        _check_createdb_privilege(
                            session, mode=mode, require_new=pg16_relocation
                        )
                    )
                checks.append(_check_active_connections(session, str(cfg["database"])))
        except Exception as exc:
            raise _PreflightSessionError(str(exc)) from exc
    except _PreflightSessionError as exc:
        checks.append(
            CheckResult(
                id="target.reachable",
                status=STATUS_FAIL,
                detail=f"could not read the target: {exc}",
            )
        )
    finally:
        _shutil.rmtree(staged_dir, ignore_errors=True)

    recovery_evidence = _recovery_plan_evidence(
        cfg,
        settings,
        target_database=target_database,
        target_schema=target_schema,
        recovery_source=recovery_source,
        writer_fence=writer_fence,
        control_cfg=control_cfg,
        provider_contract=provider_contract,
        quarantine_receipt=quarantine_receipt,
        relocation=relocation,
        backup_id=backup_id,
        resume_restore_receipt_id=resume_restore_receipt_id,
        destination_quarantine_receipt=destination_quarantine_receipt,
    )
    fingerprint = compute_plan_fingerprint(
        manifest=manifest,
        target_label=service.target_label(cfg),
        mode=mode,
        target_database=target_database,
        target_schema=target_schema,
        tables=sorted(manifest.row_counts),
        allow_identity_mismatch=resolved.allow_identity_mismatch,
        allow_unknown_migrations=resolved.allow_unknown_migrations,
        allow_unclaimable_prefixes=resolved.allow_unclaimable_prefixes,
        recovery_evidence=recovery_evidence,
    )

    return RestorePlan(
        backup_id=backup_id,
        mode=mode,
        target_database=target_database,
        target_schema=target_schema,
        source_schema=source_schema,
        source_label=manifest.target_identity.get("target_label"),
        required_confirm_target=service.target_label(cfg),
        confirmation_required=confirmation_required(cfg, mode),
        plan_fingerprint=fingerprint,
        steps=(
            ["refuse in-place restore: archive is not physically schema-complete"]
            if mode == MODE_IN_PLACE and scope_check.failed
            else _describe_steps(
                mode=mode,
                target_database=target_database,
                target_schema=target_schema,
                keep_superseded=resolved.keep_superseded,
                source_schema=source_schema,
                owner_transition=owner_transition,
                resume_restore_receipt_id=resume_restore_receipt_id,
            )
        )
        + (
            [
                "protect the historical copy against writes and retain operator-only access"
            ]
            if is_copy
            else []
        ),
        checks=checks,
        options=resolved.to_payload(),
        recovery=recovery_evidence,
        owner_transition=owner_transition,
        pg16_relocation=pg16_relocation,
    )


def _check_restore_scope(
    cfg: dict[str, Any], manifest: BackupManifest, *, mode: str
) -> CheckResult:
    """Require signed evidence that ``full`` is physically schema-complete."""
    del cfg, mode
    recorded = manifest.target_identity.get("data_scope")
    if not isinstance(recorded, dict):
        return CheckResult(
            id="identity.data_scope",
            status=STATUS_FAIL,
            detail="full backup does not declare physical-schema capture scope",
        )

    expected = {
        "mode": "physical_schema",
        "tenant_id": None,
        "row_security": "verified_complete_operator",
        "physical_schema_complete": True,
        "restore_mode": "isolated_or_in_place",
    }
    actual = {
        "mode": str(recorded.get("mode") or "").strip(),
        "tenant_id": str(recorded.get("tenant_id") or "").strip() or None,
        "row_security": str(recorded.get("row_security") or "").strip(),
        "physical_schema_complete": recorded.get("physical_schema_complete") is True,
        "restore_mode": str(recorded.get("restore_mode") or "").strip(),
    }
    if actual != expected:
        return CheckResult(
            id="identity.data_scope",
            status=STATUS_FAIL,
            detail="full backup is not authenticated as physically schema-complete",
            data={"recorded": actual, "required": expected},
        )

    return CheckResult(
        id="identity.data_scope",
        status=STATUS_PASS,
        detail="operator-authenticated archive is physically schema-complete",
        data=actual,
    )


def _check_restorable_class(manifest: BackupManifest) -> CheckResult:
    """Only a full logical backup can be fed to pg_restore.

    A template-pack is a JSON export and a provider-snapshot is a receipt for
    something the cloud provider holds; neither is an archive.
    """
    restorable = manifest.backup_class == BACKUP_CLASS_FULL
    return CheckResult(
        id="backup.restorable_class",
        status=STATUS_PASS if restorable else STATUS_FAIL,
        detail=(
            f"class {manifest.backup_class!r} can be restored"
            if restorable
            else (
                f"class {manifest.backup_class!r} cannot be restored with "
                "pg_restore; only full logical backups can"
            )
        ),
        data={"backup_class": manifest.backup_class},
    )


def _describe_steps(
    *,
    mode: str,
    target_database: str,
    target_schema: str,
    keep_superseded: bool,
    source_schema: str = "",
    owner_transition: OwnerTransition | None = None,
    resume_restore_receipt_id: str | None = None,
) -> list[str]:
    """Human-readable account of exactly what apply will do."""
    if source_schema and source_schema != target_schema:
        return [
            "refuse schema rename: a separately reviewed conversion contract is required"
        ]
    if resume_restore_receipt_id is not None:
        return [
            f"continue failed restore {resume_restore_receipt_id} on {target_database}",
            "retain the original source quarantine and close the reviewed destination gate",
            "reuse the imported schema and committed allocator receipt",
            "finish audit installation, defer runtime grants and run post-restore verification",
            "release the destination fence only after successful verification",
        ]
    if mode == MODE_ISOLATED:
        steps = [
            f"CREATE DATABASE {target_database} TEMPLATE template0",
            (
                f"import into {target_database} and transfer "
                f"{len(owner_transition.policy_tables)} canonical owner policies "
                f"from {owner_transition.source} to {owner_transition.destination} in one transaction"
                if owner_transition is not None
                else f"pg_restore --single-transaction into {target_database}"
            ),
        ]
        steps += [
            "run post-restore verification",
            "on failure: retain the isolated target and external recovery evidence",
        ]
        return steps
    return [
        "create a safety backup of the current target (precondition)",
        f"ALTER SCHEMA {target_schema} RENAME TO {target_schema}_superseded_<ts>",
        f"pg_restore --single-transaction recreates {target_schema}",
        "run post-restore verification against the restored schema",
        (
            "on success: keep the superseded schema"
            if keep_superseded
            else "on success: DROP SCHEMA <superseded> CASCADE"
        ),
        "on failure: drop the partial schema and rename the original back",
    ]


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def _require_policy_allows(cfg: dict[str, Any], *, operation: str) -> None:
    policy = str(cfg.get("destructive_operations") or POLICY_CONFIRM_REQUIRED).strip()
    if policy == POLICY_BLOCKED:
        raise BackupPolicyBlockedError(
            f"Destructive operation '{operation}' is blocked for target "
            f"{service.target_label(cfg)}.",
            detail={"policy": policy, "operation": operation},
        )


def confirmation_required(cfg: dict[str, Any], mode: str) -> bool:
    """Whether this restore demands the typed target label.

    Per the plan, only an in-place restore does -- an isolated restore builds a
    separate database and never touches live data, so exacting a typed label
    for it is friction without safety.

    This is the *single* definition. ``restore_backup`` enforces it, the staged
    plan advertises it, and the surfaces render from it. When a surface decided
    this for itself, the GUI ended up demanding a label for isolated restores
    that the service then ignored -- a form asserting a control that did not
    exist.
    """
    if mode != MODE_IN_PLACE:
        return False
    policy = str(cfg.get("destructive_operations") or POLICY_CONFIRM_REQUIRED).strip()
    return policy != POLICY_ALLOWED


def _require_confirmation(cfg: dict[str, Any], confirm_target: Optional[str]) -> None:
    if not confirmation_required(cfg, MODE_IN_PLACE):
        return
    expected = service.target_label(cfg)
    if confirm_target != expected:
        raise RestoreConfirmationError(
            "Typed confirmation does not match the target label.",
            detail={"required_confirm_target": expected},
        )


# ---------------------------------------------------------------------------
# restore_backup
# ---------------------------------------------------------------------------


@_recovery_reads()
def restore_backup(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    backup_id: str,
    options: Optional[RestoreOptions] = None,
    confirm_target: Optional[str] = None,
    plan_fingerprint: Optional[str] = None,
    dry_run: bool = False,
    actor: Optional[Actor] = None,
    now: Optional[datetime] = None,
    record_receipt: bool = True,
    writer_fence: Optional[Mapping[str, Any]] = None,
    recovery_source: Optional[Mapping[str, Any]] = None,
    control_cfg: Optional[Mapping[str, Any]] = None,
    provider_contract: Optional[Mapping[str, Any]] = None,
    quarantine_receipt: Optional[Mapping[str, Any]] = None,
    relocation: RelocationSource | None = None,
    resume_restore_receipt_id: str | None = None,
    destination_quarantine_receipt: Mapping[str, Any] | None = None,
) -> RestoreResult:
    """Apply a restore, after re-staging and re-checking everything.

    ``record_receipt=False`` is for callers that own the audit record
    themselves -- a rehearsal is not a restore, and logging it as one would
    put drills that never touched live data into the restore trail.
    """
    resolved = options or RestoreOptions()
    mode = resolved.normalized_mode()
    resolved_actor = actor or Actor(surface=SURFACE_CLI)

    # Re-stage rather than trust what the caller was shown.
    plan = plan_restore(
        cfg,
        settings,
        backup_id=backup_id,
        options=resolved,
        now=now,
        recovery_source=recovery_source,
        writer_fence=writer_fence,
        control_cfg=control_cfg,
        provider_contract=provider_contract,
        quarantine_receipt=quarantine_receipt,
        relocation=relocation,
        resume_restore_receipt_id=resume_restore_receipt_id,
        destination_quarantine_receipt=destination_quarantine_receipt,
    )

    if plan_fingerprint is not None and plan_fingerprint != plan.plan_fingerprint:
        raise RestoreStageStaleError(
            "The staged plan no longer matches current state; re-stage and "
            "confirm again.",
            detail={
                "staged": plan_fingerprint,
                "current": plan.plan_fingerprint,
            },
        )

    is_copy = (recovery_source or {}).get("purpose") == historical.HISTORICAL_COPY
    if (is_copy or relocation is not None) and not dry_run and not plan_fingerprint:
        raise BackupVerificationError(
            "Historical copy or relocation requires its reviewed plan fingerprint"
        )
    if dry_run:
        return RestoreResult(
            backup_id=backup_id,
            historical_copy=is_copy,
            principal_binding_required=not is_copy,
            mode=mode,
            target_database=plan.target_database,
            target_schema=plan.target_schema,
            checks=plan.checks,
            dry_run=True,
            plan=plan,
        )

    if mode == MODE_IN_PLACE:
        _require_policy_allows(cfg, operation="restore in place")
        _require_confirmation(cfg, confirm_target)

    if not plan.ok:
        raise BackupVerificationError(
            "Restore preflight failed; the target was not modified.",
            detail={"checks": [c.to_payload() for c in plan.blocking]},
        )

    from daylily_tapdb.backup import recovery

    if not resolved.target_database and mode == MODE_ISOLATED:
        raise BackupVerificationError(
            "isolated apply requires an explicitly named target_database"
        )
    if not recovery_source:
        raise BackupVerificationError(
            "restore apply requires explicit recovery_source evidence"
        )
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup_id)
    manifest = service._load_manifest(storage, prefix)
    if not manifest.sequence_inventory or not manifest.source_contract:
        raise BackupVerificationError(
            "restore requires a complete source contract and allocator inventory"
        )
    if plan.target_schema != plan.source_schema:
        raise BackupVerificationError(
            "identity-preserving restore requires the exact source schema name; "
            "schema renaming needs a separately reviewed conversion contract"
        )
    target_cfg = dict(
        cfg,
        database=plan.target_database,
        schema_name=plan.target_schema,
        sequence_mappings=manifest.sequence_inventory["sequence_mappings"],
    )
    target = service.inventory_target(target_cfg)
    inventories: list[dict[str, Any]] = []
    source_floors: list[dict[str, Any]] = []
    recovery_evidence = dict(recovery_source)
    if "continuation" in plan.recovery:
        link = plan.recovery["continuation"]
        recovery_evidence["continuation"] = {
            "failed_restore_receipt_id": link["failed_restore_receipt_id"],
            "prior_operation_id": link["prior_operation_id"],
            "sequence_commit_receipt_id": link["sequence_commit_receipt_id"],
            "destination_quarantine_sha256": link["destination_quarantine_receipt"][
                "sha256"
            ],
        }
    if plan.owner_transition is not None:
        recovery_evidence[plan.owner_transition.receipt_key] = (
            plan.owner_transition.receipt()
        )
    family = recovery_source.get("recovery_family")
    if manifest.source_contract.get("recovery_family") != family:
        raise BackupVerificationError(
            "restore must retain the backup's exact recovery family"
        )
    if family is not None:
        recovery.validate_recovery_family(
            family, required_directory=service.receipts_directory(settings)
        )
        recovery.require_family_member(family, manifest.sequence_inventory)
    purpose = recovery_source.get("purpose")
    if purpose in {"isolated_rehearsal", historical.HISTORICAL_COPY}:
        if mode != MODE_ISOLATED:
            raise BackupVerificationError(
                "isolated_rehearsal evidence cannot authorize in-place recovery"
            )
    elif purpose == "fenced_source_recovery":
        from contextlib import nullcontext

        from daylily_tapdb.backup.source_contract import (
            capture_source_contract,
            verify_source_contract,
        )
        from daylily_tapdb.runtime_principal import operator_session
        from daylily_tapdb.sequences import (
            validate_writer_fence,
            validate_writer_quarantine,
        )

        source = recovery_source.get("source_contract")
        source_fence = recovery_source.get("writer_fence")
        source_receipts_dir = recovery_source.get("source_receipts_dir")
        if (
            not isinstance(source, dict)
            or (not isinstance(source_fence, dict) and quarantine_receipt is None)
            or not isinstance(source_receipts_dir, str)
            or not isinstance(family, dict)
            or source.get("recovery_family") != family
        ):
            raise BackupVerificationError(
                "final source contract, verified writer fence and explicit source_receipts_dir are required"
            )
        recovery.validate_recovery_family(
            family, required_directory=source_receipts_dir
        )
        source_cfg = dict(
            relocation.config if relocation is not None else cfg,
            sequence_mappings=source["sequence_inventory"]["sequence_mappings"],
        )
        source_control_cfg = (
            relocation.control if relocation is not None else control_cfg
        )
        source_provider = (
            relocation.provider_contract
            if relocation is not None
            else provider_contract
        )
        relocation_source_16 = relocation is not None and manifest.postgres.get(
            "server_version_num"
        ) in (160013, 160016)
        if relocation is not None:
            recovery_evidence["relocation"] = relocation.binding()
        from daylily_tapdb.identity_inventory import with_inventory_limits

        source_cfg = with_inventory_limits(source_cfg, source["identity_inventory"])
        if quarantine_receipt is not None and (
            source_control_cfg is None
            or source_control_cfg["database"] == source_cfg["database"]
        ):
            raise BackupVerificationError(
                "quarantined source capture requires an explicit different control database"
            )
        source_session = operator_session
        if relocation is not None and relocation.local_socket_dir is not None:
            from functools import partial

            from daylily_tapdb.backup.local_proof import proof_session

            source_session = partial(
                proof_session, socket_dir=relocation.local_socket_dir
            )
        control_context = (
            source_session(source_control_cfg, isolation_level="REPEATABLE READ")
            if source_control_cfg is not None
            else nullcontext(None)
        )
        source_observer = (
            community_observer.community_observer(
                relocation.observer_config,
                source_control_cfg,
                source_provider,
                relocation_source=True,
            )
            if relocation is not None and relocation.observer_config is not None
            else nullcontext()
        )
        with (
            source_observer,
            control_context as source_control,
            source_session(source_cfg, isolation_level="REPEATABLE READ") as connection,
        ):
            with connection.begin():
                if quarantine_receipt is not None:
                    validate_writer_quarantine(
                        connection,
                        control_connection=source_control,
                        quarantine_receipt=quarantine_receipt,
                        receipts_dir=Path(source_receipts_dir),
                        provider_contract=source_provider,
                        recovery_family=family,
                        relocation_source_16=relocation_source_16,
                    )
                actual = capture_source_contract(
                    connection,
                    schema_name=str(cfg["schema_name"]),
                    target=service.inventory_target(source_cfg),
                    source_version=str(source["source_version"]),
                    recovery_family=family,
                )
                verify_source_contract(source, actual)
                # No later step uses the live table inventory. Retain its
                # allocator evidence while the reviewed contract stays intact.
                actual_sequences = actual["sequence_inventory"]
                del actual
                if quarantine_receipt is not None:
                    source_proof = validate_writer_quarantine(
                        connection,
                        control_connection=source_control,
                        quarantine_receipt=quarantine_receipt,
                        receipts_dir=Path(source_receipts_dir),
                        provider_contract=source_provider,
                        recovery_family=family,
                        relocation_source_16=relocation_source_16,
                    )
                    recovery_evidence["source_quarantine_verification"] = source_proof
                else:
                    assert isinstance(source_fence, Mapping)
                    validate_writer_fence(connection, actual_sequences, source_fence)
                source_history = recovery.source_recovery_state(
                    source_receipts_dir, target=actual_sequences["target"]
                )
                source_floors.extend(source_history["floors"])
                inventories.extend(source_history["inventories"])
                inventories.append(actual_sequences)
                recovery_evidence["source_recovery_state_sha256"] = source_history[
                    "state_sha256"
                ]
    else:
        raise BackupVerificationError(
            "unknown recovery purpose; an old dump alone cannot recover later allocations"
        )
    retained = recovery.retained_recovery_state(
        service.receipts_directory(settings), target=target
    )
    if family is not None:
        family_state = recovery.recovery_family_state(family)
        source_floors.extend(family_state["floors"])
        inventories.extend(family_state["inventories"])
    # Retained inventories contribute floors. The archive defines the imported
    # mappings, including the last inventory used for interrupted reconciliation.
    inventories.append(manifest.sequence_inventory)
    recovery.require_retained_definitions(
        manifest.sequence_inventory, inventories + retained["inventories"]
    )
    fresh_recovery_evidence = _recovery_plan_evidence(
        cfg,
        settings,
        target_database=plan.target_database,
        target_schema=plan.target_schema,
        recovery_source=recovery_source,
        writer_fence=writer_fence,
        control_cfg=control_cfg,
        provider_contract=provider_contract,
        quarantine_receipt=quarantine_receipt,
        relocation=relocation,
        backup_id=backup_id,
        resume_restore_receipt_id=resume_restore_receipt_id,
        destination_quarantine_receipt=destination_quarantine_receipt,
    )
    if fresh_recovery_evidence != plan.recovery:
        raise RestoreStageStaleError(
            "Recovery evidence changed after staging; re-stage before import"
        )
    journal = recovery.begin_recovery(
        service.receipts_directory(settings),
        target=target,
        inventories=inventories,
        evidence=recovery_evidence,
        actor=resolved_actor,
        floors=source_floors,
        recovery_family=family,
    )

    # Populated by ``_restore_in_place`` as soon as the safety backup is
    # published, so the failure receipt below can name it even though no
    # ``RestoreResult`` came back.
    progress: dict[str, Any] = {}
    try:
        if mode == MODE_ISOLATED:
            result = _restore_isolated(
                cfg,
                settings,
                target_cfg=target_cfg,
                plan=plan,
                backup_id=backup_id,
                writer_fence=writer_fence,
                journal=journal,
                actor=resolved_actor,
                control_cfg=control_cfg,
                provider_contract=provider_contract,
            )
        else:
            result = _restore_in_place(
                cfg,
                settings,
                target_cfg=target_cfg,
                plan=plan,
                backup_id=backup_id,
                keep_superseded=resolved.keep_superseded,
                actor=resolved_actor,
                now=now,
                progress=progress,
                writer_fence=writer_fence,
                journal=journal,
                source_contract=recovery_source.get("source_contract"),
            )
    except Exception as exc:
        retained = recovery.retained_recovery_state(
            service.receipts_directory(settings), target=target, require_terminal=False
        )
        if journal["operation_id"] in retained["pending"]:
            recovery.finish_recovery(
                service.receipts_directory(settings),
                journal,
                phase="ambiguous",
                actor=resolved_actor,
                error=str(exc),
            )
        if record_receipt:
            write_receipt(
                service.receipts_directory(settings),
                operation=OPERATION_RESTORE,
                status=STATUS_FAILED,
                actor=resolved_actor,
                backup_id=backup_id,
                target_label=service.target_label(cfg),
                # A failed in-place restore is exactly when the safety backup
                # matters most -- the target was touched and rolled back, and if
                # that rollback degraded, this backup is the only copy of
                # production. Omitting the id here left an English sentence in
                # the manifest note as the sole link.
                detail={
                    "mode": mode,
                    "error": str(exc),
                    "safety_backup_id": progress.get("safety_backup_id"),
                },
                receipt_mirror=settings.get("receipt_mirror") or {},
            )
        raise

    receipt = (
        write_receipt(
            service.receipts_directory(settings),
            operation=OPERATION_RESTORE,
            status=STATUS_SUCCEEDED if result.ok else STATUS_FAILED,
            actor=resolved_actor,
            backup_id=backup_id,
            target_label=service.target_label(cfg),
            detail={
                "mode": mode,
                "target_database": result.target_database,
                "target_schema": result.target_schema,
                "quarantined": result.quarantined,
                "safety_backup_id": result.safety_backup_id,
                # Advancing a sequence past what the archive recorded is a
                # deliberate divergence from the backup. It belongs in the
                # audit trail, not just in the returned object.
                "sequences_advanced": result.sequences_advanced,
                "historical_copy": result.historical_copy,
                **(
                    {"continuation": recovery_evidence["continuation"]}
                    if "continuation" in recovery_evidence
                    else {}
                ),
                # The post-restore verdicts, so "succeeded" is backed by the
                # evidence rather than asserted on its own.
                "checks": service.compact_checks(result.checks),
            },
            receipt_mirror=settings.get("receipt_mirror") or {},
        )
        if record_receipt
        else None
    )

    # ``replace`` rather than rebuilding field by field. The rebuilt version
    # silently dropped ``sequences_advanced``, so an in-place restore that had
    # correctly advanced a sequence reported that it had not -- the fix worked
    # and the audit trail said otherwise. Any field added later would have been
    # lost the same way.
    return replace(
        result,
        receipt_id=receipt.receipt_id if receipt else None,
        plan=plan,
    )


def _admin_sql(
    cfg: dict[str, Any], sql: str, *, database: Optional[str] = None
) -> None:
    """Run one maintenance statement, raising on failure."""
    operator_cfg = service.connection_config_for_role(cfg, "operator")
    result = engine.run_command(
        engine.build_psql_command(
            operator_cfg,
            sql=sql,
            database=database if database is not None else str(cfg["database"]),
        ),
        env=engine.client_env(operator_cfg),
    )
    if not result.ok:
        raise BackupVerificationError(
            f"Maintenance statement failed: {result.output[:300]}",
            detail={"sql": sql},
        )


def _restore_archive(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    backup_id: str,
    database: str,
    owner_transition: OwnerTransition | None = None,
) -> None:
    """Fetch the artifact and run pg_restore into ``database``."""
    import shutil as _shutil
    import tempfile as _tempfile

    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup_id)
    manifest = service._load_manifest(storage, prefix)
    if manifest.backup_class != BACKUP_CLASS_FULL:
        raise BackupVerificationError(
            f"Backup class {manifest.backup_class!r} cannot be restored with "
            "pg_restore; only full logical backups can.",
        )

    staged = Path(_tempfile.mkdtemp(prefix="tapdb-restore-"))
    try:
        asset = manifest.included_assets[0]
        local = storage.get_file(f"{prefix}/{asset.name}", staged / asset.name)
        operator_cfg = service.connection_config_for_role(cfg, "operator")
        if owner_transition is not None:
            restore = (
                engine.restore_simulation_archive
                if isinstance(owner_transition, simulation_owner.OwnerTransition)
                else engine.restore_eckman_archive
            )
            restore(
                operator_cfg,
                archive_path=local,
                database=database,
                owner_transition=owner_transition,
            )
            return
        result = engine.run_command(
            engine.build_pg_restore_command(
                operator_cfg, archive_path=local, database=database
            ),
            env=engine.client_env(operator_cfg),
        )
        if not result.ok:
            raise BackupVerificationError(
                f"pg_restore failed: {result.output[:400]}",
                detail={"database": database},
            )
    finally:
        _shutil.rmtree(staged, ignore_errors=True)


def _database_exists(cfg: dict[str, Any], database: str) -> bool:
    """Return whether a database exists on the target cluster.

    The name is quoted as a *literal* here, not an identifier -- it lands
    inside ``'...'``. Interpolating it raw would let an operator-supplied
    ``--target-database`` inject SQL that runs with restore privileges.
    """
    operator_cfg = service.connection_config_for_role(cfg, "operator")
    result = engine.run_command(
        engine.build_psql_command(
            operator_cfg,
            sql=(
                "SELECT 1 FROM pg_database WHERE datname = " + quote_literal(database)
            ),
            database=str(cfg["database"]),
        ),
        env=engine.client_env(operator_cfg),
    )
    if not result.ok:
        raise BackupVerificationError(
            "explicit control database could not inspect restore target existence"
        )
    return bool(result.stdout.strip())


def _import_isolated_target(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    maintenance_cfg: dict[str, Any],
    target_cfg: dict[str, Any],
    plan: RestorePlan,
    backup_id: str,
    writer_fence: Optional[Mapping[str, Any]],
    journal: Mapping[str, Any],
    actor: Actor,
) -> bool:
    """Run the fresh import path. Continuations never enter this function."""
    database = plan.target_database
    new_database = not _database_exists(maintenance_cfg, database)
    is_copy = journal["evidence"]["purpose"] == historical.HISTORICAL_COPY
    if (is_copy or "relocation" in plan.recovery) and not new_database:
        raise BackupVerificationError(
            "Historical copy or relocation requires a new database"
        )
    if new_database:
        _admin_sql(
            maintenance_cfg,
            f"CREATE DATABASE {quote_ident(database)} TEMPLATE template0",
        )
        operator = str(service.connection_config_for_role(cfg, "operator")["user"])
        _admin_sql(
            cfg,
            f"REVOKE CONNECT ON DATABASE {quote_ident(database)} FROM PUBLIC; "
            f"GRANT CONNECT ON DATABASE {quote_ident(database)} TO {quote_ident(operator)}",
            database=database,
        )
    _validate_isolated_import_gate(target_cfg)
    if not new_database:
        _validate_restore_gate(
            target_cfg, writer_fence=writer_fence, new_database=False
        )
    from daylily_tapdb.backup.recovery import observe_recovery
    from daylily_tapdb.runtime_principal import operator_connection

    with operator_connection(
        target_cfg, isolation_level="REPEATABLE READ"
    ) as connection:
        observe_recovery(
            connection, service.receipts_directory(settings), journal, actor=actor
        )
    _restore_archive(
        cfg,
        settings,
        backup_id=backup_id,
        database=database,
        owner_transition=plan.owner_transition,
    )
    _rename_restored_schema(
        cfg,
        database=database,
        source_schema=plan.source_schema,
        target_schema=plan.target_schema,
    )
    return new_database


def _restore_isolated(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    target_cfg: dict[str, Any],
    plan: RestorePlan,
    backup_id: str,
    writer_fence: Optional[Mapping[str, Any]],
    journal: Mapping[str, Any],
    actor: Actor,
    control_cfg: Optional[Mapping[str, Any]] = None,
    provider_contract: Optional[Mapping[str, Any]] = None,
) -> RestoreResult:
    """Import an isolated target, then fence its retained verification session."""
    database = plan.target_database
    maintenance_cfg = dict(control_cfg) if control_cfg is not None else cfg
    continuation = plan.recovery.get("continuation")
    establish_fence = continuation is not None or _import_isolated_target(
        cfg,
        settings,
        maintenance_cfg=maintenance_cfg,
        target_cfg=target_cfg,
        plan=plan,
        backup_id=backup_id,
        writer_fence=writer_fence,
        journal=journal,
        actor=actor,
    )
    is_copy = journal["evidence"]["purpose"] == historical.HISTORICAL_COPY
    checks, advanced = _finalize_restored_target(
        target_cfg,
        settings,
        backup_id=backup_id,
        journal=journal,
        actor=actor,
        establish_writer_fence=establish_fence,
        writer_fence=writer_fence,
        control_cfg=maintenance_cfg if establish_fence else None,
        provider_contract=provider_contract,
        owner_transition=plan.owner_transition,
        pg16_relocation=plan.pg16_relocation,
        continuation=continuation,
    )
    return RestoreResult(
        backup_id=backup_id,
        mode=MODE_ISOLATED,
        historical_copy=is_copy,
        principal_binding_required=not is_copy,
        target_database=database,
        target_schema=plan.target_schema,
        checks=checks,
        quarantined=any(check.failed for check in checks),
        sequences_advanced=advanced,
    )


def _validate_isolated_import_gate(cfg: dict[str, Any]) -> None:
    """Verify narrow import access; this is NOT an allocator writer fence.

    A newly created isolated database has no runtime grants. PostgreSQL
    infrastructure superusers can still connect here (including Aurora's
    rdsadmin). No allocator safety claim is made until the final retained
    maintenance session closes ALLOW_CONNECTIONS and validates all sessions.
    """
    from daylily_tapdb.runtime_principal import operator_connection

    with operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        row = (
            connection.execute(
                text(
                    "SELECT d.datdba=r.oid AS operator_owns, d.datallowconn, "
                    "EXISTS (SELECT 1 FROM aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a "
                    "WHERE a.grantee=0 AND a.privilege_type='CONNECT') AS public_connect "
                    "FROM pg_database d CROSS JOIN pg_roles r "
                    "WHERE d.datname=current_database() AND r.rolname=session_user"
                )
            )
            .mappings()
            .one()
        )
        application_logins = (
            connection.execute(
                text(
                    "SELECT rolname FROM pg_roles WHERE rolcanlogin AND NOT rolsuper "
                    "AND rolname<>session_user "
                    "AND has_database_privilege(oid, current_database(), 'CONNECT') ORDER BY rolname"
                )
            )
            .scalars()
            .all()
        )
        if (
            not row["operator_owns"]
            or not row["datallowconn"]
            or row["public_connect"]
            or application_logins
        ):
            raise BackupVerificationError(
                "new isolated database lacks its narrow operator-only import grants",
                detail={"application_logins": list(application_logins)},
            )
        # The archive must create the schema; never import over an existing one.
        if connection.execute(
            text("SELECT 1 FROM pg_namespace WHERE nspname=:schema"),
            {"schema": cfg["schema_name"]},
        ).first():
            raise BackupVerificationError("isolated restore schema already exists")


def _validate_restore_gate(
    cfg: dict[str, Any],
    *,
    writer_fence: Optional[Mapping[str, Any]],
    new_database: bool,
) -> dict[str, Any]:
    from daylily_tapdb.identity_inventory import physical_target, validate_target
    from daylily_tapdb.sequences import validate_writer_fence

    if (
        writer_fence is not None
        and writer_fence.get("mode") == "database_connections_disabled"
    ):
        raise BackupVerificationError(
            "pg_restore requires a new connection; an existing target with "
            "ALLOW_CONNECTIONS=false cannot use this restore lifecycle"
        )

    with service.open_session(
        cfg, app_username="tapdb_restore_fence", connection_role="operator"
    ) as manager:
        with introspect.snapshot_transaction(manager) as (connection, _snapshot):
            target = validate_target(
                service.inventory_target(cfg), str(cfg["schema_name"])
            )
            physical = physical_target(connection, target)
            if new_database:
                operator = connection.execute(text("SELECT session_user")).scalar_one()
                fence = {
                    "mode": "exclusive_database_connect",
                    "database_oid": physical["database_oid"],
                    "operator_role": operator,
                }
            elif writer_fence is not None:
                fence = dict(writer_fence)
            else:
                raise BackupVerificationError(
                    "existing restore target requires its explicit physical writer fence"
                )
            validate_writer_fence(
                connection, {"target": target, "physical_target": physical}, fence
            )
            return fence


def _rollback_in_place(
    cfg: dict[str, Any],
    *,
    database: str,
    schema: str,
    superseded: str,
) -> None:
    """Put the original schema back, whatever else fails.

    Ordering and error handling both matter here, because this runs while the
    live schema name is occupied by data that failed verification:

    * the drop is attempted first, but a failure must not abort the rollback --
      the rename-back is what restores service, and leaving it unattempted is
      strictly worse than leaving a stray schema behind;
    * if the rename-back cannot be completed, that is escalated, because the
      target is now in a state no operator would infer from the original
      error: the live name is missing or wrong and the real data is parked
      under ``superseded``. Saying so explicitly is the only safe outcome.

    The caller re-raises the original failure, which is the one that explains
    *why* the restore was rolled back.
    """
    drop_error: Optional[Exception] = None
    try:
        _admin_sql(
            cfg,
            f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE",
            database=database,
        )
    except Exception as exc:  # noqa: BLE001 - recovery must continue regardless
        drop_error = exc

    try:
        _admin_sql(
            cfg,
            f"ALTER SCHEMA {quote_ident(superseded)} RENAME TO {quote_ident(schema)}",
            database=database,
        )
    except Exception as exc:
        raise BackupVerificationError(
            "Restore failed AND the rollback could not restore the original "
            f"schema. The previous data is intact under {superseded!r} in "
            f"{database!r} and must be renamed back to {schema!r} by hand "
            "before the target is used.",
            detail={
                "database": database,
                "schema": schema,
                "superseded_schema": superseded,
                "rename_error": str(exc),
                "drop_error": str(drop_error) if drop_error else None,
            },
        ) from exc


def _rename_restored_schema(
    cfg: dict[str, Any],
    *,
    database: str,
    source_schema: str,
    target_schema: str,
) -> None:
    """Rename a freshly restored schema to the requested name.

    A no-op when the names match, which is the common case.

    Safe by construction: the schema contains no hard-coded schema names,
    ``nextval`` calls are unqualified, and IDENTITY columns link by OID -- so
    renaming after the restore leaves a fully functional schema. This is only
    ever applied to an isolated restore, where the database was just created
    or verified empty of both names.
    """
    if not source_schema or not target_schema or source_schema == target_schema:
        return
    _admin_sql(
        cfg,
        f"ALTER SCHEMA {quote_ident(source_schema)} "
        f"RENAME TO {quote_ident(target_schema)}",
        database=database,
    )


def _drop_database(cfg: dict[str, Any], database: str) -> None:
    operator_cfg = service.connection_config_for_role(cfg, "operator")
    engine.run_command(
        engine.build_psql_command(
            operator_cfg,
            sql=f"DROP DATABASE IF EXISTS {quote_ident(database)}",
            database=str(cfg["database"]),
        ),
        env=engine.client_env(operator_cfg),
    )


def _restore_in_place(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    target_cfg: dict[str, Any],
    plan: RestorePlan,
    backup_id: str,
    keep_superseded: bool,
    actor: Actor,
    now: Optional[datetime],
    progress: Optional[dict[str, Any]] = None,
    writer_fence: Optional[Mapping[str, Any]],
    journal: Mapping[str, Any],
    source_contract: Optional[Mapping[str, Any]],
) -> RestoreResult:
    """Replace the configured schema without ever destroying it unverified.

    The live schema is renamed aside, the replacement restored beside it, and
    the previous schema dropped only once verification passes. Every failure
    path renames the original back.

    ``progress`` is an out-parameter for the caller's failure receipt. The
    safety backup is published before anything is renamed, so on the exception
    path it exists but the ``RestoreResult`` carrying its id never returns --
    leaving the most load-bearing backup in the system linked only by an
    English note. Recording it here means the failure receipt can name it.
    """
    record = progress if progress is not None else {}
    database = str(cfg["database"])
    schema = str(cfg["schema_name"])
    superseded = superseded_schema_name(schema, now=now)

    if writer_fence is None or source_contract is None:
        raise BackupVerificationError(
            "in-place restore requires a final fenced source contract"
        )
    _validate_restore_gate(cfg, writer_fence=writer_fence, new_database=False)

    # The explicit source contract validates the complete current schema before
    # the safety backup; current package assets are not a drift bypass.
    safety = service.create_backup(
        cfg,
        settings,
        source_contract=source_contract,
        recovery_family=journal.get("recovery_family"),
        note=f"pre-restore safety backup for {backup_id}",
        actor=actor,
        # The note above is prose; this is the machine-readable form. Without
        # it, the only way to recognise the last copy of production is to regex
        # an English sentence.
        provenance={
            "created_by": PROVENANCE_RESTORE,
            "restored_backup_id": backup_id,
        },
    )
    # Recorded immediately after publication and before the first rename, so
    # every subsequent failure path can still name it. Reads ``backup_id``
    # rather than ``manifest.backup_id`` -- identical in value, but ``manifest``
    # is Optional on BackupResult, and the success path below uses the same
    # accessor. The two receipts must never be able to disagree.
    record["safety_backup_id"] = safety.backup_id

    _admin_sql(
        cfg,
        f"ALTER SCHEMA {quote_ident(schema)} RENAME TO {quote_ident(superseded)}",
        database=database,
    )

    try:
        _restore_archive(cfg, settings, backup_id=backup_id, database=database)
        # Before anything verifies or uses the restored schema, push every
        # sequence past what the target had *actually* issued. The archive only
        # knows the positions as of the backup, so without this an identifier
        # minted after the backup -- and rolled back by this restore -- would
        # be handed out again to a different object.
        checks, advanced = _finalize_restored_target(
            target_cfg,
            settings,
            backup_id=backup_id,
            journal=journal,
            actor=actor,
            establish_writer_fence=False,
            writer_fence=writer_fence,
        )
        if any(check.failed for check in checks):
            raise BackupVerificationError(
                "Post-restore verification failed.",
                detail={"checks": [c.to_payload() for c in checks]},
            )
    except Exception:
        # Roll back to exactly the previous state: discard whatever was
        # restored and put the original schema back under its own name.
        #
        # **The rename-back must be attempted even if the drop fails.** These
        # were two bare statements, so a `DROP SCHEMA` that hit a lock timeout
        # -- entirely possible, since preflight only *warns* about active
        # connections -- skipped the rename entirely and replaced the original
        # error with the drop's. The live schema name was then left holding the
        # rewound, verification-failed data while the real data sat under
        # `_superseded_`, and applications reconnected to it silently. The
        # runbook promises the opposite.
        _rollback_in_place(cfg, database=database, schema=schema, superseded=superseded)
        raise

    if not keep_superseded:
        _admin_sql(
            cfg,
            f"DROP SCHEMA IF EXISTS {quote_ident(superseded)} CASCADE",
            database=database,
        )

    return RestoreResult(
        backup_id=backup_id,
        mode=MODE_IN_PLACE,
        target_database=database,
        target_schema=schema,
        checks=checks,
        safety_backup_id=safety.backup_id,
        superseded_schema=superseded if keep_superseded else None,
        sequences_advanced=advanced,
    )


def _finalize_restored_target(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    backup_id: str,
    journal: Mapping[str, Any],
    actor: Actor,
    establish_writer_fence: bool,
    writer_fence: Optional[Mapping[str, Any]],
    control_cfg: Optional[Mapping[str, Any]] = None,
    provider_contract: Optional[Mapping[str, Any]] = None,
    owner_transition: OwnerTransition | None = None,
    pg16_relocation: bool = False,
    continuation: Mapping[str, Any] | None = None,
) -> tuple[list[CheckResult], dict[str, Any]]:
    """Fence and verify the allocator under the retained maintenance session."""
    from daylily_tapdb.backup import postrestore, recovery
    from daylily_tapdb.runtime_principal import operator_session
    from daylily_tapdb.sequences import (
        acquire_database_writer_fence,
        capture_sequence_inventory,
        record_sequence_advance_outcome,
        release_database_writer_fence,
        validate_writer_fence,
        verify_sequence_floors,
    )

    schema = str(cfg["schema_name"])
    target = service.inventory_target(cfg)
    receipts_dir = service.receipts_directory(settings)
    from contextlib import nullcontext

    if establish_writer_fence and (
        control_cfg is None or control_cfg["database"] == cfg["database"]
    ):
        raise BackupVerificationError(
            "isolated restore requires its explicit source control database"
        )
    control_context = (
        operator_session(control_cfg, isolation_level="REPEATABLE READ")
        if control_cfg is not None
        else nullcontext(None)
    )
    with (
        control_context as control,
        operator_session(cfg, isolation_level="REPEATABLE READ") as connection,
    ):
        with connection.begin():
            imported = capture_sequence_inventory(
                connection, schema_name=schema, target=target
            )
            recovery.observe_recovery(
                connection, receipts_dir, journal, actor=actor, inventory=imported
            )
        acquired = (
            acquire_database_writer_fence(
                connection,
                control_connection=control,
                inventory=imported,
                receipts_dir=receipts_dir,
                recovery_family=journal.get("recovery_family"),
                provider_contract=provider_contract,
                **(
                    {
                        "quarantine_receipt": continuation[
                            "destination_quarantine_receipt"
                        ]
                    }
                    if continuation is not None
                    else {}
                ),
            )
            if establish_writer_fence
            else None
        )
        fence = acquired["fence"] if acquired is not None else writer_fence
        if fence is None:
            raise BackupVerificationError(
                "restore finalization requires a writer fence"
            )
        with connection.begin():
            current = capture_sequence_inventory(
                connection, schema_name=schema, target=target
            )
            validate_writer_fence(connection, current, fence)
            recovery.require_retained_definitions(current, journal["inventories"])
            if continuation is not None:
                # The original allocator transaction committed. Carry that
                # receipt through release without setting or reserving IDs.
                committed = continuation["committed"]
                if current != committed["inventory"]:
                    raise BackupVerificationError(
                        "Destination allocator changed since the committed import"
                    )
            else:
                result = postrestore.reconcile_sequences_to_floor(
                    connection,
                    schema,
                    floor=journal["floors"],
                    target=target,
                    writer_fence=dict(fence),
                    receipts_dir=receipts_dir,
                    recovery_family=journal.get("recovery_family"),
                )
        if continuation is None:
            committed = record_sequence_advance_outcome(
                result,
                receipts_dir=receipts_dir,
                outcome="committed",
                actor=str(cfg["operator_user"]),
            )
        with connection.begin():
            from daylily_tapdb.audit_storage import (
                audit_writer_install_sql,
                enforce_audit_read_grants,
                grant_audit_sequences,
            )

            # pg_restore --no-acl creates routines with PostgreSQL's initial
            # PUBLIC EXECUTE. Reapply the native denials before any rebinding.
            # Earlier archives may predate either projection.
            restricted = (
                connection.execute(
                    text(
                        "SELECT oid::regprocedure::text FROM pg_catalog.pg_proc "
                        "WHERE oid IN (pg_catalog.to_regprocedure(:identity), "
                        "pg_catalog.to_regprocedure(:reference))"
                    ),
                    {
                        "identity": f"{quote_ident(schema)}.tapdb_resolve_user_authorization(bigint)",
                        "reference": f"{quote_ident(schema)}.tapdb_can_register_object_reference(jsonb)",
                    },
                )
                .scalars()
                .all()
            )
            for routine in restricted:
                connection.exec_driver_sql(
                    f"REVOKE EXECUTE ON FUNCTION {routine} FROM PUBLIC"
                )
            history_present = connection.execute(
                text("SELECT to_regclass(:table) IS NOT NULL"),
                {"table": '"' + schema.replace('"', '""') + '".tapdb_history_epoch'},
            ).scalar_one()
            missing_roles: tuple[str, ...] | None = None
            if history_present:
                connection.exec_driver_sql(
                    audit_writer_install_sql(
                        str(cfg["database"]), schema, str(cfg["operator_user"])
                    ).replace("%", "%%")
                )
                grant_audit_sequences(
                    connection, database=str(cfg["database"]), schema=schema
                )
                missing_roles = enforce_audit_read_grants(
                    connection,
                    database=str(cfg["database"]),
                    schema=schema,
                    **({"defer_runtime_grants": True} if pg16_relocation else {}),
                )
            checks = _post_restore_checks(
                cfg,
                settings,
                backup_id=backup_id,
                database=str(cfg["database"]),
                schema=schema,
                connection=connection,
                owner_transition=owner_transition,
            )
            if missing_roles:
                checks.append(
                    CheckResult(
                        id="audit.deferred_runtime_grants",
                        status=STATUS_PASS,
                        detail=f"Deferred audit grants to native runtime binding. {len(missing_roles)} historical roles absent.",
                        data={"missing_roles": list(missing_roles)},
                    )
                )
            observed = capture_sequence_inventory(
                connection, schema_name=schema, target=target
            )
            validate_writer_fence(connection, observed, fence)
            # This is the same committed advance, including on continuation.
            # The separate future-attempt reservation includes its own next
            # value. It stays in the journal for the next allocation.
            if (
                observed != committed["inventory"]
                or not verify_sequence_floors(
                    observed, floors=committed["verification"]["floors"]
                )["ok"]
            ):
                raise BackupVerificationError(
                    "post-commit allocator verification failed"
                )
            if not any(check.failed for check in checks) and history_present:
                from daylily_tapdb.integrity_lifecycle import _establish_epoch

                epoch = _establish_epoch(connection, cfg, origin="restore")
                checks.append(
                    CheckResult(
                        id="history.new_epoch",
                        status="pass",
                        detail="Restored history retained; current states observed in a new epoch",
                        data={"epoch": epoch},
                    )
                )
            elif not any(check.failed for check in checks):
                # Existing historical-source verification proved the retained
                # old contract. Do not silently upgrade it during restoration.
                # TapDB 11 runtime binding refuses this schema until adoption.
                checks.append(
                    CheckResult(
                        id="history.adoption_required",
                        status="warn",
                        detail="Historical schema restored under its verified source contract; explicit TapDB 11 adoption is required before new-contract writes",
                    )
                )
            if journal["evidence"]["purpose"] == historical.HISTORICAL_COPY and not any(
                check.failed for check in checks
            ):
                historical.protect_copy(
                    connection, schema=schema, database=str(cfg["database"])
                )
                checks.append(
                    CheckResult(
                        id="historical_copy.read_only",
                        status=STATUS_PASS,
                        detail="Operator-only historical copy. No runtime binding or allocation permitted.",
                    )
                )
            recovery.finish_recovery(
                receipts_dir,
                journal,
                phase="ambiguous"
                if any(check.failed for check in checks)
                else "committed",
                actor=actor,
                inventory=observed,
                reservations=committed["floors"],
            )
        # A failed identity check keeps the actual gate closed. There is no
        # implicit reopening in an exception handler or session cleanup path.
        if acquired is not None and not any(check.failed for check in checks):
            release_database_writer_fence(
                connection,
                acquired,
                result=committed,
                receipts_dir=receipts_dir,
                control_connection=control,
            )
        return checks, committed


# ---------------------------------------------------------------------------
# Post-restore verification (extended by step 5)
# ---------------------------------------------------------------------------


def _post_restore_checks(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    backup_id: str,
    database: str,
    schema: str,
    connection: Any = None,
    owner_transition: OwnerTransition | None = None,
) -> list[CheckResult]:
    """Run the full post-restore suite against a restored schema.

    This is what the in-place rollback decision reads: any failure here means
    the previous schema is renamed back and the restored one discarded.
    """
    import tempfile

    from daylily_tapdb.backup import postrestore
    from daylily_tapdb.backup.manifest import sha256_file
    from daylily_tapdb.backup.source_contract import IDENTITY_ASSET
    from daylily_tapdb.identity_inventory import decode_identity_inventory
    from daylily_tapdb.runtime_principal import operator_connection

    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup_id)
    manifest = service._load_manifest(storage, prefix)

    probe_cfg = dict(cfg)
    probe_cfg["database"] = database
    probe_cfg["schema_name"] = schema

    asset = manifest.asset(IDENTITY_ASSET)
    if asset is None:
        raise BackupVerificationError(
            "backup has no exhaustive identity inventory asset"
        )
    with tempfile.TemporaryDirectory(prefix="tapdb-identity-verify-") as staging:
        path = storage.get_file(
            f"{prefix}/{IDENTITY_ASSET}", Path(staging) / IDENTITY_ASSET
        )
        if sha256_file(path) != asset.sha256:
            raise BackupVerificationError("identity inventory asset checksum mismatch")
        identity = decode_identity_inventory(path.read_text(encoding="utf-8"))
    if identity.get("sha256") != manifest.source_contract.get(
        "identity_inventory_sha256"
    ):
        raise BackupVerificationError("identity inventory differs from source contract")
    if connection is not None:
        return postrestore.run_all(
            connection,
            probe_cfg,
            manifest,
            schema=schema,
            identity_inventory=identity,
            owner_transition=owner_transition,
        )
    with operator_connection(probe_cfg, isolation_level="REPEATABLE READ") as session:
        return postrestore.run_all(
            session, probe_cfg, manifest, schema=schema, identity_inventory=identity
        )


# ---------------------------------------------------------------------------
# rehearse_restore
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RehearsalEvidence:
    """Durable proof that a backup was restored and verified end to end."""

    backup_id: str
    rehearsal_id: str
    started_at: str
    finished_at: str
    database: str
    schema: str
    checks: list[CheckResult] = field(default_factory=list)
    evidence_key: Optional[str] = None
    kept: bool = False
    dry_run: bool = False
    error: Optional[str] = None
    #: Set once the receipt is written; lets a surface link to the durable
    #: record rather than re-reporting a transient result.
    receipt_id: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and not any(c.failed for c in self.checks)

    def to_payload(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "rehearsal_id": self.rehearsal_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "database": self.database,
            "schema": self.schema,
            "ok": self.ok,
            "kept": self.kept,
            "dry_run": self.dry_run,
            "error": self.error,
            "checks": [check.to_payload() for check in self.checks],
            "evidence_key": self.evidence_key,
            "receipt_id": self.receipt_id,
        }


def rehearse_restore(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    *,
    backup_id: str,
    keep: bool = False,
    dry_run: bool = False,
    actor: Optional[Actor] = None,
    now: Optional[datetime] = None,
) -> RehearsalEvidence:
    """Restore a backup into a throwaway database and prove it verifies.

    A backup nobody has ever restored is a hypothesis. This turns it into a
    tested claim, without touching live data: the restore lands in its own
    database, the full post-restore suite runs against it, and the result is
    written to storage as durable evidence.

    Evidence is written **even when verification fails** -- a failed rehearsal
    is the most valuable kind, and losing that record would defeat the purpose
    of running one.
    """
    resolved_actor = actor or Actor(surface=SURFACE_CLI)
    moment = now or datetime.now(UTC)
    # This operation owns one primary throwaway identity, chosen before any
    # plan or write. Never retry a collision against a different database.
    rehearsal_id = uuid4().hex
    prefix_name = str(settings.get("rehearsal_database_prefix") or "tapdb_rehearsal")
    database = f"{prefix_name}_{rehearsal_id}"
    schema = str(cfg["schema_name"])

    if dry_run:
        plan = plan_restore(
            cfg,
            settings,
            backup_id=backup_id,
            options=RestoreOptions(target_database=database),
            now=moment,
        )
        return RehearsalEvidence(
            backup_id=backup_id,
            rehearsal_id=rehearsal_id,
            started_at=moment.isoformat(),
            finished_at=moment.isoformat(),
            database=database,
            schema=schema,
            checks=plan.checks,
            dry_run=True,
        )

    checks: list[CheckResult] = []
    error: Optional[str] = None
    try:
        storage = service.storage_for(settings)
        prefix = service.find_backup_prefix(cfg, storage, backup_id)
        manifest = service._load_manifest(storage, prefix)
        rehearsal_source: dict[str, Any] = {"purpose": "isolated_rehearsal"}
        if manifest.source_contract.get("recovery_family") is not None:
            rehearsal_source["recovery_family"] = manifest.source_contract[
                "recovery_family"
            ]
        result = restore_backup(
            cfg,
            settings,
            backup_id=backup_id,
            options=RestoreOptions(mode=MODE_ISOLATED, target_database=database),
            actor=resolved_actor,
            now=moment,
            # A rehearsal is not a restore. Letting it write a restore receipt
            # would put drills that never touched live data into the trail an
            # operator reads to answer "what has been restored here?".
            record_receipt=False,
            recovery_source=rehearsal_source,
        )
        checks = list(result.checks)
    except Exception as exc:
        error = str(exc)

    finished = datetime.now(UTC)
    retained_target = keep or error is not None or any(check.failed for check in checks)
    evidence = RehearsalEvidence(
        backup_id=backup_id,
        rehearsal_id=rehearsal_id,
        started_at=moment.isoformat(),
        finished_at=finished.isoformat(),
        database=database,
        schema=schema,
        checks=checks,
        kept=retained_target,
        error=error,
    )

    # Write evidence before teardown, so a failure during cleanup cannot cost
    # us the record of what the rehearsal found.
    evidence_key = _write_rehearsal_evidence(cfg, settings, evidence)

    receipt = write_receipt(
        service.receipts_directory(settings),
        operation=OPERATION_REHEARSE,
        status=STATUS_SUCCEEDED if evidence.ok else STATUS_FAILED,
        actor=resolved_actor,
        backup_id=backup_id,
        target_label=service.target_label(cfg),
        detail={
            "rehearsal_id": rehearsal_id,
            "database": database,
            "evidence_key": evidence_key,
            "kept": retained_target,
            "error": error,
            "checks": service.compact_checks(list(checks)),
        },
        receipt_mirror=settings.get("receipt_mirror") or {},
    )

    if not retained_target:
        _drop_database(cfg, database)

    # ``replace`` rather than listing fields: the equivalent rebuild in
    # ``restore_backup`` silently dropped a newly added field, so the fix
    # worked while the result said otherwise.
    return replace(
        evidence,
        evidence_key=evidence_key,
        kept=retained_target,
        receipt_id=receipt.receipt_id if receipt else None,
    )


def _write_rehearsal_evidence(
    cfg: dict[str, Any],
    settings: dict[str, Any],
    evidence: RehearsalEvidence,
) -> Optional[str]:
    """Persist rehearsal evidence to storage; never raise."""
    from daylily_tapdb.backup.storage import rehearsal_key

    try:
        storage = service.storage_for(settings)
        key = rehearsal_key(
            str(cfg["client_id"]),
            str(cfg["database_name"]),
            evidence.backup_id,
            evidence.rehearsal_id,
        )
        storage.put_bytes(key, canonical_bytes(evidence.to_payload()))
        return key
    except Exception:  # pragma: no cover - storage failure must not mask result
        return None


__all__ = [
    "DISK_HEADROOM_FACTOR",
    "MODE_IN_PLACE",
    "MODE_ISOLATED",
    "RESTORE_MODES",
    "RehearsalEvidence",
    "RelocationSource",
    "RestoreOptions",
    "RestorePlan",
    "RestoreResult",
    "compute_plan_fingerprint",
    "isolated_database_name",
    "plan_restore",
    "rehearse_restore",
    "restore_backup",
    "superseded_schema_name",
]
