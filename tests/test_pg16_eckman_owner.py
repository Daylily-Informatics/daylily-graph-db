"""Owner mapping admission, preflight and comparison contract."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import MagicMock, Mock

import pytest
from typer.testing import CliRunner

from daylily_tapdb.backup import engine, verify
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.cli import backup
from daylily_tapdb.identity_inventory import _compare_inventories, seal_receipt
from tests.test_identity_inventory import snapshot
from tests.test_pg16_relocation import relocation_plan  # noqa: F401

ORIGINAL = "eckman_app_operator"
MAPPING = "eckman_app_operator:dayhoff"
ARCHIVED = (
    "CREATE POLICY tapdb_operator_access ON eckman_tapdb.audit_log "
    "TO eckman_app_operator USING (true) WITH CHECK (true);"
)


def _inventory():
    identity = snapshot()
    identity["target"].update(
        database="eckman_tapdb",
        schema_name="eckman_tapdb",
        domain_code="M",
        owner_repo_name="eckman-flow",
        engine_type="compose",
    )
    identity["schema_name"] = "eckman_tapdb"
    table = identity["tables"].pop("history")
    table.update(
        owner=ORIGINAL,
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
def eckman(request):
    plan = request.getfixturevalue("relocation_plan")
    inputs = plan.inputs
    logical = dict(
        client_id="eckman-flow",
        owner_repo_name="eckman-flow",
        domain_code="M",
        schema_name="eckman_tapdb",
        database_name="eckman_tapdb",
    )
    source = replace(inputs["relocation"], map_eckman_operator=MAPPING)
    source.config.update(logical, operator_user=ORIGINAL, database="eckman_tapdb")
    source.control.update(logical, operator_user=ORIGINAL, database="postgres")
    source.provider_contract.update(
        owner=ORIGINAL, database="eckman_tapdb", control_database="postgres"
    )
    inputs["relocation"] = source
    for cfg in (inputs["cfg"], inputs["control_cfg"]):
        cfg.update(
            logical,
            operator_user="dayhoff",
            region="us-west-2",
            cluster_identifier="dayhoff-day-tapdb18",
        )
    plan.manifest.target_identity = logical
    contract = inputs["recovery_source"]["source_contract"]
    identity = _inventory()
    contract.update(
        identity_inventory=identity,
        sequence_inventory={"sequences": [{"owner": ORIGINAL}]},
    )
    plan.manifest.source_contract = dict(
        contract, identity_inventory_sha256=identity["sha256"]
    )
    plan.roles = ["dayhoff"]
    plan.rendered = verify.engine.CommandResult(True, ARCHIVED, "", 0)
    plan.stage = lambda: verify.plan_restore(
        settings={},
        backup_id="final",
        options=verify.RestoreOptions(target_database="eckman_tapdb"),
        **inputs,
    )
    return plan


def test_explicit_map_only_applies_to_original_operator_policy(eckman):
    plan = eckman.stage()
    assert plan.ok, plan.to_payload()
    assert plan.owner_transition.policy_tables == ("audit_log",)
    assert "eckman_app_operator to dayhoff" in plan.steps[1]
    assert plan.owner_transition.receipt()["source_owner"] == ORIGINAL
    eckman.inputs["relocation"] = replace(
        eckman.inputs["relocation"], map_eckman_operator=None
    )
    blocked = eckman.stage()
    assert [c.id for c in blocked.blocking] == ["rls.roles"]
    assert blocked.blocking[0].data["missing"] == [ORIGINAL]


def test_pair_changes_the_reviewed_fingerprint(eckman, monkeypatch):
    source = eckman.inputs["relocation"]
    source.config.update(config_path="/source/tapdb.yaml", port=5432)
    source.control.update(config_path="/source/control.yaml", port=5432)
    monkeypatch.setattr(
        verify,
        "_recovery_plan_evidence",
        lambda *args, relocation, **kwargs: {"relocation": relocation.binding()},
    )
    eckman.roles = [ORIGINAL, "dayhoff"]
    approved = eckman.stage()
    assert approved.ok
    assert approved.recovery["relocation"]["map_eckman_operator"] == MAPPING
    eckman.inputs["relocation"] = replace(source, map_eckman_operator=None)
    assert approved.plan_fingerprint != eckman.stage().plan_fingerprint


@pytest.mark.parametrize(
    "change",
    [
        lambda inputs: inputs["cfg"].update(region="us-east-1"),
        lambda inputs: inputs["cfg"].update(cluster_identifier="another"),
        lambda inputs: inputs["cfg"].update(operator_user="other"),
        lambda inputs: inputs["cfg"].update(client_id="another"),
        lambda inputs: inputs["relocation"].provider_contract.update(owner="other"),
        lambda inputs: inputs["relocation"].config.update(database="other"),
        lambda inputs: inputs.update(
            relocation=replace(inputs["relocation"], map_eckman_operator="a:b")
        ),
        lambda inputs: inputs["recovery_source"].update(eckman_owner_transition={}),
        lambda inputs: inputs["recovery_source"]["source_contract"][
            "identity_inventory"
        ]["tables"]["audit_log"].update(owner="other"),
        lambda inputs: inputs["recovery_source"]["source_contract"][
            "identity_inventory"
        ]["tables"]["audit_log"]["policies"][0].update(permissive=False),
        lambda inputs: inputs["recovery_source"]["source_contract"][
            "sequence_inventory"
        ]["sequences"][0].update(owner="other"),
        lambda inputs: inputs.update(quarantine_receipt=None),
    ],
)
def test_map_rejects_scope_or_authority_drift(eckman, change):
    change(eckman.inputs)
    with pytest.raises(BackupVerificationError):
        eckman.stage()


@pytest.mark.parametrize(
    "sql",
    [
        ARCHIVED.replace("TO eckman_app_operator", "TO PUBLIC"),
        ARCHIVED.replace("USING (true)", "USING (false)"),
        ARCHIVED + "\n" + ARCHIVED,
        ARCHIVED
        + "\nCREATE POLICY p ON eckman_tapdb.audit_log TO eckman_app_operator;",
        ARCHIVED + "\nCREATE POLICY p ON eckman_tapdb.audit_log TO different;",
    ],
)
def test_other_roles_and_noncanonical_grants_block(eckman, sql):
    eckman.rendered = verify.engine.CommandResult(True, sql, "", 0)
    assert not eckman.stage().ok


def test_only_original_entries_are_replaced(eckman):
    mapping = eckman.stage().owner_transition
    toc = (
        "1; 1 1 TABLE eckman_tapdb audit_log eckman_app_operator\n"
        "2; 2 2 POLICY eckman_tapdb audit_log tapdb_operator_access eckman_app_operator\n"
        "3; 3 3 POLICY eckman_tapdb audit_log other eckman_app_operator\n"
    )
    assert mapping.restore_list(toc) == "1;\n3;\n"
    for invalid in (
        toc.replace("eckman_app_operator", "other"),
        toc.replace("tapdb_operator_access", "other"),
        toc + toc,
        "unrecognized\n" + toc,
    ):
        with pytest.raises(BackupVerificationError):
            mapping.restore_list(invalid)


@pytest.mark.parametrize("renderer_exit", [0, 7])
def test_commit_is_never_sent_after_renderer_failure(
    eckman, tmp_path, monkeypatch, renderer_exit
):
    mapping = eckman.stage().owner_transition
    toc = (
        "1; 1 1 TABLE eckman_tapdb audit_log eckman_app_operator\n"
        "2; 2 2 POLICY eckman_tapdb audit_log tapdb_operator_access eckman_app_operator\n"
    )
    monkeypatch.setattr(
        engine, "run_command", lambda cmd: engine.CommandResult(True, toc, "", 0)
    )
    importer = MagicMock()
    importer.wait.return_value = 0
    context = MagicMock()
    context.__enter__.return_value = importer
    monkeypatch.setattr(engine.subprocess, "Popen", Mock(return_value=context))
    renderer = Mock(return_value=Mock(returncode=renderer_exit))
    monkeypatch.setattr(engine.subprocess, "run", renderer)

    def restore():
        engine.restore_eckman_archive(
            {
                "host": "fixture.invalid",
                "port": 5432,
                "user": "dayhoff",
                "engine_type": "local",
            },
            database="eckman_tapdb",
            archive_path=tmp_path / "original.dump",
            owner_transition=mapping,
        )

    if renderer_exit:
        with pytest.raises(BackupVerificationError, match="pg_restore failed"):
            restore()
    else:
        restore()
    assert renderer.call_args.kwargs["stdout"] is importer.stdin
    sent = b"".join(item.args[0] for item in importer.stdin.write.call_args_list)
    assert sent.startswith(b"BEGIN;")
    assert (b"COMMIT;" in sent) == (renderer_exit == 0)
    assert (b"CREATE POLICY tapdb_operator_access" in sent) == (renderer_exit == 0)


def test_projection_preserves_original_and_detects_user_data_and_policy_drift(eckman):
    mapping = eckman.stage().owner_transition
    before = eckman.inputs["recovery_source"]["source_contract"]["identity_inventory"]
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
    table["owner"] = ORIGINAL
    assert not compare()
    table["owner"] = "dayhoff"
    table["policies"][0]["with_check"] = "false"
    assert not compare()
    table["policies"][0]["with_check"] = "true"
    table["rows"].clear()
    assert not compare()
    conversion["tables"] = {"audit_log": {"schema_changes": True}}
    with pytest.raises(BackupVerificationError):
        compare()
    assert before == original


def test_compact_audit_only_projects_canonical_owner(eckman):
    transition = eckman.stage().owner_transition
    source = eckman.inputs["recovery_source"]["source_contract"]["identity_inventory"]
    table = deepcopy(source["tables"]["audit_log"])
    table["audit_digest"] = {"original": "retained"}
    table["policies"][0]["roles"] = [ORIGINAL]
    table["policies"].append({"name": "scope", "roles": ["PUBLIC"]})
    expected = transition.expected_table(table)
    assert expected["policies"][0]["roles"] == ["dayhoff"]
    assert expected["policies"][1] == table["policies"][1]
    assert table["policies"][0]["roles"] == [ORIGINAL]
    assert expected["audit_digest"] == table["audit_digest"]


@pytest.mark.parametrize("command", ["restore-plan", "restore"])
def test_cli_requires_relocation_source_when_mapping(monkeypatch, command):
    monkeypatch.setattr(backup, "_restore_inputs", lambda *a: ({}, {}, None, None))
    runner = CliRunner()
    result = runner.invoke(
        backup.backup_app,
        [command, "--backup-id", "original", "--map-eckman-operator", MAPPING],
    )
    assert result.exit_code != 0
    assert "both --source-config and --source-control-config" in result.output
