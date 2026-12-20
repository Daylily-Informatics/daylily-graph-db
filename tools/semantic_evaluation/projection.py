"""Benchmark-only PostgreSQL read model on an operator-provisioned study relation.

The TapDB runtime supplies authorized input. Separate, policy-specific logins
only append ordinal evidence or select from the corresponding study relation.
There is no runtime DDL, grant, cleanup, or production provisioning path.
"""

from __future__ import annotations

import os
from contextlib import ExitStack
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, Integer, MetaData, Table, Text, create_engine, insert, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from .cases import ROUTES, RULE_VERSION, Answer, Identity, one_per_target
from .postgres import FixedSQL

_Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]


class ProjectionSettings(BaseModel):
    """Private operator declaration for one dedicated, fixed-policy study."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    study_only: Literal[True]
    schema_name: _Name
    scope: Literal["full", "restricted"]
    loader_user: _Name
    reader_user: _Name

    @model_validator(mode="after")
    def distinct_roles(self):
        if self.reader_user == self.loader_user:
            raise ValueError("Use separate SELECT-only and INSERT-only study logins")
        if self.schema_name in {"public", "information_schema"} or self.schema_name.startswith("pg_"):
            raise ValueError("Use a dedicated study schema")
        return self

    def bind(self, rt, db, scope: str, stack: ExitStack):
        if self.scope != scope or self.schema_name == rt.schema:
            raise ValueError("Projection requires a matching policy and separate study schema")
        if rt.name in (self.reader_user, self.loader_user):
            raise ValueError("The TapDB runtime cannot be a study-table login")
        # Keep the exact non-production target, transport and TLS settings.
        # Neither study engine inherits the runtime password or IAM provider.
        def engine(user, variable):
            password = os.environ.get(variable)
            if not password:
                raise ValueError(f"Missing study credential {variable}")
            url = db.engine.url.set(username=user, password=password)
            result = create_engine(
                url, pool_size=1, max_overflow=0, hide_parameters=True
            )
            stack.callback(result.dispose)
            return result

        return StudyStore(
            self,
            loader=engine(self.loader_user, "TAPDB_STUDY_LOADER_PASSWORD"),
            reader=engine(self.reader_user, "TAPDB_STUDY_READER_PASSWORD"),
        )


def relation(settings: ProjectionSettings) -> Table:
    """Describe an existing table without executing or reflecting its schema."""
    return Table(
        "evidence_" + settings.scope, MetaData(),
        Column("series", PG_UUID(as_uuid=True), nullable=False),
        Column("generation", PG_UUID(as_uuid=True), nullable=False),
        Column("policy", Text, nullable=False),
        Column("rule_version", Text, nullable=False),
        Column("question", Text, nullable=False),
        Column("root_ordinal", Integer, nullable=False),
        Column("target_ordinal", Integer, nullable=False),
        Column("proof", JSONB, nullable=False),
        schema=settings.schema_name,
    )


class StudyStore:
    """One restricted or full evaluation series, never shared across runs."""

    def __init__(self, settings: ProjectionSettings, *, loader, reader):
        self.table = relation(settings)
        self.loader = loader
        self.reader = reader
        self.scope = settings.scope
        self.series = uuid4()
        self.current: UUID | None = None

    def publish(self, records):
        # Detach the old generation before starting the replacement. A failed
        # source read or insert cannot turn an older witness into a current one.
        self.current = None
        generation = uuid4()
        rows = [
            dict(
                series=self.series, generation=generation, policy=self.scope,
                rule_version=RULE_VERSION, question=question,
                root_ordinal=proof[0][0], target_ordinal=proof[-1][0], proof=proof,
            )
            for question, proof in records
        ]
        with self.loader.begin() as connection:
            if rows:
                connection.execute(insert(self.table), rows)
        self.current = generation

    def read(self, question: str, root: int, *, ids_only: bool):
        if self.current is None:
            raise RuntimeError("No committed study generation for this scope")
        cols = self.table.c
        statement = select(cols.target_ordinal).distinct() if ids_only else select(cols.proof)
        statement = statement.where(
            cols.series == self.series, cols.generation == self.current,
            cols.policy == self.scope, cols.rule_version == RULE_VERSION,
            cols.question == question, cols.root_ordinal == root,
        )
        with self.reader.connect() as connection:
            return connection.scalars(statement).all()


class Projection(FixedSQL):
    """Build from one runtime snapshot, then read policy-bound ordinal paths."""

    def __init__(self, rt, db, bound, scope, *, store: StudyStore):
        super().__init__(rt, db, bound, scope)
        if store.scope != scope:
            raise ValueError("Projection policy mismatch")
        self.store = store
        self.ordinals = (
            {record.euid: i for i, record in enumerate(bound.nodes)},
            bound.edge_order,
        )

    def _records(self):
        with self.rt.actor("evaluation-export"), self.db.session_scope(read_snapshot=True) as session:
            for question in ROUTES:
                for _, _, _, raw in session.execute(self.source(question)):
                    # Preserve the actual selected revisions. No TapDB identifiers
                    # or properties are written to the study schema.
                    yield question, [
                        [self.ordinals[index % 2][key], revision]
                        for index, (key, revision) in enumerate(zip(raw[::2], raw[1::2], strict=True))
                    ]

    def rebuild(self):
        self.store.publish(self._records())

    def read(self, question: str, root: str, *, ids_only: bool) -> Answer:
        rows = self.store.read(question, self.ordinals[0][root], ids_only=ids_only)
        records = (self.bound.nodes, self.bound.edges)
        if ids_only:
            return Answer(frozenset(records[0][i].euid for i in rows), None)
        paths = [
            tuple(
                Identity(records[index % 2][ordinal].euid, revision)
                for index, (ordinal, revision) in enumerate(proof)
            )
            for proof in rows
        ]
        return one_per_target(paths, self.bound)
