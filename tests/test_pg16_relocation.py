"""Source admission is separate from target writer authority."""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from daylily_tapdb import community_observer, runtime_principal
from daylily_tapdb.backup import verify
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.verify import RelocationSource, _require_pg16_relocation
from daylily_tapdb.sequences import SequenceProtectionError


def _inputs(engine, tmp_path):
    family = {"family_id": "fixture"}
    contract = {"recovery_family": family, "sha256": "final"}
    observer = None
    source = None
    if engine == "compose":
        source = {
            "schema_version": community_observer.VERSION,
            "server_version_num": 160013,
            "system_identifier": "112233",
            "host": "original.invalid",
            "port": 5432,
            "database": "source",
            "database_oid": 101,
            "control_database": "control",
            "owner": "operator",
            "owner_oid": 21,
            "observer": "admin",
            "observer_oid": 10,
        }
        observer = tmp_path / "observer.yaml"
        observer.touch()
    elif engine == "aurora":
        source = dict(
            engine_version="16.13",
            writer_endpoint="original.invalid",
            cluster_resource_id="original",
        )
    return dict(
        cfg=dict(engine_type="aurora", host="current.invalid"),
        manifest=SimpleNamespace(
            postgres={"server_version_num": 160016 if engine == "local" else 160013},
            source_contract=contract,
        ),
        relocation=RelocationSource(
            dict(engine_type=engine, host="original.invalid"), {}, source, observer
        ),
        provider_contract=dict(
            engine_version="18.6",
            writer_endpoint="current.invalid",
            cluster_resource_id="current",
        ),
        recovery_source=dict(
            purpose="fenced_source_recovery",
            recovery_family=family,
            source_contract=contract,
        ),
        quarantine_receipt=dict(phase="quarantined", recovery_family=family),
    )


@pytest.mark.parametrize("engine", ["compose", "aurora", "local"])
def test_pg16_relocation_needs_final_contract_and_new_aurora_writer(engine, tmp_path):
    inputs = _inputs(engine, tmp_path)
    _require_pg16_relocation(**inputs)
    for override in (
        {"cfg": {"engine_type": "local"}},
        {"provider_contract": {"engine_version": "16.13"}},
        {"quarantine_receipt": None},
        {"quarantine_receipt": {"phase": "quarantined", "recovery_family": {}}},
        {"recovery_source": dict(inputs["recovery_source"], purpose="historical_copy")},
        {"recovery_source": dict(inputs["recovery_source"], writer_fence={})},
        {
            "recovery_source": dict(
                inputs["recovery_source"], source_contract={"sha256": "old"}
            )
        },
    ):
        with pytest.raises(BackupVerificationError):
            _require_pg16_relocation(**{**inputs, **override})
    inputs["manifest"].postgres["server_version_num"] = 160015
    with pytest.raises(BackupVerificationError):
        _require_pg16_relocation(**inputs)


def test_observer_scope_cannot_open_an_old_writer(tmp_path):
    inputs = _inputs("compose", tmp_path)
    source = inputs["relocation"]
    pin = source.provider_contract
    assert community_observer._contract(pin, relocation_source=True) == pin
    with pytest.raises(SequenceProtectionError):
        community_observer._contract(pin)
    with pytest.raises(SequenceProtectionError):
        community_observer._contract(
            dict(pin, server_version_num=160016), relocation_source=True
        )
    inputs["relocation"] = replace(source, observer_config=tmp_path / "missing")
    with pytest.raises(BackupVerificationError, match="read-only observer"):
        _require_pg16_relocation(**inputs)


