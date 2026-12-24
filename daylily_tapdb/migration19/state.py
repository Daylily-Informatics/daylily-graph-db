"""Current recovery authority outside the database being moved.

A family has exactly one active control file. Never open a replica for writes.
Journal entries and the new generation commit in one local SQLite transaction.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.sequences import sequence_definition

if TYPE_CHECKING:
    from .recognition import ReviewedTransition

FORMAT = "tapdb-recovery-handoff/19"
VERSION = 19


class RecoveryError(ValueError):
    """A required operation or recovery decision remains unresolved."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _id(value: str) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise RecoveryError(
            "An explicit canonical operation or family UUID is required"
        )
    return value


def combine_limits(previous: Mapping[str, int], floors: list[dict]) -> dict[str, int]:
    limits = dict(previous)
    for entry in floors:
        name, value = entry["name"], entry["value"]
        if not isinstance(name, str) or not name or type(value) is not int or value < 0:
            raise RecoveryError("Invalid generator reservation")
        limits[name] = max(limits.get(name, 0), value)
    return limits


def _merge_definitions(previous: dict, sequences: list[dict]) -> dict:
    definitions = dict(previous)
    for seq in sequences:
        definition = sequence_definition(seq)
        name = seq["name"]
        if name in definitions and definitions[name] != definition:
            raise RecoveryError(f"Generator definition changed for {name}")
        definitions[name] = definition
    return definitions


