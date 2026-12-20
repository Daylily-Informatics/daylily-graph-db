from __future__ import annotations

import json
from pathlib import Path

import pytest

from daylily_tapdb.issuance import IssuanceProfile

CANONICAL = IssuanceProfile(1, "canonical")


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _fixture_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "daylily_tapdb" / "etc"


def test_core_bundle_only_seeds_operational_templates():
    from daylily_tapdb.templates.loader import (
        find_tapdb_core_config_dir,
        load_template_configs,
    )

    core_dir = find_tapdb_core_config_dir()
    templates = load_template_configs(core_dir)
    codes = {
        f"{template['category']}/{template['type']}/{template['subtype']}/{template['version']}"
        for template in templates
    }

    assert codes == {
        "actor/user/system/1.0",
        "evidence/repair/scope_assignment/1.0",
        "governance/correction_receipt/generic/1.0",
        "query/saved/generic/1.0",
        "integration/source/postgresql/1.0",
        "integration/source/sqlite/1.0",
        "integration/source/mongodb/1.0",
        "integration/source/csv/1.0",
        "integration/source/tsv/1.0",
        "integration/source/json/1.0",
        "integration/source/html/1.0",
        "integration/import/record/1.0",
        "integration/import/receipt/1.0",
        "reference/annotation/generic/1.0",
        "reference/external_identifier/tapdb_object/3.0",
        "view/dag/generic/1.0",
        "evidence/repair/record/1.0",
        "governance/position/scheme/1.0",
        "governance/relationship/constraint/1.0",
        "governance/terminology/set/1.0",
        "governance/validator/definition/1.0",
        "message/webhook/event/1.0",
        "reference/external_identifier/opaque/1.0",
        "reference/external_identifier/tapdb_object/2.0",
        "set/generic/generic/1.0",
    }


def test_core_bundle_taxonomy_is_decoupled_from_instance_prefixes():
    from daylily_tapdb.euid import EUIDConfig
    from daylily_tapdb.templates.loader import (
        find_tapdb_core_config_dir,
        load_template_configs,
    )

    core_dir = find_tapdb_core_config_dir()
    templates = load_template_configs(core_dir)
    reserved_prefixes = set(EUIDConfig().get_all_prefixes().values())

    offenders = [
        (
            f"{template['category']}/{template['type']}/"
            f"{template['subtype']}/{template['version']}",
            template["instance_prefix"],
        )
        for template in templates
        if template["category"] in reserved_prefixes
        or template["category"] == template["instance_prefix"]
    ]

    assert offenders == []


def test_core_bundle_includes_substrate_generic_set_template():
    from daylily_tapdb.templates.loader import (
        find_tapdb_core_config_dir,
        load_template_configs,
    )

    templates = load_template_configs(find_tapdb_core_config_dir())
    rows = [
        template
        for template in templates
        if (
            template["category"],
            template["type"],
            template["subtype"],
            template["version"],
        )
        == ("set", "generic", "generic", "1.0")
    ]

    assert len(rows) == 1
    row = rows[0]
    assert row["instance_prefix"] == "GSE"
    assert row["instance_polymorphic_identity"] == "generic_instance"
    assert "workflow" not in json.dumps(row["json_addl"]).lower()


def test_packaged_registry_fixtures_match_core_prefix_ownership():
    from daylily_tapdb.euid import EUIDConfig

    fixture_dir = _fixture_dir()
    domain_registry = json.loads(
        (fixture_dir / "domain_code_registry.json").read_text(encoding="utf-8")
    )
    prefix_registry = json.loads(
        (fixture_dir / "prefix_ownership_registry.json").read_text(encoding="utf-8")
    )

    assert set(domain_registry["domains"]) == {"Z"}
    assert set(prefix_registry["ownership"]) == {"Z"}
    owned_prefixes = {
        prefix
        for prefix, claim in prefix_registry["ownership"]["Z"].items()
        if claim.get("issuer_app_code") == "daylily-tapdb"
    }
    core_prefixes = set(EUIDConfig().get_all_prefixes().values())
    example_prefixes = {"ACT", "PAT", "WEN"}

    assert core_prefixes <= owned_prefixes
    assert example_prefixes <= owned_prefixes
    assert owned_prefixes == core_prefixes | example_prefixes


