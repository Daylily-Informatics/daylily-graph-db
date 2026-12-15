"""Fixed operator transition for the quarantined local Zebra simulator."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from daylily_tapdb.backup import owner_policy
from daylily_tapdb.backup.errors import BackupVerificationError

SOURCE = "simulation_owner"
DESTINATION = owner_policy.DESTINATION
PAIR = f"{SOURCE}:{DESTINATION}"
DATABASE = "tapdb_simulation"
SCHEMA = "zebra_simulation"
POLICY = owner_policy.POLICY
_IDENTITY = {
    "client_id": "zebra-day",
    "database_name": "zebra-day-simulation",
    "schema_name": SCHEMA,
    "domain_code": "Z",
    "owner_repo_name": "zebra-day",
    "user": "simulation_runtime",
}


@dataclass(frozen=True)
class OwnerTransition(owner_policy.OwnerTransition):
    source = SOURCE
    database = DATABASE
    schema = SCHEMA
    source_engine = "local"
    domain = _IDENTITY["domain_code"]
    repo = _IDENTITY["owner_repo_name"]
    receipt_key = "simulation_owner_transition"


def _source_policy_tables(identity: Mapping[str, Any]) -> tuple[str, ...]:
    return OwnerTransition.source_policy_tables(identity)


def admit(
    *,
    pair: str,
    source: Mapping[str, Any],
    source_control: Mapping[str, Any],
    destination: Mapping[str, Any],
    target_database: str,
    target_schema: str,
    source_contract: Mapping[str, Any],
    descriptor: Mapping[str, Any],
) -> OwnerTransition:
    """Select only the simulator after native PG16 and private proof admission."""
    identity = source_contract["identity_inventory"]
    target = identity["target"]
    if (
        pair != PAIR
        or any(
            cfg.get(key) != expected
            for cfg in (source, destination)
            for key, expected in _IDENTITY.items()
        )
        or source.get("engine_type") != "local"
        or source.get("database") != DATABASE
        or source.get("operator_user") != SOURCE
        or source_control.get("operator_user") != SOURCE
        or source_control.get("database") != "postgres"
        or destination.get("engine_type") != "aurora"
        or destination.get("cluster_identifier") != "dayhoff-day-tapdb18"
        or destination.get("region") != "us-west-2"
        or destination.get("operator_user") != DESTINATION
        or target_database != DATABASE
        or target_schema != SCHEMA
        or identity.get("schema_name") != SCHEMA
        or target.get("database") != DATABASE
        or target.get("engine_type") != OwnerTransition.source_engine
        or target.get("domain_code") != OwnerTransition.domain
        or target.get("owner_repo_name") != OwnerTransition.repo
        or not identity.get("sha256")
        or descriptor.get("identity_inventory_sha256") != identity["sha256"]
        or any(
            item.get("owner") != SOURCE
            for item in source_contract["sequence_inventory"]["sequences"]
        )
    ):
        raise BackupVerificationError(
            "Simulation owner mapping requires the exact approved source and destination"
        )
    return OwnerTransition(identity["sha256"], _source_policy_tables(identity))
