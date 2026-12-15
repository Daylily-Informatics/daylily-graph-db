"""Historical core roles require the fenced native rows, including their issuer."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from daylily_tapdb.backup import service, verify
from daylily_tapdb.backup.source_contract import SOURCE_CONTRACT_VERSION
from daylily_tapdb.identity_inventory import (
    INVENTORY_VERSION,
    _TableRowEvidence,
    content_hash,
)
from daylily_tapdb.templates.loader import (
    find_tapdb_core_config_dir,
    load_template_configs,
)
from daylily_tapdb.validation.governance import normalize_validator_ref

_ROLES = {
    "ADT": "audit_log",
    "EDG": "generic_instance_lineage",
    "TPX": "generic_template",
    "XRF": "generic_instance",
}
_COORDINATES = {
    "category": "reference",
    "type": "external_identifier",
    "subtype": "opaque",
    "version": "1.0",
}


def _opaque_template():
    template = next(
        item
        for item in load_template_configs(find_tapdb_core_config_dir())
        if all(item[key] == value for key, value in _COORDINATES.items())
    )
    return {
        **_COORDINATES,
        "name": template["name"],
        "polymorphic_discriminator": template["polymorphic_discriminator"],
        "instance_prefix": template["instance_prefix"],
        "instance_polymorphic_identity": (
            template.get("instance_polymorphic_identity") or None
        ),
        "json_addl": template["json_addl"],
        "validator_ref": normalize_validator_ref(template.get("validator_ref")),
        "json_addl_schema": template.get("json_addl_schema"),
        "is_singleton": template.get("is_singleton", False),
    }


@pytest.fixture
def handoff(tmp_path):
    domain = tmp_path / "domain.json"
    domain.write_text(json.dumps({"domains": {"Z": {"name": "local"}}}))
    owners = {prefix: {"issuer_app_code": "daylily-tapdb"} for prefix in _ROLES}
    owners.update(
        {
            prefix: {"issuer_app_code": "lab-owner"}
            for prefix in ("AG", "AT", "AE", "AS")
        }
    )
    registry = tmp_path / "prefix.json"
    registry.write_text(json.dumps({"version": "0.4.0", "ownership": {"Z": owners}}))

    scope = {"domain_code": "Z", "owner_repo_name": "lab-owner", "schema_name": "lab"}
    identity = {**scope, "client_id": "lab", "database_name": "lab-day"}
    source = {
        **identity,
        "domain_registry_path": str(domain),
        "prefix_ownership_registry_path": str(registry),
        "governance_authorization": {"deployment_environment": "development"},
        "issuance_profile": {
            "version": 1,
            "mode": "canonical",
            "role_prefixes": {
                "generic": "AG",
                "lineage": "AE",
                "template": "AT",
                "instances": {"sample": "AS"},
            },
        },
    }
    samples = {}
    rows = {}
    for uid, (prefix, table) in enumerate(_ROLES.items(), start=1):
        # Opaque fixture labels exercise the inventory join without minting IDs.
        fields = {
            "euid": f"fixture {table}",
            "euid_seq": 1,
            "euid_prefix": prefix,
            "euid_site": None,
            "euid_registry_revision": None,
        }
        samples[prefix] = {**fields, "table": table, "euid_spec_version": "1.0.1"}
        rows[prefix] = {
            **fields,
            "uid": uid,
            "domain_code": scope["domain_code"],
            "issuer_app_code": scope["owner_repo_name"],
            "euid_spec_version": None,
        }
    rows["TPX"].update(_opaque_template())
    rows["XRF"].update(
        **_COORDINATES,
        template_uid=rows["TPX"]["uid"],
        polymorphic_discriminator="generic_instance",
    )
    return SimpleNamespace(
        cfg=deepcopy(source),
        source=source,
        manifest=SimpleNamespace(
            target_identity=identity,
            governance=service._governance_block(source),
            representative_objects=list(samples.values()),
        ),
        samples=samples,
        rows=rows,
        scope=scope,
    )


def _contract(handoff):
    tables = {}
    for prefix, row in handoff.rows.items():
        tables[_ROLES[prefix]] = {
            "primary_key": ["uid"],
            "rows": {
                content_hash([row["uid"]]): _TableRowEvidence().encode(
                    row, decimal_tokens=False
                )
            },
        }
    return {
        "schema_version": SOURCE_CONTRACT_VERSION,
        "identity_inventory": {
            "schema_version": INVENTORY_VERSION,
            "target": handoff.scope,
            "tables": tables,
        },
    }


def _check(handoff, contract):
    return verify._check_prefix_claimability(
        handoff.cfg,
        handoff.manifest,
        relocation_config=handoff.source,
        source_contract=contract,
    )


def test_retains_historical_native_roles_with_current_application_allocators(handoff):
    result = _check(handoff, _contract(handoff))
    assert result.id == "governance.prefixes"
    assert result.status == "pass", result.detail
    assert result.data["retained_core"] == _ROLES
    assert result.data["unclaimable"] == {}


@pytest.mark.parametrize("evidence", ["ordinary", "config", "contract", "digest"])
def test_incomplete_or_ordinary_restore_cannot_claim_historical_prefixes(
    handoff, evidence
):
    kwargs = {}
    if evidence in ("config", "digest"):
        kwargs["relocation_config"] = handoff.source
    if evidence == "contract":
        kwargs["source_contract"] = _contract(handoff)
    if evidence == "digest":
        kwargs["source_contract"] = {
            "schema_version": SOURCE_CONTRACT_VERSION,
            "identity_inventory_sha256": content_hash(
                _contract(handoff)["identity_inventory"]
            ),
        }
    result = verify._check_prefix_claimability(handoff.cfg, handoff.manifest, **kwargs)
    assert result.failed
    assert set(result.data["unclaimable"]) == set(_ROLES)


def test_missing_prefix_registry_blocks_relocation_and_warns_on_ordinary_v1(handoff):
    del handoff.cfg["prefix_ownership_registry_path"]
    result = _check(handoff, _contract(handoff))
    assert result.failed and set(result.data["unclaimable"]) == set(_ROLES)
    ordinary = verify._check_prefix_claimability(handoff.cfg, handoff.manifest)
    assert ordinary.status == "warn"


@pytest.mark.parametrize(
    "change",
    ["owner", "issuer", "domain", "schema", "profile", "manifest", "table", "sample"],
)
def test_retention_requires_same_scope_profile_and_native_sample(handoff, change):
    if change == "owner":
        handoff.scope["owner_repo_name"] = "other-owner"
    elif change == "issuer":
        handoff.rows["EDG"]["issuer_app_code"] = "daylily-tapdb"
    elif change == "domain":
        handoff.rows["EDG"]["domain_code"] = "T"
    elif change == "schema":
        handoff.source["schema_name"] = "another_schema"
    elif change == "profile":
        handoff.source["issuance_profile"]["role_prefixes"]["lineage"] = "AX"
    elif change == "manifest":
        handoff.manifest.target_identity["database_name"] = "other-database"
    elif change == "table":
        handoff.samples["EDG"]["table"] = "audit_log"
    elif change == "sample":
        handoff.samples["EDG"]["euid_seq"] += 1
    result = _check(handoff, _contract(handoff))
    assert result.failed and "EDG" in result.data["unclaimable"]


def test_unsampled_use_of_a_shared_prefix_must_match_its_native_role(handoff):
    contract = _contract(handoff)
    tables = contract["identity_inventory"]["tables"]
    foreign = dict(handoff.rows["ADT"], uid=99, euid="another fixture", euid_seq=2)
    tables["generic_instance_lineage"]["rows"][content_hash([foreign["uid"]])] = (
        _TableRowEvidence().encode(foreign, decimal_tokens=False)
    )
    result = _check(handoff, contract)
    assert result.failed and "ADT" in result.data["unclaimable"]


def test_matching_application_coordinates_cannot_create_a_core_role(handoff):
    for prefix in ("TPX", "XRF"):
        handoff.rows[prefix]["type"] = "application_identifier"
    result = _check(handoff, _contract(handoff))
    assert result.failed and "XRF" in result.data["unclaimable"]


@pytest.mark.parametrize(
    ("prefix", "field", "value"),
    [
        ("XRF", "template_uid", 99),
        ("XRF", "subtype", "application"),
        ("TPX", "instance_prefix", "AS"),
        ("TPX", "polymorphic_discriminator", "application_template"),
        ("TPX", "json_addl", {"application": True}),
        ("TPX", "issuer_app_code", "other-owner"),
    ],
)
def test_reference_needs_the_bound_immutable_core_template(
    handoff, prefix, field, value
):
    handoff.rows[prefix][field] = value
    result = _check(handoff, _contract(handoff))
    assert result.failed and "XRF" in result.data["unclaimable"]
