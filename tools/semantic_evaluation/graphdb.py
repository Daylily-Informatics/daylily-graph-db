"""Optional GraphDB benchmark over a scoped ordinal export, never an authority."""

import os
import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage

from .cases import LINEAGE_VERSION, MATERIAL, ROUTES, Answer, Identity, one_per_target
from .postgres import Reader


class Settings(BaseModel):
    """Operator-supplied conditions for existing licensed loopback repositories."""

    model_config = ConfigDict(strict=True, extra="forbid")
    port: int = Field(ge=1, le=65535)
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    edition: str = Field(pattern=r"^[A-Za-z0-9 ._-]+$")
    licensed: Literal[True]
    auth: Literal["none", "bearer"]
    empty: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    rdfsplus_optimized: str = Field(pattern=r"^[A-Za-z0-9_-]+$")

    @model_validator(mode="after")
    def distinct_repositories(self):
        if self.empty == self.rdfsplus_optimized:
            raise ValueError("Use separate empty and rdfsplus-optimized repositories")
        return self

    def connect(self, stack, *, infer):
        import httpx

        headers = {}
        if self.auth == "bearer":
            token = os.environ.get("GRAPHDB_TOKEN")
            if not token:
                raise ValueError("GraphDB bearer mode requires GRAPHDB_TOKEN")
            headers["Authorization"] = "Bearer " + token
        repo = self.rdfsplus_optimized if infer else self.empty
        return stack.enter_context(httpx.Client(
            base_url=f"http://127.0.0.1:{self.port}/repositories/{repo}/",
            headers=headers, trust_env=False, timeout=None,
        ))


def query(namespace: str, question: str, root: int, infer: bool, ids_only: bool) -> str:
    """The inferred material closure still needs an explicit visible proof."""
    route = ROUTES[question]
    end = len(route)
    patterns = [f"VALUES ?n0 {{ t:n{root} }}", f"?n{end} t:role t:specimen ."]
    projection = [f"?n{end}"] if ids_only else ["?n0", "?v0"]
    if not ids_only:
        patterns.append("?n0 t:revision ?v0 .")
    for i, step in enumerate(route):
        j = i + 1
        if not infer or step not in MATERIAL:
            patterns.append(f"?n{i} t:{step.predicate} ?n{j} .")
        elif step == MATERIAL[0]:
            patterns.append(f"?n{i} t:ancestor ?n{end} .")
        if not ids_only:
            patterns.extend((
                f"?e{i} t:from ?n{i} ; t:property t:{step.predicate} ; "
                f"t:to ?n{j} ; t:revision ?w{i} .",
                f"?n{j} t:role t:{step.target} ; t:revision ?v{j} .",
            ))
            projection.extend((f"?e{i}", f"?w{i}", f"?n{j}", f"?v{j}"))
    return (
        f"PREFIX t: <{namespace}>\nSELECT DISTINCT {' '.join(projection)} WHERE {{\n"
        + "\n".join(patterns) + "\n}"
    )


class GraphDB(Reader):
    """One exported visibility policy. No per-read owner authorization."""

    def __init__(self, *args, http, infer: bool):
        super().__init__(*args)
        self.http = http
        self.infer = infer
        self.namespace = None
        self.nodes = {value.euid: i for i, value in enumerate(self.bound.nodes)}
        self.edges = {value.euid: i for i, value in enumerate(self.bound.edges)}

    def _facts(self, namespace):
        # Query actual current, scoped assertions. Corrections cannot leave
        # support behind via the original batch receipts.
        yield f"@prefix t: <{namespace}> ."
        yield "@prefix owl: <http://www.w3.org/2002/07/owl#> ."
        yield "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> ."
        yield "t:ancestor a owl:TransitiveProperty ."
        for step in MATERIAL:
            yield f"t:{step.predicate} rdfs:subPropertyOf t:ancestor ."

        node, edge = generic_instance.__table__.c, generic_instance_lineage.__table__.c
        visible = {}
        with self.rt.actor("evaluation-export"), self.db.session_scope(read_snapshot=True) as session:
            for uid, euid, revision, role in session.execute(
                select(node.uid, node.euid, node.record_revision, node.subtype).where(
                    self.policy(node), node.euid.in_(self.nodes), node.category == "data",
                    node.type == "evaluation", node.version == "1.0",
                )
            ):
                position = self.nodes[euid]
                if role != self.bound.fixture.roles[position]:
                    raise ValueError("The fixture's template role changed")
                visible[uid] = position, role
                yield f"t:n{position} t:role t:{role} ; t:revision {revision} ."
            for euid, rev, parent, child, relation in session.execute(
                select(edge.euid, edge.record_revision, edge.parent_instance_uid,
                       edge.child_instance_uid, edge.relationship_type).where(
                    self.policy(edge), edge.euid.in_(self.edges), edge.version == LINEAGE_VERSION,
                    edge.bstatus == "active", edge.json_addl["properties"]["v0_edge"].is_(None),
                )
            ):
                if parent not in visible or child not in visible:
                    continue
                for step in dict.fromkeys(hop for path in ROUTES.values() for hop in path):
                    a, b = (child, parent) if step.reverse else (parent, child)
                    src, src_role = visible[a]
                    dst, dst_role = visible[b]
                    if (src_role, relation, dst_role) != (step.source, step.relation, step.target):
                        continue
                    yield f"t:n{src} t:{step.predicate} t:n{dst} ."
                    yield (
                        f"t:e{self.edges[euid]} t:from t:n{src} ; "
                        f"t:property t:{step.predicate} ; t:to t:n{dst} ; t:revision {rev} ."
                    )

    def rebuild(self):
        self.namespace = None
        namespace = f"urn:tapdb:evaluation:{uuid4().hex}:"
        content = "\n".join(self._facts(namespace)).encode()
        self.http.post(
            "statements", content=content, headers={"Content-Type": "text/turtle"},
        ).raise_for_status()
        self.namespace = namespace

    def _lookup(self, row, key):
        kind = key[0]
        value = row[key]["value"]
        match = re.fullmatch(re.escape(self.namespace) + kind + r"([0-9]+)", value)
        if not match:
            raise ValueError("Unrecognized ordinal in GraphDB answer")
        records = self.bound.nodes if kind == "n" else self.bound.edges
        return records[int(match[1])].euid

    def read(self, question: str, root: str, *, ids_only: bool) -> Answer:
        if self.namespace is None:
            raise RuntimeError("No committed export for this scope")
        sparql = query(self.namespace, question, self.nodes[root], self.infer, ids_only)
        rows = self.http.post(
            str(self.http.base_url).rstrip("/"),
            data={"query": sparql, "infer": str(self.infer).lower()},
            headers={"Accept": "application/sparql-results+json"},
        ).raise_for_status().json()["results"]["bindings"]
        hops = len(ROUTES[question])
        if ids_only:
            return Answer(frozenset(self._lookup(row, f"n{hops}") for row in rows), None)
        paths = []
        for row in rows:
            path = [Identity(self._lookup(row, "n0"), int(row["v0"]["value"]))]
            for i in range(hops):
                path.extend((
                    Identity(self._lookup(row, f"e{i}"), int(row[f"w{i}"]["value"])),
                    Identity(self._lookup(row, f"n{i+1}"), int(row[f"v{i+1}"]["value"])),
                ))
            paths.append(tuple(path))
        return one_per_target(paths, self.bound)
