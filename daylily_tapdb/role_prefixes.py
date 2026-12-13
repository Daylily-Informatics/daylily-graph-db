"""Prospective EUID allocations for an issuer's native objects."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from daylily_tapdb.euid import normalize_prefix

_NAME = re.compile(r"[A-Za-z0-9_-]+")


def _prefix(value: Any) -> str:
    if not isinstance(value, str) or not value or normalize_prefix(value) != value:
        raise ValueError("Role allocations require exact Meridian prefix tokens")
    return value


@dataclass(frozen=True)
class RolePrefixes:
    generic: str
    template: str
    lineage: str
    instances: dict[str, Any]

    @classmethod
    def from_mapping(cls, value: Any) -> RolePrefixes:
        if not isinstance(value, dict) or set(value) != {
            "generic",
            "template",
            "lineage",
            "instances",
        }:
            raise ValueError(
                "role_prefixes requires generic, template, lineage and instances"
            )
        generic, template, lineage = (
            _prefix(value[k]) for k in ("generic", "template", "lineage")
        )
        if len({generic, template, lineage}) != 3:
            raise ValueError(
                "The generic, template and lineage allocations must be distinct"
            )
        rules = value["instances"]
        if not isinstance(rules, dict):
            raise ValueError(
                "Instance allocations must be keyed by native template coordinates"
            )
        for coordinate, rule in rules.items():
            if not isinstance(coordinate, str):
                raise ValueError(
                    "An instance allocation requires a template coordinate"
                )
            parts = coordinate.split("/")
            if not 1 <= len(parts) <= 3 or not all(
                _NAME.fullmatch(part) for part in parts
            ):
                raise ValueError(
                    f"Invalid instance allocation coordinate {coordinate!r}"
                )
            if isinstance(rule, str):
                targets = [_prefix(rule)]
            else:
                if (
                    not isinstance(rule, dict)
                    or set(rule) != {"property", "values"}
                    or not isinstance(rule["property"], str)
                    or not _NAME.fullmatch(rule["property"])
                    or not isinstance(rule["values"], dict)
                    or not rule["values"]
                ):
                    raise ValueError(f"Invalid property selection for {coordinate!r}")
                if not all(
                    isinstance(k, str) and _NAME.fullmatch(k) for k in rule["values"]
                ):
                    raise ValueError(f"Invalid property value for {coordinate!r}")
                targets = [_prefix(token) for token in rule["values"].values()]
            if template in targets or lineage in targets:
                raise ValueError(
                    "Instance allocations cannot use a template or lineage prefix"
                )
        return cls(generic, template, lineage, deepcopy(rules))

    def to_dict(self) -> dict[str, Any]:
        return {
            "generic": self.generic,
            "template": self.template,
            "lineage": self.lineage,
            "instances": deepcopy(self.instances),
        }

    def prefixes(self) -> set[str]:
        tokens = {self.generic, self.template, self.lineage}
        for rule in self.instances.values():
            if isinstance(rule, str):
                tokens.add(rule)
            else:
                tokens.update(rule["values"].values())
        return tokens

    def identity_prefix(self, entity: str) -> str:
        if entity == "generic_template":
            return self.template
        if entity == "generic_instance_lineage":
            return self.lineage
        return self.generic
