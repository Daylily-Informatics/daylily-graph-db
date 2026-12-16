"""Historical core roles require the fenced native rows, including their issuer."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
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
_TABLES = {**_ROLES, "GVR": "generic_instance", "SYS": "generic_instance"}
_COORDINATES = {
    "category": "reference",
    "type": "external_identifier",
    "subtype": "opaque",
    "version": "1.0",
}


def _packaged_template(coordinates):
    template = next(
        item
        for item in load_template_configs(find_tapdb_core_config_dir())
        if all(item[key] == value for key, value in coordinates.items())
    )
    return {
        **coordinates,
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
    owners = {prefix: {"issuer_app_code": "daylily-tapdb"} for prefix in _TABLES}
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
    rows["TPX"].update(_packaged_template(_COORDINATES))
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
        tables[_TABLES[prefix]] = {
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


@pytest.fixture
def application_reference(handoff):
    # The original application template is absent from the shared samples.
    # 7eccfe1 changed only its version. Preserve the original evidence.
    current = {**_COORDINATES, "subtype": "tapdb_object", "version": "2.0"}
    parent = handoff.rows["TPX"]
    parent.update(_packaged_template(current))
    parent.update(euid_prefix="AT", version="1.0", tenant_id=None)
    handoff.rows["XRF"].update(subtype="tapdb_object", version="1.0")
    handoff.manifest.representative_objects = [handoff.samples["XRF"]]
    return handoff


def test_application_reference_keeps_original_archived_binding(application_reference):
    case = application_reference
    result = _check(case, _contract(case))
    assert result.status == "pass", result.data
    assert result.data["retained_core"] == {"XRF": "generic_instance"}
    assert case.rows["TPX"]["version"] == "1.0"


@pytest.mark.parametrize(
    ("key", "field", "value"),
    [
        ("TPX", "euid_prefix", "TPX"),
        ("TPX", "issuer_app_code", "daylily-tapdb"),
        ("TPX", "tenant_id", "00000000-0000-4000-8000-000000000001"),
        ("TPX", "name", "Other definition"),
        ("TPX", "json_addl", {"changed": True}),
        ("TPX", "json_addl_schema", {}),
        ("TPX", "version", "0.9"),
        ("TPX", "instance_prefix", "AS"),
        ("XRF", "polymorphic_discriminator", "actor_instance"),
        ("XRF", "template_uid", 9876),
        ("XRF", "version", "2.0"),
    ],
)
def test_reject_wrong_application_reference(application_reference, key, field, value):
    case = application_reference
    case.rows[key][field] = value
    assert _check(case, _contract(case)).failed


def test_original_reference_checks_each_child(application_reference):
    case = application_reference
    contract = _contract(case)
    instances = contract["identity_inventory"]["tables"]["generic_instance"]["rows"]
    changed = {
        **case.rows["XRF"],
        "uid": 109,
        "euid": "unrelated reference fixture",
        "euid_seq": 2,
        "polymorphic_discriminator": "actor_instance",
    }
    instances[content_hash([109])] = _TableRowEvidence().encode(
        changed, decimal_tokens=False
    )
    assert _check(case, contract).failed


@pytest.fixture
def core_history(handoff):
    coordinates = {
        "category": "governance",
        "type": "validator",
        "subtype": "definition",
        "version": "1.0",
    }
    rows = handoff.rows
    rows["TPX"].update(_packaged_template(coordinates))
    rows["GVR"] = rows.pop("XRF")
    rows["GVR"].update(**coordinates, euid_prefix="GVR")
    handoff.samples["XRF"]["euid_prefix"] = "GVR"
    for prefix in ("TPX", "GVR", "ADT"):
        rows[prefix].update(issuer_app_code="daylily-tapdb", tenant_id=None)
    rows["ADT"].update(
        rel_table_name="generic_instance",
        rel_table_uid_fk=rows["GVR"]["uid"],
        rel_table_euid_fk=rows["GVR"]["euid"],
    )
    return handoff


def test_core_governance_audit_and_application_lineage_can_coexist(core_history):
    result = _check(core_history, _contract(core_history))
    assert result.status == "pass", result.data
    assert result.data["retained_core"] == {
        "TPX": "generic_template",
        "GVR": "generic_instance",
        "EDG": "generic_instance_lineage",
        "ADT": "audit_log",
    }


@pytest.mark.parametrize(
    ("prefix", "changes"),
    [
        ("TPX", {"issuer_app_code": "other-owner"}),
        ("TPX", {"json_addl": {"changed": True}}),
        ("TPX", {"tenant_id": "tenant"}),
        ("TPX", {"instance_prefix": "XRF"}),
        ("GVR", {"template_uid": 999}),
        ("GVR", {"type": "position", "subtype": "scheme"}),
        ("GVR", {"category": "application"}),
        ("GVR", {"polymorphic_discriminator": "other"}),
        ("GVR", {"issuer_app_code": "lab-owner"}),
        ("GVR", {"euid_site": "site"}),
        ("GVR", {"euid_registry_revision": "revision"}),
        ("ADT", {"euid_spec_version": "1.0.1"}),
        ("ADT", {"domain_code": "T"}),
        ("ADT", {"tenant_id": "tenant"}),
        ("ADT", {"rel_table_name": "generic_instance_lineage"}),
        ("ADT", {"rel_table_uid_fk": 999}),
        ("ADT", {"rel_table_euid_fk": "unrelated fixture"}),
        ("EDG", {"issuer_app_code": "daylily-tapdb", "tenant_id": None}),
    ],
)
def test_core_history_rejects_mixed_or_unproven_bindings(core_history, prefix, changes):
    core_history.rows[prefix].update(changes)
    assert _check(core_history, _contract(core_history)).failed


@pytest.fixture
def unsampled_template(core_history):
    core_history.manifest.representative_objects.remove(core_history.samples["TPX"])
    return core_history


@pytest.mark.parametrize("direct", [True, False])
def test_resolve_unsampled_core_template_without_claiming_it(
    unsampled_template, direct
):
    history = unsampled_template
    if direct:
        template = history.rows["TPX"]
        history.rows["ADT"].update(
            rel_table_name="generic_template",
            rel_table_uid_fk=template["uid"],
            rel_table_euid_fk=template["euid"],
        )
    result = _check(history, _contract(history))
    assert result.status == "pass", result.data
    assert set(result.data["retained_core"]) == {"ADT", "GVR", "EDG"}
    assert "TPX" not in result.data["prefixes"]


def test_only_audit_sample_can_resolve_the_template_it_names(unsampled_template):
    history = unsampled_template
    history.manifest.representative_objects = [history.samples["ADT"]]
    template = history.rows["TPX"]
    history.rows["ADT"].update(
        rel_table_name="generic_template",
        rel_table_uid_fk=template["uid"],
        rel_table_euid_fk=template["euid"],
    )
    result = _check(history, _contract(history))
    assert result.status == "pass", result.data
    assert result.data["retained_core"] == {"ADT": "audit_log"}


@pytest.mark.parametrize(
    "alteration", ["issuer", "tenant", "definition", "registry", "missing"]
)
def test_referenced_template_still_requires_original_proof(
    unsampled_template, alteration
):
    history = unsampled_template
    template = history.rows["TPX"]
    if alteration == "issuer":
        template["issuer_app_code"] = "other-owner"
    elif alteration == "tenant":
        template["tenant_id"] = "tenant"
    elif alteration == "definition":
        template["json_addl"] = {"changed": True}
    elif alteration == "registry":
        registry = Path(history.cfg["prefix_ownership_registry_path"])
        data = json.loads(registry.read_text(encoding="utf-8"))
        data["ownership"]["Z"]["TPX"]["issuer_app_code"] = "other-owner"
        registry.write_text(json.dumps(data), encoding="utf-8")
    else:
        del history.rows["TPX"]
    assert _check(history, _contract(history)).failed


def test_missing_audit_subject_names_the_rejected_table(core_history):
    core_history.rows["ADT"]["rel_table_uid_fk"] = 999
    result = _check(core_history, _contract(core_history))
    assert result.failed
    assert "ADT in audit_log" in result.data["unclaimable"]["ADT"]


@pytest.fixture(params=["GVR", "SYS"])
def audit_only(core_history, request):
    history = core_history
    history.manifest.representative_objects = [history.samples["ADT"]]
    if request.param == "SYS":
        actor = {
            "category": "actor",
            "type": "user",
            "subtype": "system",
            "version": "1.0",
        }
        history.rows["TPX"].update(_packaged_template(actor))
        history.rows["SYS"] = history.rows.pop("GVR")
        history.rows["SYS"].update(
            **actor, euid_prefix="SYS", polymorphic_discriminator="actor_instance"
        )
    return history, request.param


def test_unsampled_subject_resolves_without_new_prefix_claims(audit_only):
    history, _ = audit_only
    result = _check(history, _contract(history))
    assert result.status == "pass", result.data
    assert result.data["retained_core"] == {"ADT": "audit_log"}
    assert result.data["prefixes"] == ["ADT"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant_id", "foreign"),
        ("issuer_app_code", "other-owner"),
        ("domain_code", "T"),
        ("polymorphic_discriminator", "unrelated"),
        ("template_uid", 9876),
        ("euid", "other subject"),
        ("subtype", "other"),
        ("euid_spec_version", "1.0.1"),
    ],
)
def test_rejects_changed_unsampled_subject(audit_only, field, value):
    history, prefix = audit_only
    history.rows[prefix][field] = value
    assert _check(history, _contract(history)).failed


def test_audit_lookup_needs_the_original_subject_registry(audit_only):
    history, prefix = audit_only
    registry = Path(history.cfg["prefix_ownership_registry_path"])
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["ownership"]["Z"][prefix]["issuer_app_code"] = "other-owner"
    registry.write_text(json.dumps(data), encoding="utf-8")
    assert _check(history, _contract(history)).failed


def test_audit_lookup_needs_an_unchanged_template(audit_only):
    history, _ = audit_only
    history.rows["TPX"]["json_addl"] = {"changed": True}
    assert _check(history, _contract(history)).failed


@pytest.mark.parametrize(
    ("coordinates", "prefix", "discriminator", "name", "payload_digest"),
    [
        (
            ("SYS", "actor", "system_user", "1.0"),
            "SYS",
            "actor_template",
            "System User Actor",
            "1389d915b8696f549abf1dcba57e518da02b03fb295f173dd39c33cca18817d4",
        ),
        (
            ("MSG", "message", "webhook_event", "1.0"),
            "MSG",
            "generic_template",
            "Webhook Event Message",
            "be895edb52bbdee8ce28f5971cedf1dad264bfecde3b5a9b34dff1e6133d4b2d",
        ),
        (
            ("reference", "external_identifier", "tapdb_object", "1.0"),
            "XRF",
            "generic_template",
            "External Object Reference",
            "50067214ead85872b56361fe6d988f6f396ec2c259ca93ff70f5f3f38c37aa13",
        ),
    ],
)
def test_archived_core_template_requires_exact_definition_and_audit_subject(
    core_history, coordinates, prefix, discriminator, name, payload_digest
):
    rows = core_history.rows
    archived = {
        **rows["TPX"],
        **dict(zip(_COORDINATES, coordinates, strict=True)),
        "uid": 101,
        "euid": "archived template fixture",
        "euid_seq": 2,
        "instance_prefix": prefix,
        "polymorphic_discriminator": discriminator,
        "name": name,
        "instance_polymorphic_identity": None,
        "is_singleton": False,
        "json_addl_schema": None,
        "validator_ref": "UNIVERSAL_PASS@1",
    }
    rows["ADT"].update(
        rel_table_name="generic_template",
        rel_table_uid_fk=archived["uid"],
        rel_table_euid_fk=archived["euid"],
    )
    contract = _contract(core_history)
    templates = contract["identity_inventory"]["tables"]["generic_template"]["rows"]
    entry = _TableRowEvidence().encode(archived, decimal_tokens=False)
    # Historical inventories retain the payload digest, not the original JSON.
    entry["columns"]["json_addl"] = payload_digest
    templates[content_hash([archived["uid"]])] = entry
    result = _check(core_history, contract)
    assert result.status == "pass", result.data
    entry["columns"]["json_addl"] = content_hash({"changed": True})
    assert _check(core_history, contract).failed
