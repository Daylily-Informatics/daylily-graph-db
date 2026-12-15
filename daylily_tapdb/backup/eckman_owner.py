"""One explicit owner transition for the quarantined Eckman PostgreSQL 16 writer.

Policy grantees are independent of object ownership in PostgreSQL. Select
only the native owner policies from the archive, never edit archive bytes,
and compare the imported catalog with an in-memory projection of the two
approved differences. The signed source and observed destination stay intact.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from daylily_tapdb.backup import engine
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.introspect import quote_ident

SOURCE = "eckman_app_operator"
DESTINATION = "dayhoff"
PAIR = f"{SOURCE}:{DESTINATION}"
DATABASE = "eckman_tapdb"
SCHEMA = "eckman_tapdb"
POLICY = "tapdb_operator_access"
_IDENTITY = {
    "client_id": "eckman-flow",
    "database_name": DATABASE,
    "schema_name": SCHEMA,
    "domain_code": "M",
    "owner_repo_name": "eckman-flow",
}
_CANONICAL = {
    "name": POLICY,
    "command": "*",
    "permissive": True,
    "using": "true",
    "with_check": "true",
}
_ARCHIVED = re.compile(
    rf"^CREATE POLICY {POLICY} ON {SCHEMA}\.([a-z_][a-z_0-9]*) "
    rf"TO {SOURCE} USING \(true\) WITH CHECK \(true\);$",
    re.MULTILINE,
)


def _source_policy_tables(identity: Mapping[str, Any]) -> tuple[str, ...]:
    tables = []
    for name, table in identity["tables"].items():
        if table["owner"] != SOURCE:
            raise BackupVerificationError("Eckman archive has a different table owner")
        policies = [p for p in table["policies"] if p["name"] == POLICY]
        if not policies and not table["rls_enabled"] and not table["rls_forced"]:
            continue
        # Only compact audit receipts include role names. The archived SQL
        # supplies the grantee for every policy, including ordinary tables.
        canonical = _CANONICAL
        if "audit_digest" in table:
            canonical = dict(_CANONICAL, roles=[SOURCE])
        if (
            not re.fullmatch(r"[a-z_][a-z_0-9]*", name)
            or table["rls_enabled"] is not True
            or table["rls_forced"] is not True
            or policies != [canonical]
        ):
            raise BackupVerificationError("Noncanonical Eckman operator policy")
        tables.append(name)
    if "audit_log" not in tables:
        raise BackupVerificationError("Eckman operator policy evidence is incomplete")
    return tuple(sorted(tables))


@dataclass(frozen=True)
class OwnerTransition:
    """Derived from an admitted, journal-bound original inventory."""

    identity_sha256: str
    policy_tables: tuple[str, ...]

    def receipt(self) -> dict[str, Any]:
        return {
            "source_owner": SOURCE,
            "destination_owner": DESTINATION,
            "source_identity_sha256": self.identity_sha256,
            "operator_policy_tables": list(self.policy_tables),
        }

    def required_roles(self, sql: str) -> set[str]:
        if tuple(sorted(_ARCHIVED.findall(sql))) != self.policy_tables:
            raise BackupVerificationError(
                "Archived Eckman owner policies differ from the original evidence"
            )
        # This is a read-only preflight projection. Only original archive TOC
        # entries are used at import, never SQL derived from a text replacement.
        remaining = engine.policy_roles(_ARCHIVED.sub("", sql))
        if SOURCE in remaining:
            raise BackupVerificationError(
                "An unrelated policy also names the original Eckman operator"
            )
        return remaining | {DESTINATION}

    def restore_list(self, listing: str) -> str:
        """Keep archive ordering and every entry outside the approved policies."""
        inventory = engine.parse_toc(listing)
        if inventory.unparsed:
            raise BackupVerificationError("Unrecognized Eckman archive TOC")
        omit = []
        retain = []
        for entry in inventory.entries:
            if entry.kind == "POLICY" and entry.name.endswith(f" {POLICY}"):
                table, _, _ = entry.name.partition(" ")
                if (
                    entry.schema != SCHEMA
                    or entry.owner != SOURCE
                    or entry.name != f"{table} {POLICY}"
                ):
                    raise BackupVerificationError("Unexpected owner policy TOC entry")
                omit.append(table)
            else:
                retain.append(f"{entry.dump_id};")
        if tuple(sorted(omit)) != self.policy_tables or not retain:
            raise BackupVerificationError("Incomplete Eckman policy TOC")
        return "\n".join(retain) + "\n"

    def policy_ddl(self) -> str:
        return "\n".join(
            f"CREATE POLICY {POLICY} ON {quote_ident(SCHEMA)}.{quote_ident(table)} "
            f"TO {quote_ident(DESTINATION)} USING (true) WITH CHECK (true);"
            for table in self.policy_tables
        )

    def require_comparison(
        self,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        conversion: Mapping[str, Any] | None,
    ) -> None:
        if (
            before["sha256"] != self.identity_sha256
            or before["target"]["engine_type"] != "compose"
            or after["target"]["engine_type"] != "aurora"
            or any(
                receipt["schema_name"] != SCHEMA
                or receipt["target"]["database"] != DATABASE
                or receipt["target"]["owner_repo_name"] != "eckman-flow"
                or receipt["target"]["domain_code"] != "M"
                for receipt in (before, after)
            )
            or conversion
            != {
                "schema_version": "tapdb-identity-conversion/v1",
                "target": after["target"],
                "tables": {},
                "added_tables": [],
            }
        ):
            raise BackupVerificationError("Unexpected Eckman owner comparison scope")

    def expected_table(self, table: Mapping[str, Any]) -> dict[str, Any]:
        """Change just the expected owner and the compact audit policy grantee."""
        if table["owner"] != SOURCE:
            raise BackupVerificationError("Unexpected original Eckman table owner")
        policies = [
            dict(p, roles=[DESTINATION]) if p == dict(_CANONICAL, roles=[SOURCE]) else p
            for p in table["policies"]
        ]
        return dict(table, owner=DESTINATION, policies=policies)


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
