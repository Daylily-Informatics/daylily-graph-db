"""Explicit contract and exact key tests for the TapDB EUID facade."""

from __future__ import annotations

import pytest

from daylily_tapdb.euid import (
    AUDIT_LOG_PREFIX,
    GENERIC_INSTANCE_LINEAGE_PREFIX,
    GENERIC_TEMPLATE_PREFIX,
    SYSTEM_MESSAGE_PREFIX,
    SYSTEM_USER_PREFIX,
    EUIDConfig,
    binding_spec_version,
    format_euid,
    normalize_domain_code,
    normalize_prefix,
    parse_euid,
    resolve_runtime_domain_code,
    resolve_runtime_owner_repo_name,
    validate_euid,
)


def test_core_prefix_catalog_matches_reserved_tapdb_prefixes():
    config = EUIDConfig()

    assert config.CORE_PREFIXES["generic_template"] == GENERIC_TEMPLATE_PREFIX
    assert config.CORE_PREFIXES["generic_instance_lineage"] == (
        GENERIC_INSTANCE_LINEAGE_PREFIX
    )
    assert config.CORE_PREFIXES["audit_log"] == AUDIT_LOG_PREFIX
    assert config.CORE_PREFIXES["system_user_instance"] == SYSTEM_USER_PREFIX
    assert config.CORE_PREFIXES["system_message_instance"] == SYSTEM_MESSAGE_PREFIX


def test_prefix_catalog_is_read_only():
    config = EUIDConfig()

    with pytest.raises(TypeError):
        config.CORE_PREFIXES["foo"] = "BAR"  # type: ignore[index]


def test_discriminator_lookup_uses_reserved_prefixes():
    config = EUIDConfig()

    assert config.get_discriminator_for_prefix("TPX") == "generic_template"
    assert config.get_discriminator_for_prefix("SYS") == "system_user_instance"
    assert config.get_discriminator_for_prefix("AGX") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("z", "Z"),
        ("tapd", "TAPD"),
        ("a1", "A1"),
        ("agx", "AGX"),
    ],
)
def test_normalizers_accept_crockford_tokens(raw: str, expected: str):
    assert normalize_domain_code(raw) == expected
    assert normalize_prefix(raw) == expected


@pytest.mark.parametrize("raw", ["", "IL", "A-1", "ABCDE", "AIO"])
def test_prefix_normalizer_rejects_invalid_values(raw: str):
    if raw == "":
        assert normalize_prefix(raw) is None
        return
    with pytest.raises(ValueError):
        normalize_prefix(raw)


def test_prefix_inventory_supports_new_app_letters_independent_of_domain():
    assert normalize_prefix("L") == "L"
    with pytest.raises(ValueError):
        normalize_domain_code("L")


@pytest.mark.parametrize("value", [True, 0, -1, 1 << 63])
def test_format_requires_an_allocated_positive_bigint(value):
    with pytest.raises(ValueError, match="RANGE"):
        format_euid(spec_version="2.0.0", site="L", app="A", x=value)


def test_historical_declaration_is_reserved_for_native_bindings():
    assert binding_spec_version(None) == "1.0.1"
    assert binding_spec_version("2.0.0") == "2.0.0"
    with pytest.raises(ValueError, match="VERSION"):
        parse_euid(" malformed ", spec_version=None)
    with pytest.raises(ValueError, match="VERSION"):
        format_euid(site="bad", app="bad", x=0, spec_version="2.0.2")


@pytest.mark.parametrize("version", ["1.0.1", "2.0.0"])
def test_exact_keys_reject_whitespace_and_lowercase(version):
    with pytest.raises(ValueError, match="CHARACTER"):
        parse_euid(" padded ", spec_version=version)
    assert not validate_euid("lowercase", spec_version=version)


def test_resolve_runtime_domain_code_requires_env():
    with pytest.raises(ValueError, match="MERIDIAN_DOMAIN_CODE is required"):
        resolve_runtime_domain_code({})


def test_resolve_runtime_domain_code_normalizes_env():
    assert resolve_runtime_domain_code({"MERIDIAN_DOMAIN_CODE": "z"}) == "Z"


def test_resolve_runtime_owner_repo_name_requires_env():
    with pytest.raises(ValueError, match="TAPDB_OWNER_REPO is required"):
        resolve_runtime_owner_repo_name({})


def test_resolve_runtime_owner_repo_name_normalizes_env():
    assert (
        resolve_runtime_owner_repo_name({"TAPDB_OWNER_REPO": " example-atlas "})
        == "example-atlas"
    )
