"""PostgreSQL operations for an explicitly selected, quiesced service.

A writer quarantine persists between stages and across operator restarts.
Native fence receipts are restricted to a new directory per attempt.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text

from daylily_tapdb import __version__, sequences
from daylily_tapdb import sequence_fence as fence
from daylily_tapdb.backup import engine, service
from daylily_tapdb.community_observer import community_observer
from daylily_tapdb.identity_inventory import (
    physical_target,
    quote_identifier,
    validate_target,
)
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config
from daylily_tapdb.issuance_lifecycle import require_identity_bindings
from daylily_tapdb.runtime_principal import (
    _target,
    inspect_runtime_binding,
    operator_session,
)
from daylily_tapdb.security_context import (
    Attribution,
    TapdbTransactionContext,
    apply_transaction_context,
    assert_operator_role,
    transaction_context_pgoptions,
)

from . import schema
from .cutoff import CutoffRequest, EuidCutoff, cutoff_evidence
from .state import FORMAT, Journal, RecoveryError, _initialize


@dataclass(frozen=True)
class Endpoint:
    cfg: dict
    control: dict
    provider: dict | None
    observer: Path | None
    mappings: dict

    def __post_init__(self) -> None:
        if self.cfg["database"] == self.control["database"] or any(
            self.cfg[key] != self.control[key]
            for key in ("host", "port", "operator_user", "engine_type")
        ):
            raise RecoveryError(
                "Use a different control database with the same transport and operator"
            )
        if self.cfg["engine_type"] == "aurora" and (
            not self.cfg.get("hostaddr")
            or self.cfg["hostaddr"] != self.control.get("hostaddr")
            or not self.provider
        ):
            raise RecoveryError(
                "Aurora requires pinned matching hostaddr and a provider contract"
            )

    def target(self) -> dict:
        return validate_target(
            service.inventory_target(self.cfg), self.cfg["schema_name"]
        )

    def identity(self) -> dict:
        return {
            "config": _target(self.cfg),
            "control": _target(self.control),
            "provider": self.provider,
            "observer": str(self.observer) if self.observer else None,
            "sequence_mappings": self.mappings,
        }

    def member(self, connection) -> dict:
        target = self.target()
        return {
            "target": target,
            "physical_target": physical_target(connection, target),
        }

    def inventory(self, connection) -> dict:
        return sequences.capture_sequence_inventory(
            connection,
            schema_name=self.cfg["schema_name"],
            target={**self.target(), "sequence_mappings": self.mappings},
        )

    def _authority(self, control, member):
        target = self.target()
        state = fence.control_state(control, target)
        if (
            member["target"] != target
            or not state["datallowconn"]
            or state["operator_role"] != self.cfg["operator_user"]
            or state["operator_role"] != state["owner_role"]
            or any(state[k] != v for k, v in member["physical_target"].items())
        ):
            raise RecoveryError(
                "Wrong operator, closed database or changed physical member"
            )
        fence.lock_session(control, state["database_oid"])
        provider = fence.provider_evidence(
            control,
            target=target,
            operator_role=state["operator_role"],
            provider_contract=self.provider,
        )
        fence.worker_baseline(
            control,
            database_oid=state["database_oid"],
            operator_role=state["operator_role"],
            aurora=target["engine_type"] == "aurora",
        )
        return state, provider

    @contextmanager
    def control_session(self):
        with (
            operator_session(
                self.control, isolation_level="REPEATABLE READ"
            ) as control,
            community_observer(self.observer, self.control, self.provider),
        ):
            yield control

    @contextmanager
    def exclusive(self, member):
        """Retain the maintenance lock while tools open their own connections."""
        with self.control_session() as control:
            with control.begin():
                state, provider = self._authority(control, member)
                fence.exclusive_acl(control, state=state, provider=provider)
                fence.census(
                    control,
                    database=state["database"],
                    database_oid=state["database_oid"],
                )
            yield control

    @contextmanager
    def session(self, member):
        with operator_session(
            self.cfg, isolation_level="REPEATABLE READ"
        ) as connection:
            with connection.begin():
                if self.member(connection) != member:
                    raise RecoveryError(
                        "The session is not connected to the planned member"
                    )
            yield connection

    def inspect_transition(self, member: dict, issuer: dict, *, planning: bool) -> dict:
        """Recognize an installed revision without binding or allocating."""
        target = {**_target(self.cfg), "issuance_profile": issuer}
        with operator_session(
            self.cfg, isolation_level="REPEATABLE READ", read_only=True
        ) as conn:
            with conn.begin():
                if self.member(conn) != member:
                    raise RecoveryError(
                        "Issuer transition requires the same active member"
                    )
                assert_operator_role(
                    conn,
                    schema_name=target["schema_name"],
                    operator_user=target["operator_user"],
                )
                _, existing = inspect_runtime_binding(conn, target)
                if existing is None:
                    raise RecoveryError(
                        "Issuer transition requires an existing runtime binding"
                    )
                require_identity_bindings(
                    conn, target, IssuanceProfile.from_mapping(issuer)
                )
                result = {"member": member}
                if planning:
                    result["sql"] = schema.release_plan(conn, member["target"])[0]
                return result

    def inspect(self, *, empty: bool, issuer: dict, update: bool) -> dict:
        cfg = self.cfg
        with operator_session(
            cfg, isolation_level="REPEATABLE READ", read_only=True
        ) as conn:
            with conn.begin():
                member = self.member(conn)
                result: dict = {"member": member}
                if empty:
                    require_empty(conn, cfg["schema_name"])
                    return result
                assert_operator_role(
                    conn,
                    schema_name=cfg["schema_name"],
                    operator_user=cfg["operator_user"],
                )
                namespace = quote_identifier(cfg["schema_name"])
                row = conn.execute(
                    text(f"""SELECT pg_catalog.to_jsonb(p) FROM {namespace}.tapdb_issuance_profile p
                          WHERE domain_code=:domain AND issuer_app_code=:owner"""),
                    {"domain": cfg["domain_code"], "owner": cfg["owner_repo_name"]},
                ).scalar_one()
                expected = IssuanceProfile.from_mapping(issuer).native_fields()
                if any(
                    key not in row or row[key] != value
                    for key, value in expected.items()
                ):
                    raise RecoveryError(
                        "Installed issuer differs from the active handoff"
                    )
                if update:
                    result["sql"] = schema.release_plan(conn, member["target"])[0]
                else:
                    schema.require_base(conn, member["target"])
                return result

    def quarantine(self, member: dict, save_acl) -> dict:
        with self.control_session() as control:
            with control.begin():
                state, provider = self._authority(control, member)
                before = fence.acl_snapshot(control, state["database_oid"])
                save_acl(before)
                fence.census(
                    control,
                    database=state["database"],
                    database_oid=state["database_oid"],
                )
                fence.quarantine_acl(control, state=state, provider=provider)
        return {
            "member": member,
            "operator": state["operator_role"],
            "control_database": state["control_database"],
            "status": "quarantined",
        }

    def backup(
        self,
        member: dict,
        folder: Path,
        *,
        attempt: int,
        move: bool,
        attribution: Attribution,
        log: Journal,
        op: str,
        stage: str,
        euid_cutoff: CutoffRequest | None = None,
        preserved: dict | None = None,
    ) -> dict:
        cfg = self.cfg
        artifact = folder / "database.dump"
        context = TapdbTransactionContext(
            config_identity=str(cfg["config_path"]),
            schema_name=cfg["schema_name"],
            domain_code=cfg["domain_code"],
            owner_repo_name=cfg["owner_repo_name"],
            tenant_id=None,
            actor=attribution.actor_subject,
            allow_global_rows=True,
            attribution=attribution,
        )
        with self.exclusive(member) as control, self.session(member) as connection:
            with connection.begin():
                apply_transaction_context(
                    connection, context, assert_runtime_role=False
                )
                assert_operator_role(
                    connection,
                    schema_name=cfg["schema_name"],
                    operator_user=cfg["operator_user"],
                )
                inventory = self.inventory(connection)
                retained = retain(log, op, stage, attempt, inventory)
                evidence = (
                    cutoff_evidence(
                        euid_cutoff, inventory, retained, preserved=preserved
                    )
                    if euid_cutoff is not None
                    else {}
                )
                snapshot = connection.execute(
                    text("SELECT pg_export_snapshot()")
                ).scalar_one()
                operator = service.connection_config_for_role(cfg, "operator")
                env = engine.client_env(operator)
                env["PGOPTIONS"] = transaction_context_pgoptions(context)
                result = engine.run_command(
                    engine.build_pg_dump_command(
                        operator,
                        schema_name=cfg["schema_name"],
                        output_path=artifact,
                        snapshot=snapshot,
                        enable_row_security=True,
                    ),
                    env=env,
                )
                if not result.ok:
                    raise RecoveryError(f"pg_dump exited {result.returncode}")
            detail = {
                "archive": str(artifact),
                "snapshot": snapshot,
                "member": member,
                "operator": operator["user"],
                "pg_dump": result.returncode,
                "historical_roles": log.current().historical_roles,
                **evidence,
            }
            if move:
                acquired = fence.acquire_database_writer_fence(
                    connection,
                    control_connection=control,
                    inventory=inventory,
                    receipts_dir=folder / "fence",
                    provider_contract=self.provider,
                )
                detail.update(
                    source="closed",
                    fence=str(folder / "fence"),
                    intent=acquired["intent_receipt_id"],
                )
            return detail

    def restore(self, member: dict, archive: Path) -> dict:
        with self.exclusive(member):
            with self.session(member) as conn, conn.begin():
                require_empty(conn, self.cfg["schema_name"])
            operator = service.connection_config_for_role(self.cfg, "operator")
            result = engine.run_command(
                engine.build_pg_restore_command(
                    operator,
                    archive_path=archive,
                    database=operator["database"],
                ),
                env=engine.client_env(operator),
            )
            if not result.ok:
                raise RecoveryError(
                    f"pg_restore exited {result.returncode}. Reconcile the import."
                )
            return {
                "archive": str(archive),
                "member": member,
                "pg_restore": result.returncode,
            }

    def allocate(
        self,
        member: dict,
        folder: Path,
        *,
        attempt: int,
        log: Journal,
        op: str,
        stage: str,
        restored: bool,
        euid_cutoff: EuidCutoff | None = None,
        preserved: dict | None = None,
    ) -> dict:
        directory = folder / "fence"
        with self.exclusive(member) as control, self.session(member) as connection:
            with connection.begin():
                current = self.inventory(connection)
                retain(log, op, stage, attempt, current)
                state = log.current()
                floors = state.allocator_floors()
                if preserved:
                    # The historical intent reserved its own unused next value.
                    # Use the committed input only for that same position. The
                    # durable high water never decreases. cutoff_evidence below
                    # rejects any changed position before the fence or DDL.
                    for item in floors:
                        if item["name"] in preserved:
                            prior = preserved[item["name"]]
                            item["value"] = prior["advance_floor"]
                            item["source"] = f"committed-reservation:{state.family}"
                plan = sequences.build_sequence_advance_plan(
                    current,
                    floors=floors,
                )
                evidence = (
                    cutoff_evidence(
                        euid_cutoff,
                        current,
                        state.floors,
                        advances=plan["advances"],
                        preserved=preserved,
                    )
                    if euid_cutoff is not None
                    else {}
                )
            acquired = fence.acquire_database_writer_fence(
                connection,
                control_connection=control,
                inventory=current,
                receipts_dir=directory,
                provider_contract=self.provider,
            )
            log.reserve(
                op,
                stage,
                attempt=attempt,
                sequences=current["sequences"],
                floors=[
                    {"name": s["name"], "value": s["next_value"]}
                    for s in plan["advances"]
                ],
            )
            with connection.begin():
                result = sequences.apply_sequence_advance_plan(
                    connection,
                    plan,
                    writer_fence=acquired["fence"],
                    receipts_dir=directory,
                )
            committed = sequences.record_sequence_advance_outcome(
                result,
                receipts_dir=directory,
                outcome="committed",
                actor=self.cfg["operator_user"],
            )
            if restored:
                with connection.begin():
                    schema.restore_grants(connection, self.cfg)
            released = fence.release_database_writer_fence(
                connection,
                acquired,
                result=committed,
                receipts_dir=directory,
                control_connection=control,
            )
        return {
            "member": member,
            "fence": str(directory),
            "release": released["phase"],
            "advances": plan["advances"],
            **evidence,
        }

    def update(self, member: dict, decision: dict) -> dict:
        with self.exclusive(member), self.session(member) as conn, conn.begin():
            result = schema.install(conn, member["target"], decision)
            if result["status"] == "applied":
                schema.restore_grants(conn, self.cfg)
            return result


def require_empty(connection, schema_name: str) -> None:
    if connection.execute(
        text("SELECT 1 FROM pg_namespace WHERE nspname=:name"), {"name": schema_name}
    ).scalar_one_or_none():
        raise RecoveryError(
            "Transfer requires a provisioned destination with no service schema"
        )


def initialize_origin(
    path: Path,
    *,
    family: str,
    cfg: dict,
    mappings: dict,
    actor: str,
    authorization: str,
) -> None:
    """Enroll a newly created native service before its first writer starts."""
    target = validate_target(service.inventory_target(cfg), cfg["schema_name"])
    with operator_session(
        cfg, isolation_level="REPEATABLE READ", read_only=True
    ) as conn:
        with conn.begin():
            if schema.REFRESH not in schema.require_base(conn, target):
                raise RecoveryError(
                    "Existing families must use the outgoing operator's handoff"
                )
            inventory = sequences.capture_sequence_inventory(
                conn,
                schema_name=cfg["schema_name"],
                target={**target, "sequence_mappings": mappings},
            )
    if inventory["missing_generators"]:
        raise RecoveryError("Missing native generators at initialization")
    member = {"target": target, "physical_target": inventory["physical_target"]}
    _initialize(
        path,
        {
            "format": FORMAT,
            "family_id": family,
            "member": member,
            "members": [member],
            "positions": {"origin": 0},
            "source_release": __version__,
            "pending": {},
            "authorization": authorization,
            "historical_roles": {},
            "issuer": profile_from_config(cfg).to_dict(),
            "definitions": [
                sequences.sequence_definition(s) for s in inventory["sequences"]
            ],
            "floors": [
                {"name": s["name"], "value": s[k]}
                for s in inventory["sequences"]
                for k in ("allocated_floor", "assigned_floor")
                if s[k] is not None
            ],
        },
        actor=actor,
    )


def retain(
    log: Journal, op: str, stage: str, attempt: int, inventory: dict[str, Any]
) -> dict[str, int]:
    names = {s["name"] for s in inventory["sequences"]}
    state = log.current()
    missing = inventory["missing_generators"] or state.definitions.keys() - names
    if missing:
        raise RecoveryError(
            "Resolve missing retained generators before writer handoff: "
            + ", ".join(sorted(missing))
        )
    log.reserve(
        op,
        stage,
        attempt=attempt,
        sequences=inventory["sequences"],
        floors=[
            {"name": s["name"], "value": s[key]}
            for s in inventory["sequences"]
            for key in ("assigned_floor", "allocated_floor")
            if s[key] is not None
        ],
    )
    return state.floors
