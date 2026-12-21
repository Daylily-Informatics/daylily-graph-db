"""A declaration must resolve unambiguously against its owner's registry."""

import pytest
from pydantic import ValidationError

from daylily_tapdb.semantics import Role
from tests.test_semantic_queries import _EVENT, _predicate, _registry, _rule


@pytest.mark.parametrize(
    ("name", "templates", "reason"),
    [
        ("record ", (_EVENT,), "exact unpadded text"),
        ("record", (_EVENT, _EVENT), "duplicate role template"),
        (
            "remote",
            ("reference/external_identifier/unknown/1.0/",),
            "unsupported external reference",
        ),
    ],
)
def test_role_identity_must_be_exact(name, templates, reason):
    with pytest.raises(ValidationError, match=reason):
        Role(name=name, templates=templates)


@pytest.mark.parametrize(
    ("declaration", "reason"),
    [
        ({"target": "missing"}, "unknown endpoint role"),
        ({"target": "run", "transitive": True}, "transitivity requires identical"),
        ({"broader": ("source", "source")}, "duplicate path or broader"),
        ({"broader": ("missing",)}, "unknown broader predicate"),
        ({"broader": ("member",)}, "broader predicate excludes narrower endpoints"),
        ({"paths": (("placed", "missing"),)}, "unknown path predicate"),
        ({}, "predicate has no native or derived support"),
    ],
)
def test_invalid_extra_predicate_rejects_entire_registry(declaration, reason):
    registry = _registry()
    extra = _predicate("extra", **declaration)
    with pytest.raises(ValidationError, match=reason):
        _registry(predicates=(*registry.predicates, extra))


def test_generated_inverse_does_not_authorize_a_native_writer():
    registry = _registry()
    assert registry.bindings()["has_member"][1] is True
    with pytest.raises(ValidationError, match="unknown native predicate"):
        _registry(rules=(*registry.rules, _rule("has_member", "contains")))
