"""Service-defined rules and scoped proof queries over native TapDB lineage."""

from .query import (
    ExplainQuery,
    SemanticIncompleteError,
    SemanticQuery,
    SemanticVisibility,
    explain,
    related,
)
from .rules import NativeRule, Predicate, Role, SemanticRegistry, describe

__all__ = [
    "ExplainQuery",
    "NativeRule",
    "Predicate",
    "Role",
    "SemanticIncompleteError",
    "SemanticQuery",
    "SemanticRegistry",
    "SemanticVisibility",
    "describe",
    "explain",
    "related",
]
