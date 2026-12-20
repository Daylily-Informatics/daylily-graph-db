"""Compile a predicate to a finite state walk over exact native bindings.

An intermediate object can satisfy different positions of a path. Convergence
is safe at (object, position), never at the object alone. Transitivity adds a
loop solely to the declared predicate, not to its neighbors in a composite.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import count

from .rules import Direction, NativeRule, Role, SemanticRegistry


@dataclass(frozen=True)
class Step:
    rule: NativeRule
    source: Role
    target: Role
    direction: Direction


@dataclass(frozen=True)
class Position:
    steps: tuple[tuple[Step, int], ...]
    accepts: bool


def compile_predicate(registry: SemanticRegistry, name: str) -> dict[int, Position]:
    bindings = registry.bindings()
    if name not in bindings:
        raise ValueError("unknown predicate")
    roles = {role.name: role for role in registry.roles}
    narrower = defaultdict(list)
    native = defaultdict(list)
    for p in registry.predicates:
        for broad in p.broader:
            narrower[broad].append(p.name)
    for rule in registry.rules:
        native[rule.predicate].append(rule)

    # 0 is the start, 1 the accepting state. Empty transitions let alternative
    # paths share a continuation without allowing a sibling into a local loop.
    numbers = count(2)
    empty = defaultdict(list)
    moves = defaultdict(list)

    def emit(key: str, reverse: bool, start: int, end: int) -> None:
        predicate, inverse = bindings[key]
        reverse ^= inverse
        if predicate.transitive:
            entry, exit_state = next(numbers), next(numbers)
            empty[start].append(entry)
            empty[exit_state].extend((entry, end))
            start, end = entry, exit_state

        for rule in native[predicate.name]:
            source, target = roles[predicate.source], roles[predicate.target]
            direction = rule.direction
            if reverse:
                source, target = target, source
                direction = (
                    "child_to_parent"
                    if direction == "parent_to_child"
                    else "parent_to_child"
                )
            moves[start].append((Step(rule, source, target, direction), end))
        for child in narrower[predicate.name]:
            emit(child, reverse, start, end)
        for path in predicate.paths:
            current = start
            for index, part in enumerate(reversed(path) if reverse else path):
                dest = end if index == len(path) - 1 else next(numbers)
                emit(part, reverse, current, dest)
                current = dest

    emit(name, False, 0, 1)
    program = {}
    for state in range(next(numbers)):
        reachable = set()
        pending = [state]
        while pending:
            item = pending.pop()
            if item not in reachable:
                reachable.add(item)
                pending.extend(empty[item])
        steps = dict.fromkeys(move for src in sorted(reachable) for move in moves[src])
        program[state] = Position(tuple(steps), 1 in reachable)
    return program