def test_prepare_seed_templates_materializes_default_validator_ref(tmp_path: Path):
    from daylily_tapdb.templates.loader import _prepare_seed_templates

    prepared = _prepare_seed_templates(
        [
            {
                "name": "Plate",
                "polymorphic_discriminator": "generic_template",
                "category": "container",
                "type": "plate",
                "subtype": "96well-generic",
                "version": "1.0",
                "instance_prefix": "PAT",
            }
        ],
        issuance_profile=CANONICAL,
        core_config_dir=tmp_path / "core",
    )

    assert prepared[0]["validator_ref"] == "UNIVERSAL_PASS@1"


def test_prepare_seed_templates_rejects_gx_placeholder():
    from daylily_tapdb.templates.loader import _prepare_seed_templates

    with pytest.raises(ValueError, match="reserved prefixes"):
        _prepare_seed_templates(
            [
                {
                    "_source_file": "/tmp/core/actor/actor.json",
                    "name": "Bad Template",
                    "polymorphic_discriminator": "actor_template",
                    "category": "generic",
                    "type": "actor",
                    "subtype": "system_user",
                    "version": "1.0",
                    "instance_prefix": "GX",
                }
            ],
            issuance_profile=CANONICAL,
            core_config_dir=Path("/tmp/core"),
        )


def test_validate_seed_ownership_requires_registered_domain_and_claim(tmp_path):
    from daylily_tapdb.templates.loader import _validate_seed_ownership

    templates = [
        {
            "name": "System User Actor",
            "polymorphic_discriminator": "actor_template",
            "category": "actor",
            "type": "user",
            "subtype": "system",
            "version": "1.0",
            "instance_prefix": "SYS",
        }
    ]

    domain_registry = tmp_path / "domain_code_registry.json"
    prefix_registry = tmp_path / "prefix_ownership_registry.json"

    _write_json(
        domain_registry,
        {
            "version": "0.4.0",
            "domains": {},
        },
    )
    _write_json(
        prefix_registry,
        {
            "version": "0.4.0",
            "ownership": {
                "T": {
                    "SYS": {"issuer_app_code": "daylily-tapdb"},
                }
            },
        },
    )

    with pytest.raises(ValueError, match="Domain 'T' is not registered"):
        _validate_seed_ownership(
            templates,
            domain_code="T",
            owner_repo_name="daylily-tapdb",
            issuance_profile=CANONICAL,
            core_config_dir=tmp_path / "core",
            domain_registry_path=domain_registry,
            prefix_registry_path=prefix_registry,
        )

    _write_json(
        domain_registry,
        {
            "version": "0.4.0",
            "domains": {
                "T": {"label": "localhost"},
            },
        },
    )
    _write_json(
        prefix_registry,
        {
            "version": "0.4.0",
            "ownership": {
                "T": {},
            },
        },
    )

    with pytest.raises(ValueError, match="is not registered for domain"):
        _validate_seed_ownership(
            templates,
            domain_code="T",
            owner_repo_name="daylily-tapdb",
            issuance_profile=CANONICAL,
            core_config_dir=tmp_path / "core",
            domain_registry_path=domain_registry,
            prefix_registry_path=prefix_registry,
        )

    _write_json(
        prefix_registry,
        {
            "version": "0.4.0",
            "ownership": {
                "T": {
                    "TPX": {"issuer_app_code": "daylily-tapdb"},
                    "SYS": {"issuer_app_code": "other-repo"},
                }
            },
        },
    )

    with pytest.raises(ValueError, match="claimed by 'other-repo'"):
        _validate_seed_ownership(
            templates,
            domain_code="T",
            owner_repo_name="daylily-tapdb",
            issuance_profile=CANONICAL,
            core_config_dir=tmp_path / "core",
            domain_registry_path=domain_registry,
            prefix_registry_path=prefix_registry,
        )


def test_validate_seed_ownership_accepts_packaged_combined_registry():
    from daylily_tapdb.templates.loader import (
        _validate_seed_ownership,
        load_template_configs,
    )

    fixture_dir = _fixture_dir()
    templates = load_template_configs(
        Path(__file__).resolve().parents[1] / "daylily_tapdb" / "core_config"
    )

    _validate_seed_ownership(
        templates,
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile=CANONICAL,
        core_config_dir=(
            Path(__file__).resolve().parents[1] / "daylily_tapdb" / "core_config"
        ),
        domain_registry_path=fixture_dir / "domain_code_registry.json",
        prefix_registry_path=fixture_dir / "prefix_ownership_registry.json",
    )
