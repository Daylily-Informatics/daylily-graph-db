"""Owner mapping for the quarantined Eckman Compose PostgreSQL 16 writer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from daylily_tapdb.backup import owner_policy
from daylily_tapdb.backup.errors import BackupVerificationError

SOURCE = "eckman_app_operator"
DESTINATION = owner_policy.DESTINATION
PAIR = f"{SOURCE}:{DESTINATION}"
DATABASE = "eckman_tapdb"
SCHEMA = "eckman_tapdb"
POLICY = owner_policy.POLICY
_IDENTITY = {
    "client_id": "eckman-flow",
    "database_name": DATABASE,
    "schema_name": SCHEMA,
    "domain_code": "M",
    "owner_repo_name": "eckman-flow",
}


@dataclass(frozen=True)
class OwnerTransition(owner_policy.OwnerTransition):
    source = SOURCE
    database = DATABASE
    schema = SCHEMA
    source_engine = "compose"
    domain = _IDENTITY["domain_code"]
    repo = _IDENTITY["owner_repo_name"]
    receipt_key = "eckman_owner_transition"


def _source_policy_tables(identity: Mapping[str, Any]) -> tuple[str, ...]:
    return OwnerTransition.source_policy_tables(identity)


def admit(
    *,
    pair: str,
    source: Mapping[str, Any],
    source_control: Mapping[str, Any],
    observer: Mapping[str, Any],
    destination: Mapping[str, Any],
    target_database: str,
    target_schema: str,
    source_contract: Mapping[str, Any],
    descriptor: Mapping[str, Any],
) -> OwnerTransition:
    """Narrow a verified isolated PG16 relocation to the authorized pair."""
    identity = source_contract["identity_inventory"]
    if (
        pair != PAIR
        or any(
            cfg.get(key) != expected
            for cfg in (source, destination)
            for key, expected in _IDENTITY.items()
        )
        or source.get("engine_type") != "compose"
        or source.get("database") != DATABASE
        or source.get("operator_user") != SOURCE
        or source_control.get("operator_user") != SOURCE
        or observer.get("owner") != SOURCE
        or observer.get("database") != DATABASE
        or observer.get("control_database") != source_control.get("database")
        or destination.get("engine_type") != "aurora"
        or destination.get("cluster_identifier") != "dayhoff-day-tapdb18"
        or destination.get("region") != "us-west-2"
        or destination.get("operator_user") != DESTINATION
        or target_database != DATABASE
        or target_schema != SCHEMA
        or identity.get("schema_name") != SCHEMA
        or identity["target"].get("database") != DATABASE
        or not identity.get("sha256")
        or descriptor.get("identity_inventory_sha256") != identity["sha256"]
        or any(
            item.get("owner") != SOURCE
            for item in source_contract["sequence_inventory"]["sequences"]
        )
    ):
        raise BackupVerificationError(
            "Eckman owner mapping requires the exact approved source and destination"
        )
    return OwnerTransition(identity["sha256"], _source_policy_tables(identity))