def _connect(path: Path, *, write: bool) -> sqlite3.Connection:
    if not path.is_absolute() or path.is_symlink():
        raise RecoveryError("Select an absolute, local recovery authority")
    if not path.is_file():
        raise RecoveryError("Missing recovery state. Use explicit handoff or recovery.")
    mode = "rw" if write else "ro"
    db = sqlite3.connect(
        path.as_uri() + "?mode=" + mode, uri=True, isolation_level=None
    )
    db.row_factory = sqlite3.Row
    if write:
        db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def _transaction(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def runtime_member(handoff: dict, binding: dict, cfg: dict) -> dict:
    """Select a previously bound runtime path without changing the physical member."""
    from daylily_tapdb.runtime_principal import _target

    target = _target(cfg)
    recorded = binding["target"]
    if (
        binding["format"] != "tapdb-runtime-principal/v1"
        or binding["operation"] != "bind"
        or binding["status"] != "applied"
        or not binding["plan_sha256"]
        or binding["scope"]["config_identity"] != target["config_path"]
        or recorded["issuance_profile"] != handoff["issuer"]
    ):
        raise RecoveryError("Select the applied binding of the outgoing issuer")
    # The pinned client route can be set at maintenance time. The cluster,
    # database, port, principals and complete registered scope remain exact.
    for key in set(recorded) | set(target):
        if key != "hostaddr" and recorded.get(key) != target.get(key):
            raise RecoveryError(
                f"Runtime binding differs from the selected operator at {key}"
            )
    original = handoff["member"]
    if original not in handoff["members"]:
        raise RecoveryError("The outgoing operator did not establish this member")
    for key, value in original["target"].items():
        if key != "config_identity" and recorded[key] != value:
            raise RecoveryError(
                f"Runtime binding differs from the outgoing member at {key}"
            )
    return {
        **original,
        "target": {**original["target"], "config_identity": target["config_path"]},
    }


def adopt(
    path: Path,
    handoff: dict,
    *,
    actor: str,
    binding: dict | None = None,
    cfg: dict | None = None,
) -> dict:
    """Consume only a v19 manifest from the outgoing operator. Never read prior journals."""
    if not str(handoff.get("source_release", "")).startswith("18."):
        raise RecoveryError("Only the outgoing 18.x operator can publish an adoption")
    if {"archived_member", "preserved_reservations"}.intersection(
        handoff.get("positions", {})
    ):
        raise RecoveryError("Rename history requires explicit renamed-member adoption")
    if (binding is None) != (cfg is None):
        raise RecoveryError("Provide the binding and registered configuration together")
    if binding is not None:
        member = runtime_member(handoff, binding, cfg)
        if member == handoff["member"]:
            raise RecoveryError("The operator already uses this configuration identity")
        if member in handoff["members"]:
            raise RecoveryError(
                "The registered path already identifies a family member"
            )
        handoff = {
            **handoff,
            "member": member,
            "members": [*handoff["members"], member],
            "positions": {
                **handoff["positions"],
                "runtime_binding": {
                    "previous": handoff["member"],
                    "plan": binding["plan_sha256"],
                    "scope": binding["scope"],
                    "user": binding["target"]["user"],
                },
            },
        }
    _initialize(path, handoff, actor=actor)
    return handoff["member"]


def _validate_handoff(
    handoff: dict, *, actor: str
) -> tuple[str, IssuanceProfile, dict[str, int], dict]:
    """Validate outgoing history before resolving any successor identity."""
    fields = {
        "format",
        "family_id",
        "member",
        "members",
        "positions",
        "floors",
        "definitions",
        "pending",
        "source_release",
        "issuer",
        "authorization",
        "historical_roles",
    }
    if set(handoff) != fields or handoff["format"] != FORMAT:
        raise RecoveryError("Only a TapDB 19 handoff is accepted")
    family = _id(handoff["family_id"])
    if handoff["pending"] != {}:
        raise RecoveryError(
            "Resolve all pending operations with their original operator"
        )
    if not actor.strip() or not handoff["authorization"].strip():
        raise RecoveryError("Named operator and explicit handoff approval required")
    member = handoff["member"]
    if member not in handoff["members"] or not handoff["positions"]:
        raise RecoveryError(
            "Handoff must identify the active member and journal positions"
        )
    if (
        not member.get("target")
        or not member.get("physical_target")
        or not handoff["issuer"]
    ):
        raise RecoveryError("Missing handoff identity or current issuer")
    profile = IssuanceProfile.from_mapping(handoff["issuer"])
    if (
        profile.version == 1
        and profile.mode == "canonical"
        and handoff["source_release"].startswith("18.")
        and not {"backup_id", "source_contract", "retained_core"}
        <= handoff["historical_roles"].keys()
    ):
        raise RecoveryError(
            "The outgoing operator must resolve shared historical roles"
        )
    floors = combine_limits({}, handoff["floors"])
    definitions = _merge_definitions({}, handoff["definitions"])
    if not definitions or floors.keys() - definitions.keys():
        raise RecoveryError("Incomplete retained generator definitions")
    return family, profile, floors, definitions


def _initialize(path: Path, handoff: dict, *, actor: str) -> None:
    family, profile, floors, definitions = _validate_handoff(handoff, actor=actor)
    member = handoff["member"]
    if not path.is_absolute() or not path.parent.is_dir():
        raise RecoveryError("Existing absolute recovery directory required")
    # The operator must explicitly resolve an interrupted initialization.
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    db = _connect(path, write=True)
    try:
        with _transaction(db):
            db.execute("PRAGMA user_version=19")
            db.execute("""CREATE TABLE current (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                family TEXT NOT NULL, generation INTEGER NOT NULL, active TEXT,
                member TEXT NOT NULL, issuer TEXT NOT NULL,
                floors TEXT NOT NULL, definitions TEXT NOT NULL, historical_roles TEXT NOT NULL)""")
            db.execute("""CREATE TABLE members (
                identity TEXT PRIMARY KEY, generation INTEGER NOT NULL, operation TEXT NOT NULL)""")
            db.executemany(
                "INSERT INTO members VALUES (?,0,?)",
                [(_json(item), family) for item in handoff["members"]],
            )
            db.execute("""CREATE TABLE operations (
                id TEXT PRIMARY KEY, request TEXT NOT NULL, status TEXT NOT NULL,
                stage TEXT, attempt INTEGER NOT NULL, started TEXT NOT NULL)""")
            db.execute("""CREATE TABLE events (
                generation INTEGER PRIMARY KEY, operation TEXT NOT NULL, stage TEXT NOT NULL,
                phase TEXT NOT NULL, actor TEXT NOT NULL, occurred TEXT NOT NULL,
                detail TEXT NOT NULL)""")
            db.execute(
                "CREATE INDEX events_for_operation ON events(operation,generation)"
            )
            for operation in ("UPDATE", "DELETE"):
                db.execute(f"""CREATE TRIGGER prevent_{operation} BEFORE {operation} ON events
                           BEGIN SELECT RAISE(ABORT, 'immutable recovery event'); END""")
            db.execute(
                "INSERT INTO current VALUES (1,?,0,NULL,?,?,?,?,?)",
                (
                    family,
                    _json(member),
                    _json(profile.to_dict()),
                    _json(floors),
                    _json(definitions),
                    _json(handoff["historical_roles"]),
                ),
            )
            db.execute(
                "INSERT INTO events VALUES (0,?,?,?,?,?,?)",
                (family, "handoff", "committed", actor, _now(), _json(handoff)),
            )
    finally:
        db.close()


@dataclass(frozen=True)
class State:
    family: str
    generation: int
    active: str | None
    member: dict
    issuer: dict
    floors: dict
    definitions: dict
    historical_roles: dict

    def allocator_floors(self) -> list[dict]:
        return [
            {"name": name, "value": value, "source": f"recovery:{self.family}"}
            for name, value in self.floors.items()
        ]


class Journal:
    def __init__(self, db: sqlite3.Connection, family: str, actor: str):
        self.db, self.family, self.actor = db, _id(family), actor
        if (
            not actor.strip()
            or db.execute("PRAGMA user_version").fetchone()[0] != VERSION
        ):
            raise RecoveryError("Expected version 19 and explicit attribution")

    def current(self) -> State:
        row = self.db.execute("SELECT * FROM current WHERE singleton=1").fetchone()
        if not row or row["family"] != self.family:
            raise RecoveryError("Missing or foreign recovery checkpoint")
        return State(
            self.family,
            row["generation"],
            row["active"],
            *(
                json.loads(row[k])
                for k in (
                    "member",
                    "issuer",
                    "floors",
                    "definitions",
                    "historical_roles",
                )
            ),
        )

    def member_position(self, member: dict) -> dict | None:
        row = self.db.execute(
            "SELECT generation,operation FROM members WHERE identity=?",
            (_json(member),),
        ).fetchone()
        return dict(row) if row else None

    def operation(self, op: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM operations WHERE id=?", (_id(op),)
        ).fetchone()
        if not row:
            raise RecoveryError("Unknown migration operation")
        return {**dict(row), "request": json.loads(row["request"])}

    def results(self, op: str) -> dict[str, dict]:
        # This index is scoped to one attempt family, never the archive.
        rows = self.db.execute(
            """SELECT stage,detail FROM events
            WHERE operation=? AND phase='committed' ORDER BY generation""",
            (_id(op),),
        )
        return {r["stage"]: json.loads(r["detail"]) for r in rows}

    def recovery(self, op: str) -> dict | None:
        """A successor is bound by a separate event, never by editing a request."""
        row = self.db.execute(
            "SELECT detail FROM events WHERE operation=? AND phase='reservation_recovery'",
            (_id(op),),
        ).fetchone()
        return json.loads(row["detail"])["recovery"] if row else None

    def sql_recovery(self, op: str) -> dict | None:
        row = self.db.execute(
            "SELECT detail FROM events WHERE operation=? AND phase='sql_recovery'",
            (_id(op),),
        ).fetchone()
        return json.loads(row["detail"])["recovery"] if row else None

    def binding_recovery(self, op: str) -> dict | None:
        row = self.db.execute(
            "SELECT detail FROM events WHERE operation=? AND phase='binding_recovery'",
            (_id(op),),
        ).fetchone()
        return json.loads(row["detail"])["recovery"] if row else None

    def _ready_status(self, op: str) -> str:
        # Older executables only understand 'ready'. They must not launch a
        # stage after a successor has accepted responsibility for the operation.
        if self.binding_recovery(op) is not None:
            return "binding_recovery_ready"
        if self.sql_recovery(op) is not None:
            return "sql_recovery_ready"
        return "recovery_ready" if self.recovery(op) is not None else "ready"

    def _event(self, op: str, stage: str, phase: str, detail: dict) -> None:
        self.db.execute("UPDATE current SET generation=generation+1 WHERE singleton=1")
        self.db.execute(
            """INSERT INTO events SELECT generation,?,?,?,?,?,?
            FROM current WHERE singleton=1""",
            (op, stage, phase, self.actor, _now(), _json(detail)),
        )

    def interrupted(self, op: str, stage: str, attempt: int, reason: str) -> None:
        with _transaction(self.db):
            if self._require(op, "pending", stage)["attempt"] != attempt:
                raise RecoveryError("The interrupted process no longer owns this stage")
            self._event(
                op, stage, "interrupted", {"attempt": attempt, "reason": reason}
            )

    def start(
        self,
        op: str,
        request: dict,
        *,
        generation: int,
        transition: ReviewedTransition | None = None,
    ) -> None:
        with _transaction(self.db):
            state = self.current()
            if op == self.family:
                raise RecoveryError("Operation and family must have distinct UUIDs")
            if state.active or state.generation != generation:
                raise RecoveryError(
                    "Family is busy or the plan is stale. Resume its owner or replan."
                )
            detail: dict[str, Any] = {"generation": generation}
            if ("applied_issuer_transition" in request) != (transition is not None):
                raise RecoveryError("Issuer transition differs from the reviewed plan")
            if transition is not None:
                if (
                    request["mode"] != "internal"
                    or request["family"] != state.family
                    or request["generation"] != generation
                    or request["active_member"] != state.member
                    or request["destination"] != state.member
                    or request["applied_issuer_transition"] != transition.evidence
                    or request["previous_issuer"] != transition.evidence["new_profile"]
                ):
                    raise RecoveryError(
                        "Issuer transition differs from the reviewed plan"
                    )
                # Consume the already applied result once, under the same write
                # lock and generation as plan acceptance. Never replay issuance.
                transition.inspect(state, planning=False)
                self.db.execute(
                    "UPDATE current SET issuer=? WHERE singleton=1",
                    (_json(transition.evidence["new_profile"]),),
                )
                detail["applied_issuer_transition"] = transition.evidence
            self.db.execute(
                "INSERT INTO operations VALUES (?,?,'ready',NULL,0,?)",
                (_id(op), _json(request), _now()),
            )
            self.db.execute("UPDATE current SET active=? WHERE singleton=1", (op,))
            self._event(op, "plan", "accepted", detail)

    def _require(self, op: str, status: str, stage: str | None) -> dict:
        row = self.operation(op)
        if (
            self.current().active != op
            or row["status"] != status
            or row["stage"] != stage
        ):
            raise RecoveryError("The operation does not own this checkpoint and phase")
        return row

    def intent(self, op: str, stage: str, *, generation: int) -> int:
        with _transaction(self.db):
            row = self._require(op, self._ready_status(op), None)
            if generation != self.current().generation or stage in self.results(op):
                raise RecoveryError("Stale stage or already committed operation")
            attempt = row["attempt"] + 1
            self.db.execute(
                "UPDATE operations SET status='pending',stage=?,attempt=? WHERE id=?",
                (stage, attempt, op),
            )
            self._event(op, stage, "intent", {"attempt": attempt})
            return attempt

    def reserve(
        self,
        op: str,
        stage: str,
        *,
        attempt: int,
        sequences: list[dict],
        floors: list[dict],
    ) -> None:
        """Retain even an interrupted or rolled-back attempt's exposed high water."""
        with _transaction(self.db):
            if self._require(op, "pending", stage)["attempt"] != attempt:
                raise RecoveryError("Stale reservation attempt")
            state = self.current()
            limits = combine_limits(state.floors, floors)
            definitions = _merge_definitions(state.definitions, sequences)
            if limits.keys() - definitions.keys():
                raise RecoveryError("Reservation has no matching generator definition")
            changed = {k: v for k, v in limits.items() if state.floors.get(k) != v}
            added = {k: v for k, v in definitions.items() if k not in state.definitions}
            if changed or added:
                self.db.execute(
                    "UPDATE current SET floors=?,definitions=? WHERE singleton=1",
                    (_json(limits), _json(definitions)),
                )
                self._event(
                    op, stage, "reserved", {"floors": changed, "definitions": added}
                )

    def retain_acl(self, op: str, stage: str, attempt: int, acl: dict) -> None:
        with _transaction(self.db):
            if self._require(op, "pending", stage)["attempt"] != attempt:
                raise RecoveryError("Stale quarantine attempt")
            self._event(op, stage, "original_acl", {"attempt": attempt, "acl": acl})

    def events(self, op: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE operation=? ORDER BY generation", (_id(op),)
        )
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    def finish(
        self,
        op: str,
        stage: str,
        detail: dict,
        *,
        attempt: int,
        terminal: bool = False,
        member: dict | None = None,
        issuer: dict | None = None,
    ) -> None:
        with _transaction(self.db):
            if self._require(op, "pending", stage)["attempt"] != attempt:
                raise RecoveryError("Stale operation attempt")
            if member is not None:
                self.db.execute(
                    "UPDATE current SET member=? WHERE singleton=1", (_json(member),)
                )
                self.db.execute(
                    """INSERT INTO members SELECT ?,generation+1,? FROM current
                    WHERE singleton=1 ON CONFLICT(identity) DO UPDATE SET
                    generation=excluded.generation,operation=excluded.operation""",
                    (_json(member), op),
                )
            if issuer is not None:
                self.db.execute(
                    "UPDATE current SET issuer=? WHERE singleton=1", (_json(issuer),)
                )
            self._event(op, stage, "committed", detail)
            self.db.execute(
                "UPDATE operations SET status=?,stage=NULL WHERE id=?",
                ("completed" if terminal else self._ready_status(op), op),
            )
            if terminal:
                self.db.execute("UPDATE current SET active=NULL WHERE singleton=1")

    def retry(
        self,
        op: str,
        stage: str,
        attempt: int,
        *,
        resolution: str,
        recovery: dict | None = None,
        sql_recovery: dict | None = None,
        binding_recovery: dict | None = None,
    ) -> None:
        """An explicit owning-system resolution is mandatory after an ambiguous stop."""
        with _transaction(self.db):
            if (
                self._require(op, "pending", stage)["attempt"] != attempt
                or not resolution.strip()
            ):
                raise RecoveryError(
                    "Reconciliation requires the matching attempt and resolution"
                )
            detail = {"attempt": attempt, "resolution": resolution}
            if binding_recovery is not None:
                choice = binding_recovery["selection"]
                if (
                    stage != "binding"
                    or recovery is not None
                    or sql_recovery is not None
                    or self.binding_recovery(op) is not None
                    or choice["generation"] != self.current().generation
                    or choice["operation"] != op
                    or choice["family"] != self.family
                    or choice["attempt"] != attempt
                    or binding_recovery["committed"] != self.results(op)
                ):
                    raise RecoveryError("Stale or foreign binding recovery decision")
                self._event(
                    op,
                    stage,
                    "binding_recovery",
                    {**detail, "recovery": binding_recovery},
                )
            elif sql_recovery is not None:
                proposal = sql_recovery["proposal"]
                if (
                    stage != "sql"
                    or recovery is not None
                    or self.sql_recovery(op) is not None
                    or proposal["generation"] != self.current().generation
                    or proposal["attempt"] != attempt
                    or proposal["operation"] != op
                    or proposal["family"] != self.family
                    or proposal["original_plan"] != self.operation(op)["request"]
                    or proposal["backup_recovery"] != self.recovery(op)
                ):
                    raise RecoveryError("Stale or foreign SQL recovery decision")
                self._event(
                    op, stage, "sql_recovery", {**detail, "recovery": sql_recovery}
                )
            elif recovery is not None:
                state = self.current()
                choice = recovery["selection"]
                if (
                    stage != "backup"
                    or self.recovery(op) is not None
                    or choice["family"] != self.family
                    or choice["operation"] != op
                    or choice["generation"] != state.generation
                    or choice["attempt"] != attempt
                    or state.member != recovery["member"]
                ):
                    raise RecoveryError("Stale or foreign backup recovery decision")
                self._event(
                    op, stage, "reservation_recovery", {**detail, "recovery": recovery}
                )
            else:
                self._event(op, stage, "retryable", detail)
            self.db.execute(
                "UPDATE operations SET status=?,stage=NULL WHERE id=?",
                (self._ready_status(op), op),
            )


@contextmanager
def journal(path: Path, family: str, actor: str, *, write: bool) -> Iterator[Journal]:
    db = _connect(path, write=write)
    try:
        yield Journal(db, family, actor)
    finally:
        db.close()