@pytest.fixture
def relocation_plan(monkeypatch, tmp_path):
    """Stage a real plan against a catalog double, with no service schema."""
    inputs = _inputs("compose", tmp_path)
    identity = dict(
        schema_name="records",
        domain_code="Z",
        owner_repo_name="fixture",
        client_id="fixture",
        database_name="records",
    )
    inputs["cfg"].update(identity, database="postgres", operator_user="operator")
    inputs["control_cfg"] = dict(inputs["cfg"])
    source = inputs["relocation"]
    source.config.update(identity, database="records", operator_user="operator")
    source.control.update(source.config, database="postgres")
    manifest = inputs.pop("manifest")
    manifest.postgres["server_version"] = "16.13"
    manifest.backup_id = "final"
    manifest.backup_class = verify.BACKUP_CLASS_FULL
    manifest.checksum = lambda: "checksum"
    manifest.row_counts = {}
    manifest.target_identity = identity
    manifest.included_assets = [SimpleNamespace(name="archive")]
    manifest.content_inventory = {"counts_by_kind": {"POLICY": 1}}
    storage = Mock()
    storage.get_file.return_value = tmp_path / "archive"
    monkeypatch.setattr(verify.service, "storage_for", lambda settings: storage)
    monkeypatch.setattr(verify.service, "find_backup_prefix", lambda *args: "prefix")
    monkeypatch.setattr(verify.service, "_load_manifest", lambda *args: manifest)
    monkeypatch.setattr(verify, "_database_exists", lambda *args: False)
    monkeypatch.setattr(verify, "_recovery_plan_evidence", lambda *a, **kw: {})
    monkeypatch.setattr(verify, "_check_artifact_integrity", lambda *args: [])
    for check in (
        "_check_restore_scope",
        "_check_migration_inventory",
        "_check_governance",
        "_check_prefix_claimability",
        "_check_disk_space",
    ):
        monkeypatch.setattr(
            verify, check, Mock(return_value=verify.CheckResult(check, "pass"))
        )
    monkeypatch.setattr(verify.engine, "client_version", lambda client: "18.6")
    state = SimpleNamespace(
        inputs=inputs,
        manifest=manifest,
        permitted=True,
        authorized=True,
        roles=["operator"],
        rendered=verify.engine.CommandResult(
            True,
            "CREATE POLICY tapdb_operator_access ON records.audit_log "
            "TO operator USING (true) WITH CHECK (true);",
            "",
            0,
        ),
        schema_session=MagicMock(),
    )
    monkeypatch.setattr(verify.engine, "run_command", lambda cmd: state.rendered)
    monkeypatch.setattr(verify.service, "open_session", state.schema_session)

    def execute(statement, params=None):
        query = str(statement)
        if query == "SELECT rolname FROM pg_roles":
            return SimpleNamespace(scalars=lambda: state.roles)
        if query.startswith("SELECT rolcreatedb"):
            return SimpleNamespace(scalar=lambda: state.permitted)
        if "pg_stat_activity" in query:
            assert params == {"db": "postgres"}
            return SimpleNamespace(scalar=lambda: 0)
        versions = {"SHOW server_version": "18.6", "SHOW server_version_num": 180006}
        return SimpleNamespace(scalar=lambda: versions[query])

    @contextmanager
    def catalog(cfg, *, read_only):
        assert cfg is inputs["cfg"]
        assert read_only is True
        if not state.authorized:
            raise runtime_principal.RuntimePrincipalError("wrong operator")
        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(runtime_principal, "operator_connection", catalog)
    state.stage = lambda: verify.plan_restore(
        settings={},
        backup_id="final",
        options=verify.RestoreOptions(target_database="new_records"),
        **inputs,
    )
    return state


def test_relocation_catalog_uses_authenticated_maintenance_database(relocation_plan):
    plan = relocation_plan.stage()
    assert plan.ok, plan.to_payload()
    assert plan.target_database == "new_records"
    passed = {check.id for check in plan.checks if check.status == "pass"}
    assert {
        "version.compatible",
        "rls.roles",
        "target.createdb",
        "target.connections",
    } <= passed
    relocation_plan.schema_session.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value", "blocking"),
    [
        ("authorized", False, "target.reachable"),
        ("permitted", False, "target.createdb"),
        ("roles", ["another_owner"], "rls.roles"),
        ("rendered", verify.engine.CommandResult(False, "", "failed", 1), "rls.roles"),
    ],
)
def test_relocation_catalog_blocks_authority_failures(
    relocation_plan, field, value, blocking
):
    setattr(relocation_plan, field, value)
    plan = relocation_plan.stage()
    assert [item.id for item in plan.blocking] == [blocking]
    relocation_plan.schema_session.assert_not_called()


def test_other_restore_plans_still_require_schema_authority(monkeypatch):
    conn = MagicMock()
    cfg = {"database": "existing"}
    schema_session = Mock(return_value=conn)
    monkeypatch.setattr(verify.service, "open_session", schema_session)
    with verify._restore_plan_session(cfg, pg16_relocation=False) as session:
        scope = conn.__enter__.return_value.session_scope
        scope.assert_called_once_with(commit=False)
        assert session is scope.return_value.__enter__.return_value
    schema_session.assert_called_once_with(
        cfg, app_username="tapdb_restore_plan", connection_role="operator"
    )
