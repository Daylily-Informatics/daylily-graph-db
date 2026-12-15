"""Admit only the isolated Zebra simulation owner transition and its proof."""

from copy import deepcopy
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from daylily_tapdb.backup import verify
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.cli import backup
from daylily_tapdb.identity_inventory import _compare_inventories, seal_receipt
from tests.test_identity_inventory import snapshot
from tests.test_pg16_relocation import relocation_plan  # noqa: F401

PAIR = "simulation_owner:dayhoff"
DATABASE = "tapdb_simulation"
SCHEMA = "zebra_simulation"
ROLE = "simulation_owner"
POLICY = (
    "CREATE POLICY tapdb_operator_access ON zebra_simulation.audit_log "
    "TO simulation_owner USING (true) WITH CHECK (true);"
)


def _inventory(config):
    identity = snapshot()
    identity["target"] = verify.service.inventory_target(config)
    identity["schema_name"] = SCHEMA
    table = identity["tables"].pop("history")
    table.update(
        owner=ROLE,
        rls_enabled=True,
        rls_forced=True,
        policies=[
            {
                "name": "tapdb_operator_access",
                "command": "*",
                "permissive": True,
                "using": "true",
                "with_check": "true",
            }
        ],
    )
    identity["tables"]["audit_log"] = table
    return seal_receipt(identity)


@pytest.fixture
def simulation(request, tmp_path):
    plan = request.getfixturevalue("relocation_plan")
    inputs = plan.inputs
    scope = dict(
        client_id="zebra-day",
        owner_repo_name="zebra-day",
        database_name="zebra-day-simulation",
        domain_code="Z",
        schema_name=SCHEMA,
    )
    relay = tmp_path.resolve() / "private"
    relay.mkdir(mode=0o700)
    source = dict(
        scope,
        engine_type="local",
        host="localhost",
        port=5432,
        server_port=5432,
        database=DATABASE,
        user="simulation_runtime",
        operator_user=ROLE,
        config_path="/operator/tapdb-config.yaml",
    )
    inputs["relocation"] = verify.RelocationSource(
        source,
        dict(source, database="postgres", config_path="/operator/control.yaml"),
        local_socket_dir=relay,
        map_simulation_operator=PAIR,
    )
    for config in (inputs["cfg"], inputs["control_cfg"]):
        config.update(
            scope,
            user="simulation_runtime",
            operator_user="dayhoff",
            region="us-west-2",
            cluster_identifier="dayhoff-day-tapdb18",
        )
    plan.manifest.target_identity = scope
    plan.manifest.postgres.update(server_version_num=160016, server_version="16.16")
    contract = inputs["recovery_source"]["source_contract"]
    identity = _inventory(source)
    contract.update(
        identity_inventory=identity,
        sequence_inventory={"sequences": [{"owner": ROLE}]},
    )
    plan.manifest.source_contract = dict(
        contract, identity_inventory_sha256=identity["sha256"]
    )
    plan.roles = ["dayhoff"]
    plan.rendered = verify.engine.CommandResult(True, POLICY, "", 0)
    plan.stage = lambda: verify.plan_restore(
        settings={},
        backup_id="final",
        options=verify.RestoreOptions(target_database=DATABASE, target_schema=SCHEMA),
        **inputs,
    )
    return plan


def test_explicit_mapping_retains_socket_and_policy_owner_in_review(
    simulation, monkeypatch
):
    monkeypatch.setattr(
        verify,
        "_recovery_plan_evidence",
        lambda *args, relocation, **kwargs: {"relocation": relocation.binding()},
    )
    original = simulation.inputs["relocation"]
    approved = simulation.stage()
    assert approved.ok, approved.to_payload()
    assert approved.owner_transition.policy_tables == ("audit_log",)
    receipt = approved.owner_transition.receipt()
    assert (receipt["source_owner"], receipt["destination_owner"]) == (ROLE, "dayhoff")
    binding = approved.recovery["relocation"]
    assert binding["map_simulation_operator"] == PAIR
    assert binding["local_socket_dir"] == str(original.local_socket_dir)
    assert "map_eckman_operator" not in binding

    other = original.local_socket_dir.parent / "another"
    other.mkdir(mode=0o700)
    simulation.inputs["relocation"] = replace(original, local_socket_dir=other)
    assert simulation.stage().plan_fingerprint != approved.plan_fingerprint

    simulation.inputs["relocation"] = replace(original, map_simulation_operator=None)
    blocked = simulation.stage()
    assert [item.id for item in blocked.blocking] == ["rls.roles"]
    assert blocked.blocking[0].data["missing"] == [ROLE]
    simulation.roles.append(ROLE)
    ordinary = simulation.stage()
    assert ordinary.ok and ordinary.owner_transition is None
    assert ordinary.plan_fingerprint != approved.plan_fingerprint


@pytest.mark.parametrize(
    "change",
    [
        {"local_socket_dir": None},
        {"observer_config": "/operator/observer.yaml"},
        {"provider_contract": {"engine_version": "16.13"}},
        {"map_eckman_operator": "eckman_app_operator:dayhoff"},
        {"map_simulation_operator": "eckman_app_operator:dayhoff"},
        {"map_simulation_operator": "simulation_owner:other"},
        {"map_simulation_operator": "other:dayhoff"},
    ],
)
def test_mapping_never_substitutes_for_original_local_proof(simulation, change):
    inputs = simulation.inputs
    inputs["relocation"] = replace(inputs["relocation"], **change)
    with pytest.raises(BackupVerificationError):
        simulation.stage()


