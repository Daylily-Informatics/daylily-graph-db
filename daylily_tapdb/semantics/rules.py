"""Immutable declarations for one service's local interpretation of lineage."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from itertools import pairwise
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from daylily_tapdb.external_references import _XRF_COORDS


def _exact(value: str) -> str:
    if not value.isprintable() or value.strip() != value:
        raise ValueError("expected exact unpadded text")
    return value


Name = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(_exact)]
Direction = Literal["parent_to_child", "child_to_parent"]
Coordinates = tuple[str, str, str, str]


class _Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Role(_Declaration):
    """Exact sets of owner templates. No wildcard or implicit version matching."""

    name: Name
    templates: tuple[str, ...] = Field(min_length=1)

    @property
    def coordinates(self) -> frozenset[Coordinates]:
        return frozenset(tuple(code[:-1].split("/")) for code in self.templates)

    @model_validator(mode="after")
    def _validate(self):
        if len(set(self.templates)) != len(self.templates):
            raise ValueError("duplicate role template")
        for code in self.templates:
            parts = code.split("/")
            if (
                len(parts) != 5
                or parts[-1]
                or any(
                    not part
                    or part.strip() != part
                    or "*" in part
                    or not part.isprintable()
                    for part in parts[:4]
                )
            ):
                raise ValueError("expected category/type/subtype/version/")
            if (
                parts[:2] == ["reference", "external_identifier"]
                and tuple(parts[:4]) not in _XRF_COORDS
            ):
                raise ValueError("unsupported external reference template")
        return self


class Predicate(_Declaration):
    """A typed conclusion. An inverse name generates its reversed query."""

    name: Name
    source: Name
    target: Name
    inverse: Name | None = None
    broader: tuple[Name, ...] = ()
    transitive: bool = False
    paths: tuple[Annotated[tuple[Name, ...], Field(min_length=2)], ...] = ()


class NativeRule(_Declaration):
    """One exact binding of a physical edge to a declared predicate."""

    predicate: Name
    relationship_type: Name
    version: Name
    direction: Direction
    # An unannotated lineage and an explicitly versioned v0 assertion are
    # separate bindings. Historical writer labels remain exact owner input.
    writer_contract: Name | None = None


class SemanticRegistry(_Declaration):
    """One service's immutable version of the public roles and local rules."""

    service_id: Name
    version: Name
    roles: tuple[Role, ...] = Field(min_length=1)
    predicates: tuple[Predicate, ...] = Field(min_length=1)
    rules: tuple[NativeRule, ...] = Field(min_length=1)

    def bindings(self) -> dict[str, tuple[Predicate, bool]]:
        out = {p.name: (p, False) for p in self.predicates}
        for predicate in self.predicates:
            if predicate.inverse is not None:
                if predicate.inverse in out:
                    raise ValueError("duplicate predicate or ambiguous inverse")
                out[predicate.inverse] = (predicate, True)
        return out

    @model_validator(mode="after")
    def _check_registry(self):
        roles = {role.name: role.coordinates for role in self.roles}
        predicates = {p.name: p for p in self.predicates}
        if len(roles) != len(self.roles) or len(predicates) != len(self.predicates):
            raise ValueError("duplicate role or predicate")
        bindings = self.bindings()
        dependencies: dict[str, set[str]] = {name: set() for name in predicates}
        for p in self.predicates:
            if p.source not in roles or p.target not in roles:
                raise ValueError("unknown endpoint role")
            if p.transitive and p.source != p.target:
                raise ValueError("transitivity requires identical endpoint roles")
            if roles[p.source] & _XRF_COORDS or (
                p.inverse and roles[p.target] & _XRF_COORDS
            ):
                raise ValueError("a typed external reference is terminal")
            if len(set(p.paths)) != len(p.paths) or len(set(p.broader)) != len(
                p.broader
            ):
                raise ValueError("duplicate path or broader predicate")

        for p in self.predicates:
            for name in p.broader:
                if name not in predicates:
                    raise ValueError("unknown broader predicate")
                broad = predicates[name]
                if not (
                    roles[p.source] <= roles[broad.source]
                    and roles[p.target] <= roles[broad.target]
                ):
                    raise ValueError("broader predicate excludes narrower endpoints")
                dependencies[name].add(p.name)
            for path in p.paths:
                pairs = []
                for name in path:
                    if name not in bindings:
                        raise ValueError("unknown path predicate")
                    step, reverse = bindings[name]
                    dependencies[p.name].add(step.name)
                    pairs.append(
                        (step.target, step.source)
                        if reverse
                        else (step.source, step.target)
                    )
                if (
                    pairs[0][0] != p.source
                    or pairs[-1][1] != p.target
                    or any(a[1] != b[0] for a, b in pairwise(pairs))
                ):
                    raise ValueError("incompatible path endpoint roles")
        try:
            tuple(TopologicalSorter(dependencies).static_order())
        except CycleError as exc:
            raise ValueError("cyclic predicate dependency") from exc

        bound = set()
        # Check actual *physical* orientations, including overlapping template
        # sets under different role names. A row may have only one meaning.
        selectors: dict[tuple, list[tuple]] = {}
        for rule in self.rules:
            if rule.predicate not in predicates:
                raise ValueError("unknown native predicate")
            bound.add(rule.predicate)
            p = predicates[rule.predicate]
            parent, child = roles[p.source], roles[p.target]
            if rule.direction == "child_to_parent":
                parent, child = child, parent
            key = (rule.relationship_type, rule.version, rule.writer_contract)
            choices = selectors.setdefault(key, [])
            if any(parent & a and child & b for a, b in choices):
                raise ValueError("duplicate or ambiguous native binding")
            choices.append((parent, child))
        if any(not deps and name not in bound for name, deps in dependencies.items()):
            raise ValueError("predicate has no native or derived support")
        return self


def describe(registry: SemanticRegistry) -> dict:
    """Describe exactly the version the owning service has installed."""
    return {
        "contract": "tapdb.semantics:v1",
        "scope": "owner_local_visible",
        **registry.model_dump(mode="json"),
    }
