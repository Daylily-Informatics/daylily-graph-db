"""Closed, ordinal fixtures and independent answer keys for the evaluation.

An integer is a position in the creation batch. Only the native batch receipt
binds a position to a persisted identifier and revision.
"""

from dataclasses import dataclass, field
from functools import cached_property


@dataclass(frozen=True)
class Hop:
    source: str
    relation: str
    target: str
    predicate: str
    reverse: bool = False


MATERIAL = (
    Hop("library", "derived_from", "extract", "has_extract"),
    Hop("extract", "derived_from", "portion", "has_portion"),
    Hop("portion", "derived_from", "specimen", "has_specimen"),
)
ROUTES = {
    "impact": (Hop("run", "member_of", "library", "has_member", True), *MATERIAL),
    "provenance": (
        Hop("result", "output_of", "analysis", "has_analysis"),
        Hop("analysis", "used", "library", "used_library"),
        *MATERIAL,
    ),
}
TYPES = ("run", "result", "analysis", "library", "extract", "portion", "specimen",
         "location", "producer")
RULE_VERSION = "1"
LINEAGE_VERSION = "1.0.0"


def code(role: str) -> str:
    return f"data/evaluation/{role}/1.0/"


@dataclass(frozen=True)
class Case:
    specimen: int
    portion: int
    extract: int
    first: int
    second: int
    analysis: int
    result: int
    portion_origin: int
    extraction: int
    first_origin: int
    second_origin: int
    membership: int
    other_membership: int
    first_input: int
    second_input: int
    output: int


@dataclass
class Fixture:
    """Two runs, paired inputs and one independent specimen per case."""

    roles: list[str] = field(default_factory=lambda: ["run", "run"])
    edges: list[tuple[int, int, str]] = field(default_factory=list)
    cases: list[Case] = field(default_factory=list)

    def add(self, role: str) -> int:
        self.roles.append(role)
        return len(self.roles) - 1

    def link(self, parent: int, child: int, relation: str) -> int:
        self.edges.append((parent, child, relation))
        return len(self.edges) - 1

    def hidden(self, scope: str) -> frozenset[int]:
        if scope == "full":
            return frozenset()
        if scope == "restricted":
            # Lose one run member. Hide the alternative path for the correction.
            return frozenset({self.cases[-1].first, self.cases[0].second})
        raise ValueError("Unknown visibility policy")

    def root(self, question: str, index: int) -> int:
        return 0 if question == "impact" else self.cases[index].result


def fixture(size: int) -> Fixture:
    if size < 2:
        raise ValueError("At least two independent specimens are required")
    f = Fixture()
    for _ in range(size):
        specimen = f.add("specimen")
        portion = f.add("portion")
        extract = f.add("extract")
        first, second = f.add("library"), f.add("library")
        analysis, result = f.add("analysis"), f.add("result")
        f.cases.append(Case(
            specimen, portion, extract, first, second, analysis, result,
            f.link(portion, specimen, "derived_from"),
            f.link(extract, portion, "derived_from"),
            f.link(first, extract, "derived_from"),
            f.link(second, extract, "derived_from"),
            f.link(first, 0, "member_of"),
            f.link(second, 1, "member_of"),
            f.link(analysis, first, "used"),
            f.link(analysis, second, "used"),
            f.link(result, analysis, "output_of"),
        ))
    # These facts are deliberately true. None establishes contribution.
    a, b = f.cases[:2]
    f.link(a.analysis, b.first, "received")
    place, producer = f.add("location"), f.add("producer")
    f.link(a.result, place, "placed_at")
    f.link(b.result, place, "placed_at")
    f.link(b.result, producer, "produced_by")
    f.link(producer, place, "located_at")
    return f


# Alternating node and assertion positions, in explanation order.
type Route = tuple[int, ...]


def answers(f: Fixture, question: str, index: int, scope: str,
            withdrawals: int) -> dict[int, set[Route]]:
    """Derive expected support from the case design without walking the graph."""
    if withdrawals not in (0, 1, 2):
        raise ValueError("Unknown correction stage")
    hidden = f.hidden(scope)
    if question == "impact":
        return {
            c.specimen: {(
                0, c.membership, c.first, c.first_origin, c.extract,
                c.extraction, c.portion, c.portion_origin, c.specimen,
            )}
            for c in f.cases if c.first not in hidden
        }
    if question != "provenance":
        raise ValueError("Unknown question")
    c = f.cases[index]
    support = (
        (c.first_input, c.first, c.first_origin),
        (c.second_input, c.second, c.second_origin),
    )
    paths = {
        (c.result, c.output, c.analysis, edge, library, origin, c.extract,
         c.extraction, c.portion, c.portion_origin, c.specimen)
        for edge, library, origin in support[withdrawals if index == 0 else 0:]
        if library not in hidden
    }
    return {c.specimen: paths} if paths else {}


@dataclass(frozen=True)
class Identity:
    euid: str
    revision: int


@dataclass
class Bound:
    fixture: Fixture
    nodes: list[Identity]
    edges: list[Identity]

    def proof(self, route: Route) -> tuple[Identity, ...]:
        return tuple((self.edges if i % 2 else self.nodes)[position]
                     for i, position in enumerate(route))

    @cached_property
    def edge_order(self):
        return {edge.euid: i for i, edge in enumerate(self.edges)}


@dataclass
class Answer:
    """One visible, ordered witness per endpoint, or an explicitly ID-only read."""

    ids: frozenset[str]
    proofs: tuple[tuple[Identity, ...], ...] | None
    complete: bool = True
    partial: bool = False
    truncated: bool = False

    def disposition(self, bound: Bound, expected: dict[int, set[Route]], *,
                    ids_only: bool) -> str:
        if self.truncated:
            return "truncated"
        if self.partial or not self.complete:
            return "partial"
        if self.ids != {bound.nodes[i].euid for i in expected}:
            return "incorrect_set"
        if ids_only:
            return "ids_only" if self.proofs is None else "wrong_workload"
        if self.proofs is None or len(self.proofs) != len(self.ids):
            return "incorrect_evidence"
        allowed = {bound.proof(path) for paths in expected.values() for path in paths}
        if any(path not in allowed for path in self.proofs):
            return "incorrect_evidence"
        if {path[-1].euid for path in self.proofs} != self.ids:
            return "incorrect_evidence"
        return "complete"


def one_per_target(paths: list[tuple[Identity, ...]], bound: Bound) -> Answer:
    # Keep the witness choice stable across SQL plans and SPARQL row orders.
    unique = {}
    for path in sorted(paths, key=lambda p: tuple(bound.edge_order[e.euid] for e in p[1::2])):
        unique.setdefault(path[-1].euid, path)
    return Answer(frozenset(unique), tuple(unique.values()))