@pytest.mark.parametrize(
    "change",
    [
        "version",
        "quarantine",
        "fabricated_transition",
        "source",
        "control",
        "issuer",
        "logical",
        "schema",
        "domain",
        "client",
        "runtime",
        "owner",
        "region",
        "cluster",
        "inventory",
        "table",
        "policy",
        "sequence",
    ],
)
def test_mapping_rejects_other_scopes_and_changed_evidence(simulation, change):
    inputs = simulation.inputs
    source = inputs["relocation"]
    authority = inputs["recovery_source"]
    contract = authority["source_contract"]
    identity = contract["identity_inventory"]
    table = identity["tables"]["audit_log"]
    if change == "version":
        simulation.manifest.postgres.update(
            server_version_num=160013, server_version="16.13"
        )
    elif change == "quarantine":
        inputs["quarantine_receipt"] = None
    elif change == "fabricated_transition":
        authority["simulation_owner_transition"] = {}
    elif change == "source":
        source.config["database"] = "zebra_day_prod"
    elif change == "control":
        source.control["database"] = "other"
    elif change in ("issuer", "logical", "schema", "domain", "client", "runtime"):
        # Matching source and destination alone cannot admit a different service.
        field, value = {
            "issuer": ("owner_repo_name", "other"),
            "logical": ("database_name", "zebra-day-day"),
            "schema": ("schema_name", "tapdb_zebra_day_lsmcok1_local"),
            "domain": ("domain_code", "M"),
            "client": ("client_id", "other"),
            "runtime": ("user", "zebra_day_runtime_11"),
        }[change]
        for cfg in (
            source.config,
            source.control,
            inputs["cfg"],
            inputs["control_cfg"],
        ):
            cfg[field] = value
    elif change == "owner":
        source.config["operator_user"] = source.control["operator_user"] = "other"
    elif change in ("region", "cluster"):
        for cfg in (inputs["cfg"], inputs["control_cfg"]):
            if change == "region":
                cfg["region"] = "other-region"
            else:
                cfg["cluster_identifier"] = "other-writer"
    elif change == "inventory":
        simulation.manifest.source_contract["identity_inventory_sha256"] = "other"
    elif change == "table":
        table["owner"] = "other"
    elif change == "policy":
        table["policies"][0]["permissive"] = False
    elif change == "sequence":
        contract["sequence_inventory"]["sequences"][0]["owner"] = "other"
    with pytest.raises(BackupVerificationError):
        simulation.stage()


@pytest.mark.parametrize(
    "sql",
    [
        POLICY.replace("TO simulation_owner", "TO PUBLIC"),
        POLICY.replace("zebra_simulation", "another_schema"),
        POLICY.replace("USING (true)", "USING (false)"),
        POLICY + "\n" + POLICY,
        POLICY
        + "\nCREATE POLICY other ON zebra_simulation.audit_log TO simulation_owner;",
    ],
)
def test_grants_outside_the_owner_policy_cannot_be_rewritten(simulation, sql):
    simulation.rendered = verify.engine.CommandResult(True, sql, "", 0)
    assert not simulation.stage().ok


def test_only_exact_owner_policy_is_omitted_from_archive(simulation):
    mapping = simulation.stage().owner_transition
    toc = (
        "1; 1 1 TABLE zebra_simulation audit_log simulation_owner\n"
        "2; 2 2 POLICY zebra_simulation audit_log tapdb_operator_access simulation_owner\n"
        "3; 3 3 POLICY zebra_simulation audit_log visible simulation_owner\n"
    )
    assert mapping.restore_list(toc) == "1;\n3;\n"
    for invalid in (
        toc.replace("simulation_owner", "other"),
        toc.replace("zebra_simulation", "other_schema"),
        toc.replace("tapdb_operator_access", "another"),
        toc + toc,
    ):
        with pytest.raises(BackupVerificationError):
            mapping.restore_list(invalid)


def test_comparison_projects_only_owner_and_exact_audit_grantee(simulation):
    mapping = simulation.stage().owner_transition
    before = simulation.inputs["recovery_source"]["source_contract"][
        "identity_inventory"
    ]
    original = deepcopy(before)
    after = deepcopy(before)
    after["target"]["engine_type"] = "aurora"
    table = after["tables"]["audit_log"]
    table["owner"] = "dayhoff"
    conversion = {
        "schema_version": "tapdb-identity-conversion/v1",
        "target": after["target"],
        "tables": {},
        "added_tables": [],
    }

    def compare():
        return _compare_inventories(
            before,
            seal_receipt(after),
            conversion_manifest=conversion,
            owner_transition=mapping,
        )["ok"]

    assert compare()
    table["policies"][0]["with_check"] = "false"
    assert not compare()
    table["policies"][0]["with_check"] = "true"
    table["rows"].clear()
    assert not compare()
    assert before == original

    audit = deepcopy(before["tables"]["audit_log"])
    audit["audit_digest"] = {"original": "retained"}
    audit["policies"][0]["roles"] = [ROLE]
    audit["policies"].append({"name": "scope", "roles": ["PUBLIC"]})
    projected = mapping.expected_table(audit)
    assert projected["policies"][0]["roles"] == ["dayhoff"]
    assert projected["policies"][1] == audit["policies"][1]
    assert projected["audit_digest"] == audit["audit_digest"]
    assert audit["policies"][0]["roles"] == [ROLE]


@pytest.mark.parametrize("command", ["restore-plan", "restore"])
def test_cli_requires_original_relocation_pair(monkeypatch, command):
    monkeypatch.setattr(backup, "_restore_inputs", lambda *args: ({}, {}, None, None))
    result = CliRunner().invoke(
        backup.backup_app,
        [command, "--backup-id", "original", "--map-simulation-operator", PAIR],
    )
    assert result.exit_code != 0
    assert "both --source-config and --source-control-config" in result.output
