"""Retain original policies except for the admitted PostgreSQL operator.

Each relocation provides its own fixed scope. The archive, original inventory
and observed destination stay intact. Only the expected ownership and compact
audit grantee change for comparison.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from daylily_tapdb.backup import engine
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.introspect import quote_ident

DESTINATION = "dayhoff"
POLICY = "tapdb_operator_access"
_CANONICAL = {
    "name": POLICY,
    "command": "*",
    "permissive": True,
    "using": "true",
    "with_check": "true",
}


@dataclass(frozen=True)
class OwnerTransition:
    """The two evidence fields come from the source. Scope is fixed in code."""

    source: ClassVar[str]
    database: ClassVar[str]
    schema: ClassVar[str]
    source_engine: ClassVar[str]
    domain: ClassVar[str]
    repo: ClassVar[str]
    receipt_key: ClassVar[str]
    destination: ClassVar[str] = DESTINATION
    identity_sha256: str
    policy_tables: tuple[str, ...]

    @classmethod
    def source_policy_tables(cls, identity: Mapping[str, Any]) -> tuple[str, ...]:
        tables = []
        for name, table in identity["tables"].items():
            if table["owner"] != cls.source:
                raise BackupVerificationError("Archive has a different table owner")
            policies = [p for p in table["policies"] if p["name"] == POLICY]
            if not policies and not table["rls_enabled"] and not table["rls_forced"]:
                continue
            # Only compact audit evidence includes grantees. The archive SQL
            # supplies each original grantee for both inventory formats.
            canonical = _CANONICAL
            if "audit_digest" in table:
                canonical = dict(_CANONICAL, roles=[cls.source])
            if (
                not re.fullmatch(r"[a-z_][a-z_0-9]*", name)
                or table["rls_enabled"] is not True
                or table["rls_forced"] is not True
                or policies != [canonical]
            ):
                raise BackupVerificationError("Noncanonical operator policy")
            tables.append(name)
        if "audit_log" not in tables:
            raise BackupVerificationError("Operator policy evidence is incomplete")
        return tuple(sorted(tables))

    def receipt(self) -> dict[str, Any]:
        return {
            "source_owner": self.source,
            "destination_owner": self.destination,
            "source_identity_sha256": self.identity_sha256,
            "operator_policy_tables": list(self.policy_tables),
        }

    def required_roles(self, sql: str) -> set[str]:
        archived = re.compile(
            rf"^CREATE POLICY {POLICY} ON {self.schema}\.([a-z_][a-z_0-9]*) "
            rf"TO {self.source} USING \(true\) WITH CHECK \(true\);$",
            re.MULTILINE,
        )
        if tuple(sorted(archived.findall(sql))) != self.policy_tables:
            raise BackupVerificationError(
                "Archived owner policies differ from the original evidence"
            )
        # Only the preflight projection uses the rendered text. Import selects
        # original TOC entries directly from the archive.
        remaining: set[str] = engine.policy_roles(archived.sub("", sql))
        if self.source in remaining:
            raise BackupVerificationError(
                "An unrelated policy also names the original operator"
            )
        return remaining | {self.destination}

    def restore_list(self, listing: str) -> str:
        """Keep archive ordering and every entry outside the approved policies."""
        inventory = engine.parse_toc(listing)
        if inventory.unparsed:
            raise BackupVerificationError("Unrecognized archive TOC")
        omit = []
        retain = []
        for entry in inventory.entries:
            if entry.kind == "POLICY" and entry.name.endswith(f" {POLICY}"):
                table, _, _ = entry.name.partition(" ")
                if (
                    entry.schema != self.schema
                    or entry.owner != self.source
                    or entry.name != f"{table} {POLICY}"
                ):
                    raise BackupVerificationError("Unexpected owner policy TOC entry")
                omit.append(table)
            else:
                retain.append(f"{entry.dump_id};")
        if tuple(sorted(omit)) != self.policy_tables or not retain:
            raise BackupVerificationError("Incomplete policy TOC")
        return "\n".join(retain) + "\n"

    def policy_ddl(self) -> str:
        return "\n".join(
            f"CREATE POLICY {POLICY} ON {quote_ident(self.schema)}.{quote_ident(table)} "
            f"TO {quote_ident(self.destination)} USING (true) WITH CHECK (true);"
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
            or before["target"]["engine_type"] != self.source_engine
            or after["target"]["engine_type"] != "aurora"
            or any(
                receipt["schema_name"] != self.schema
                or receipt["target"]["database"] != self.database
                or receipt["target"]["owner_repo_name"] != self.repo
                or receipt["target"]["domain_code"] != self.domain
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
            raise BackupVerificationError("Unexpected owner comparison scope")

    def expected_table(self, table: Mapping[str, Any]) -> dict[str, Any]:
        """Project just the owner and the compact audit policy grantee."""
        if table["owner"] != self.source:
            raise BackupVerificationError("Unexpected original table owner")
        policies = [
            dict(p, roles=[self.destination])
            if p == dict(_CANONICAL, roles=[self.source])
            else p
            for p in table["policies"]
        ]
        return dict(table, owner=self.destination, policies=policies)
