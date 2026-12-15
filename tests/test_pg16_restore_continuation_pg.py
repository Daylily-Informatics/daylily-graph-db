"""Recover an interrupted import on disposable PostgreSQL 16.16 and 18.6.

Set TAPDB_TEST_PG16_SOURCE_PATH to PYTHONPATH for the 15.0.2.1.2 source
writer and TAPDB_TEST_PG16_16_BIN to that server's tools. Select PostgreSQL
18.6 on PATH. The provider adapter below uses only the fixture's loopback
transport and community administrator. This does not qualify AWS or TLS.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from daylily_tapdb import audit_storage, runtime_principal, sequence_fence
from daylily_tapdb.backup import engine, postrestore, service, verify
from daylily_tapdb.backup.errors import BackupVerificationError, RestoreStageStaleError
from daylily_tapdb.backup.receipts import (
    OPERATION_RESTORE,
    STATUS_FAILED,
    read_receipts,
)
from daylily_tapdb.cli.db_config import get_backup_settings, get_db_config
from tests.test_pg16_simulation_owner_pg import simulator_clusters  # noqa: F401


def _loopback_provider(monkeypatch, new, provider):
    """Replace the unavailable cloud transport and identity at their boundaries."""
    connect = runtime_principal._operator_engine
    environment = engine.client_env
    evidence = sequence_fence._provider_evidence

    def operator_engine(cfg, target, isolation_level):
        if target["engine_type"] == "aurora":
            assert target["host"] == "localhost" and target["port"] == new["port"]
            target = dict(target, engine_type="local")
            cfg = dict(cfg, engine_type="local")
        return connect(cfg, target, isolation_level)

    def client_environment(cfg):
        assert cfg["host"] == "localhost" and int(cfg["port"]) == new["port"]
        return environment(dict(cfg, engine_type="local"))

    def provider_evidence(
        connection, *, target, operator_role, provider_contract, relocation_source
    ):
        if target["engine_type"] != "aurora":
            return evidence(
                connection,
                target=target,
                operator_role=operator_role,
                provider_contract=provider_contract,
                relocation_source=relocation_source,
            )
        assert target["host"] == "localhost" and target["port"] == new["port"]
        assert provider_contract == provider
        actual = evidence(
            connection,
            target=dict(target, engine_type="local"),
            operator_role=operator_role,
            provider_contract=None,
            relocation_source=None,
        )
        return dict(actual, provider_contract=provider)

    monkeypatch.setattr(runtime_principal, "_operator_engine", operator_engine)
    monkeypatch.setattr(engine, "client_env", client_environment)
    monkeypatch.setattr(sequence_fence, "_provider_evidence", provider_evidence)


def _archive(old, root):
    writer = os.environ.get("TAPDB_TEST_PG16_SOURCE_PATH")
    if not writer:
        pytest.skip(
            "Select the isolated TapDB 15.0.2.1.2 writer on TAPDB_TEST_PG16_SOURCE_PATH"
        )
    subprocess.run(
        [
            sys.executable,
            Path(__file__).with_name("_restore_pg16_origin.py"),
            old["config_path"],
            root,
        ],
        cwd=root,
        check=True,
        env={
            **engine.sanitized_libpq_environment(),
            "PATH": os.environ["TAPDB_TEST_PG16_16_BIN"]
            + os.pathsep
            + os.environ["PATH"],
            "PYTHONPATH": writer,
            "HOME": str(old["base"]),
        },
    )


def _failed_relocation(old, new, root, monkeypatch):
    _archive(old, root)
    source = get_db_config(config_path=root / "source.yaml")
    control = get_db_config(config_path=root / "control.yaml")
    cfg = dict(
        get_db_config(config_path=new["config_path"]),
        engine_type="aurora",
        database="postgres",
        region="fixture",
        cluster_identifier="loopback",
        sslrootcert=str(root / "fixture.pem"),
        iam_auth=False,
        ssl="verify-full",
    )
    settings = get_backup_settings(config_path=root / "source.yaml")
    settings["receipts_directory"] = str(root / "replacement")
    provider = {
        "engine_version": "18.6",
        "cluster_resource_id": "loopback",
        "writer_endpoint": "localhost",
    }
    _loopback_provider(monkeypatch, new, provider)
    family = json.loads((root / "family.json").read_bytes())
    options = verify.RestoreOptions(target_database="restored_history")
    args = dict(
        backup_id=(root / "backup-id").read_text(),
        options=options,
        recovery_source={
            "purpose": "fenced_source_recovery",
            "source_contract": json.loads((root / "contract.json").read_bytes()),
            "source_receipts_dir": str(root / "origin"),
            "recovery_family": family,
        },
        control_cfg=cfg,
        provider_contract=provider,
        quarantine_receipt=json.loads((root / "reconcile.json").read_bytes()),
        relocation=verify.RelocationSource(source, control),
    )
    plan = verify.plan_restore(cfg, settings, **args)
    assert plan.ok, plan.blocking
    legacy = audit_storage.enforce_audit_read_grants

    def previous_acl(connection, *, database, schema, **kwargs):
        # Execute the former pg_has_role query against the actual missing
        # principal. PostgreSQL aborts the whole ACL transaction.
        return legacy(connection, database=database, schema=schema)

    with monkeypatch.context() as stopped:
        stopped.setattr(audit_storage, "enforce_audit_read_grants", previous_acl)
        with pytest.raises(ProgrammingError, match="former_runtime") as failure:
            verify.restore_backup(
                cfg, settings, plan_fingerprint=plan.plan_fingerprint, **args
            )
        assert failure.value.orig.pgcode == "42704"

    journal = root / "replacement"
    receipts = read_receipts(journal)
    failed = receipts[-1]
    assert failed.operation == OPERATION_RESTORE and failed.status == STATUS_FAILED
    assert receipts[-2].detail["phase"] == "ambiguous"
    assert receipts[-3].detail["phase"] == "committed"
    acquired = next(r for r in receipts if r.detail.get("phase") == "acquire_intent")
    target = dict(cfg, database=options.target_database)
    with runtime_principal.operator_session(
        cfg, isolation_level="REPEATABLE READ"
    ) as admin:
        recovery_plan = sequence_fence.build_writer_fence_takeover_plan(
            admin,
            target=service.inventory_target(target),
            receipts_dir=journal,
            provider_contract=provider,
            fence_intent_receipt_id=acquired.receipt_id,
            recovery_family=family,
        )
        assert not recovery_plan["observed_connections_allowed"]
        takeover = sequence_fence.apply_writer_fence_takeover(
            admin,
            recovery_plan,
            target_connection_factory=lambda: runtime_principal.operator_session(
                target, isolation_level="REPEATABLE READ"
            ),
            receipts_dir=journal,
        )
    assert takeover["phase"] == "quarantined"
    with runtime_principal.operator_connection(target, read_only=True) as connection:
        writer = audit_storage.audit_writer_role(
            options.target_database, cfg["schema_name"]
        )
        assert (
            connection.scalar(text("SELECT to_regrole(:role)"), {"role": writer})
            is None
        )
    return cfg, settings, args, failed, takeover, plan.plan_fingerprint


def test_continue_only_a_rolled_back_audit_grant_stage(
    simulator_clusters,  # noqa: F811
    tmp_path,
    monkeypatch,
    attributed_write,
):
    old, new = simulator_clusters
    cfg, settings, args, failed, takeover, prior_plan = _failed_relocation(
        old, new, tmp_path, monkeypatch
    )

    def unexpected(*args, **kwargs):
        pytest.fail("The committed import and allocator must not run again")

    monkeypatch.setattr(verify, "_import_isolated_target", unexpected)
    monkeypatch.setattr(verify, "_restore_archive", unexpected)
    monkeypatch.setattr(postrestore, "reconcile_sequences_to_floor", unexpected)
    resume = dict(
        args,
        resume_restore_receipt_id=failed.receipt_id,
        destination_quarantine_receipt=takeover,
    )
    plan = verify.plan_restore(cfg, settings, **resume)
    assert plan.ok, plan.blocking
    link = plan.recovery["continuation"]
    assert link["failed_restore_receipt_id"] == failed.receipt_id
    assert link["destination_quarantine_receipt"] == takeover
    with pytest.raises(RestoreStageStaleError):
        verify.restore_backup(cfg, settings, plan_fingerprint=prior_plan, **resume)
    with pytest.raises(BackupVerificationError):
        verify.plan_restore(
            cfg,
            settings,
            **dict(
                resume, resume_restore_receipt_id=link["sequence_commit_receipt_id"]
            ),
        )
    with pytest.raises(BackupVerificationError):
        verify.plan_restore(
            cfg,
            settings,
            **dict(resume, destination_quarantine_receipt=args["quarantine_receipt"]),
        )
    result = verify.restore_backup(
        cfg, settings, plan_fingerprint=plan.plan_fingerprint, **resume
    )
    assert result.ok and result.principal_binding_required, result.checks
    deferred = next(c for c in result.checks if c.id == "audit.deferred_runtime_grants")
    assert deferred.data["missing_roles"] == ["former_runtime"]
    journal = read_receipts(tmp_path / "replacement")
    advances = [
        r.receipt_id
        for r in journal
        if r.operation == "sequence_advance" and r.detail["phase"] == "committed"
    ]
    assert advances == [link["sequence_commit_receipt_id"]]
    target = dict(cfg, database=args["options"].target_database)
    with runtime_principal.operator_connection(target, read_only=True) as connection:
        assert (
            connection.scalar(
                text("SELECT oid FROM pg_database WHERE datname = current_database()")
            )
            == takeover["physical_target"]["database_oid"]
        )
        assert set(
            connection.scalars(
                text("SELECT role_name FROM tapdb_testdb.tapdb_runtime_principal_scope")
            )
        ) == {"former_runtime", "tapdb_runtime"}
        assert connection.scalar(text("SELECT to_regrole('former_runtime')")) is None
        assert not connection.scalar(
            text(
                "SELECT has_database_privilege('tapdb_runtime',current_database(),'CONNECT') "
                "OR has_table_privilege('tapdb_runtime','tapdb_testdb.audit_log','SELECT')"
            )
        )
    with pytest.raises(BackupVerificationError):
        verify.plan_restore(cfg, settings, **resume)
