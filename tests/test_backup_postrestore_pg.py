"""Post-restore verification and rehearsal against a real PostgreSQL.

Two things are proven for each check: that it passes on a genuinely good
restore, and that it *fails* when the thing it names is actually broken. A
check that only ever passes is worse than no check, because it reads as
assurance.

Runs against the ``pg_instance`` fixture -- an ephemeral cluster under pytest's
tmp dir, torn down afterwards.
"""

from __future__ import annotations

import shutil
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from typer.testing import CliRunner

import daylily_tapdb.cli as cli_mod
from daylily_tapdb.backup import introspect, postrestore, service, verify
from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context
from daylily_tapdb.cli.db_config import get_backup_settings, get_db_config
from daylily_tapdb.identity_inventory import seal_receipt
from daylily_tapdb.runtime_principal import operator_connection

runner = CliRunner()

pytestmark = pytest.mark.skipif(
    not shutil.which("pg_dump") or not shutil.which("pg_restore"),
    reason="pg_dump/pg_restore not on PATH",
)


@pytest.fixture(autouse=True)
def _context(pg_instance, monkeypatch, attributed_write):
    monkeypatch.setenv("HOME", str(pg_instance["base"]))
    clear_cli_context()
    set_cli_context(
        client_id="testclient",
        database_name="testdb",
        config_path=pg_instance["config_path"],
    )
    monkeypatch.setattr(cli_mod, "PID_FILE", pg_instance["base"] / "ui.pid")
    monkeypatch.setattr(cli_mod, "LOG_FILE", pg_instance["base"] / "ui.log")
    yield
    clear_cli_context()


@pytest.fixture(scope="module")
def _schema_applied(pg_instance):
    config = str(pg_instance["config_path"])
    applied = runner.invoke(app, ["--config", config, "db", "schema", "apply"])
    assert applied.exit_code == 0, applied.output
    seeded = runner.invoke(
        app, ["--config", config, "db", "data", "seed", "--skip-existing"]
    )
    assert seeded.exit_code == 0, seeded.output
    return True


@pytest.fixture
def env(pg_instance, _schema_applied, tmp_path):
    cfg = dict(get_db_config())
    settings = dict(get_backup_settings())
    settings["config_dir"] = str(tmp_path)
    settings["storage_uri"] = f"file://{tmp_path / 'store'}"
    return cfg, settings


@pytest.fixture
def backup(env):
    cfg, settings = env
    return service.create_backup(cfg, settings)


@pytest.fixture
def restored(env, backup):
    """A real isolated restore, dropped afterwards."""
    cfg, settings = env
    result = verify.restore_backup(
        cfg,
        settings,
        backup_id=backup.backup_id,
        options=verify.RestoreOptions(
            target_database="postrestore_" + uuid4().hex[:12]
        ),
        recovery_source={"purpose": "isolated_rehearsal"},
    )
    # Runtime access is a distinct, receipt-reviewed conversion after restore.
    from daylily_tapdb.runtime_principal import bind_runtime_principal

    restored_cfg = dict(cfg, database=result.target_database)
    binding = Path(settings["config_dir"]) / "runtime-binding.json"
    bind_runtime_principal(restored_cfg, receipt_path=binding)
    bind_runtime_principal(restored_cfg, apply=True, receipt_path=binding)
    yield result
    from daylily_tapdb.backup import engine as eng

    eng.run_command(
        eng.build_psql_command(
            cfg,
            sql=f'DROP DATABASE IF EXISTS "{result.target_database}"',
            database="postgres",
        ),
        env=eng.client_env(cfg),
    )


def _session(cfg, database, schema, *, connection_role="runtime"):
    probe = dict(cfg, database=database, schema_name=schema)
    return service.open_session(
        probe, app_username="pytest", connection_role=connection_role
    )


# ---------------------------------------------------------------------------
# the suite on a good restore
# ---------------------------------------------------------------------------


def test_every_plan_check_is_present(env, backup, restored):
    cfg, settings = env
    ids = {c.id for c in restored.checks}

    # Plan section 3.6 names eight checks; these are those plus two the
    # implementation splits out (EUID format, prefix projection).
    for required in (
        "rowcounts.exact",
        "refs.template_instance",
        "lineage.integrity",
        "audit.continuity",
        "euid.uniqueness",
        "euid.format",
        "sequences.high_water",
        "sequences.prefix_projection",
        "schema.drift",
        "objects.representative",
    ):
        assert required in ids, f"post-restore suite is missing {required}"


def test_a_good_restore_passes_everything(env, restored):
    failures = [c.to_payload() for c in restored.checks if c.failed]

    assert failures == []
    assert restored.ok


def test_no_check_silently_skips_on_a_real_restore(env, restored):
    # A skip is legitimate for absent objects, but a suite that is mostly
    # skips is not verifying a restore.
    statuses = [c.status for c in restored.checks]

    assert statuses.count("pass") >= 8


# ---------------------------------------------------------------------------
# each check must be able to fail
# ---------------------------------------------------------------------------


def test_rowcounts_detects_a_missing_row(env, backup, restored):
    cfg, settings = env
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)
    manifest.row_counts["generic_template"] += 1  # claim one more than exists

    with _session(cfg, restored.target_database, cfg["schema_name"]) as conn:
        with conn.session_scope(commit=False) as session:
            check = postrestore.check_rowcounts(session, manifest, cfg["schema_name"])

    assert check.failed
    assert "generic_template" in check.data


def test_template_references_detects_an_orphan(env, restored):
    """A restored subset omitting the governing template must fail."""
    cfg, _ = env
    schema = cfg["schema_name"]
    from daylily_tapdb.factory import InstanceFactory
    from daylily_tapdb.templates.manager import TemplateManager

    with _session(cfg, restored.target_database, schema) as conn:
        with conn.session_scope(commit=True) as session:
            instance = InstanceFactory(
                TemplateManager(), domain_code=cfg["domain_code"]
            ).create_instance(
                session,
                "message/webhook/event/1.0/",
                "Orphaned restore case",
                create_children=False,
            )
            instance_uid = instance.uid

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            # Model an incomplete archive using its actual instance row.
            # Mutating template_uid on a live audited row is invalid.
            partial = "partial_" + uuid4().hex
            session.execute(text(f'CREATE SCHEMA "{partial}"'))
            session.execute(
                text(
                    f'CREATE TABLE "{partial}".generic_instance AS '
                    f'SELECT * FROM "{schema}".generic_instance WHERE uid = :uid'
                ),
                {"uid": instance_uid},
            )
            session.execute(
                text(
                    f'CREATE TABLE "{partial}".generic_template AS '
                    f'SELECT * FROM "{schema}".generic_template WITH NO DATA'
                )
            )
            check = postrestore.check_template_references(session, partial)

    assert check.failed
    assert check.data["orphans"] >= 1


def test_euid_uniqueness_detects_a_cross_table_duplicate(env, restored):
    """The real risk is duplication *across* tables.

    Each table has a UNIQUE constraint on ``euid``, so a within-table
    duplicate is impossible. Nothing prevents the same EUID appearing in two
    different tables, though -- which is precisely why the check unions across
    every EUID-bearing table instead of trusting per-table constraints.
    """
    cfg, _ = env
    schema = cfg["schema_name"]

    # Model a restored extension table duplicating one persisted identity.
    # The native template's immutable issuance evidence must remain intact.
    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            session.execute(
                text(
                    f'CREATE TABLE "{schema}".restored_extension AS '
                    f'SELECT euid, euid_prefix, euid_seq FROM "{schema}".generic_template LIMIT 1'
                )
            )
            check = postrestore.check_euid_uniqueness(session, schema)

    assert check.failed
    assert check.data["duplicates"] >= 1


@pytest.mark.parametrize(
    ("projection", "valid"),
    [
        ("", False),
        (", NULL::text AS euid_spec_version", False),
        (", 'unknown'::text AS euid_spec_version", False),
        (", '1.0.1'::text AS euid_spec_version", True),
    ],
)
def test_extension_binding_agrees_at_capture_staging_and_import(env, projection, valid):
    from types import SimpleNamespace

    cfg, _ = env
    schema = cfg["schema_name"]
    # Use a real persisted native object as the extension's sample. Only its
    # own table can interpret a nullable storage column as historical.
    with (
        _session(cfg, cfg["database"], schema, connection_role="operator") as conn,
        conn.session_scope(commit=False) as session,
    ):
        session.execute(
            text(
                f'CREATE TABLE "{schema}".restored_extension AS '
                f"SELECT euid, euid_prefix, euid_seq{projection} "
                f'FROM "{schema}".generic_template WHERE euid_spec_version IS NULL LIMIT 1'
            )
        )
        samples = introspect.capture_representative_objects(session, schema)
        sample = next(row for row in samples if row["table"] == "restored_extension")
        manifest = SimpleNamespace(representative_objects=samples)
        staged = verify._check_prefix_claimability(
            cfg, manifest, allow_unclaimable=True
        )
        checked = postrestore.check_euid_format(session, schema)
    assert staged.failed is not valid, staged.to_payload()
    assert checked.failed is not valid, checked.to_payload()
    if not valid:
        assert sample["euid"] in checked.data["invalid"]


def test_sequence_high_water_detects_a_regression(env, backup, restored):
    cfg, settings = env
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)

    # Claim the backup had a far higher value than the restore carries: this
    # is exactly the shape of an EUID-reuse regression. Retain the complete
    # definition and reseal the explicit synthetic backup-floor evidence.
    inventory = deepcopy(manifest.sequence_inventory)
    recorded = next(
        s for s in inventory["sequences"] if s["name"] == "tpx_instance_seq"
    )
    recorded.update(last_value=10**9, is_called=True, allocated_floor=10**9)
    manifest.sequence_inventory = seal_receipt(inventory)

    target_cfg = dict(cfg, database=restored.target_database)
    with operator_connection(target_cfg, isolation_level="REPEATABLE READ") as session:
        check = postrestore.check_sequence_high_water(
            session,
            manifest,
            cfg["schema_name"],
            target=service.inventory_target(target_cfg),
        )

    assert check.failed
    assert "tpx_instance_seq" in check.data["violations"]


def test_prefix_projection_blocks_a_sequence_behind_persisted_identities(env, restored):
    """Runtime cannot rewind; operator-created corruption fails closed."""
    cfg, _ = env
    schema = cfg["schema_name"]

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=True) as session:
            session.execute(text(f"SELECT setval('\"{schema}\".tpx_instance_seq', 1)"))

    target_cfg = dict(cfg, database=restored.target_database)
    with operator_connection(target_cfg, isolation_level="REPEATABLE READ") as session:
        check = postrestore.check_prefix_sequences_ahead(
            session, schema, target=service.inventory_target(target_cfg)
        )

    assert check.status == "fail"
    assert check.failed
    assert "tpx_instance_seq" in check.data["violations"]


def test_high_water_is_the_binding_no_reuse_guarantee(env, backup, restored):
    """The check that *does* block: a restore must not lose sequence progress.

    This also compares against what the backup recorded, including issued
    allocations that did not produce a surviving row.
    """
    cfg, settings = env
    schema = cfg["schema_name"]
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=True) as session:
            session.execute(text(f"SELECT setval('\"{schema}\".tpx_instance_seq', 1)"))
    target_cfg = dict(cfg, database=restored.target_database)
    with operator_connection(target_cfg, isolation_level="REPEATABLE READ") as session:
        check = postrestore.check_sequence_high_water(
            session, manifest, schema, target=service.inventory_target(target_cfg)
        )

    assert check.failed
    assert "tpx_instance_seq" in check.data["violations"]


def test_schema_drift_detects_a_hand_made_tapdb_object(env, restored):
    """The tripwire for changes made outside the migration path.

    Only TAPDB-namespaced names are flagged: a foreign table co-located in the
    schema by another application is deliberately tolerated (it is still
    captured and restored, it simply is not part of TAPDB's expected
    inventory). A ``tapdb_``-prefixed table created by hand is the case this
    guards.
    """
    cfg, _ = env
    schema = cfg["schema_name"]

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=True) as session:
            session.execute(
                text(
                    f'CREATE TABLE "{schema}".tapdb_hand_made (uid bigint primary key)'
                )
            )

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            check = postrestore.check_schema_drift(session, cfg, schema)

    assert check.failed
    assert check.data["unexpected"]["tables"] >= 1


def test_schema_drift_tolerates_a_foreign_table(env, restored):
    cfg, _ = env
    schema = cfg["schema_name"]

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=True) as session:
            session.execute(
                text(
                    f'CREATE TABLE "{schema}".some_other_apps_table '
                    "(uid bigint primary key)"
                )
            )

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            check = postrestore.check_schema_drift(session, cfg, schema)

    # Refusing here would block recovery for a table TAPDB does not own and
    # has nonetheless backed up correctly.
    assert not check.failed


def test_representative_objects_skips_non_addressable_samples(env, backup, restored):
    cfg, settings = env
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)

    with _session(cfg, restored.target_database, cfg["schema_name"]) as conn:
        with conn.session_scope(commit=False) as session:
            check = postrestore.check_representative_objects(session, manifest)

    # audit_log carries EUIDs but records events, not objects; requiring the
    # object lookup to resolve one would fail for an irrelevant reason.
    assert check.status in ("pass", "skip")
    if check.status == "pass":
        assert check.data["checked"] > 0


def test_representative_objects_detects_an_unresolvable_euid(env, backup, restored):
    cfg, settings = env
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)
    manifest.representative_objects = [
        {"table": "generic_template", "euid": "TPX_NOPE", "euid_seq": 1}
    ]

    with _session(cfg, restored.target_database, cfg["schema_name"]) as conn:
        with conn.session_scope(commit=False) as session:
            check = postrestore.check_representative_objects(session, manifest)

    assert check.failed
    assert "TPX_NOPE" in check.data["unresolved"]


# ---------------------------------------------------------------------------
# rehearsal
# ---------------------------------------------------------------------------


def test_rehearsal_verifies_and_tears_down(env, backup):
    cfg, settings = env

    evidence = verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    assert evidence.ok, [c.to_payload() for c in evidence.checks if c.failed]
    assert evidence.checks
    assert not evidence.kept

    from daylily_tapdb.backup import engine as eng

    found = eng.run_command(
        eng.build_psql_command(
            cfg,
            sql=f"SELECT 1 FROM pg_database WHERE datname = '{evidence.database}'",
            database="postgres",
        ),
        env=eng.client_env(cfg),
    )
    assert found.stdout.strip() == "", "rehearsal database was not torn down"


def test_rehearsal_is_recorded_as_a_rehearsal_not_a_restore(env, backup):
    """The restore trail must answer "what has been restored here?" honestly.

    A rehearsal never touches live data; logging it as a restore would put
    drills into the record an operator reads during an incident.
    """
    from daylily_tapdb.backup.receipts import read_receipts

    cfg, settings = env
    verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    receipts = read_receipts(service.receipts_directory(settings))
    operations = [r.operation for r in receipts]

    assert "backup_rehearse" in operations
    assert "backup_restore" not in operations


def test_a_failed_rehearsal_is_recorded_as_failed(env, backup, monkeypatch):
    from daylily_tapdb.backup.receipts import read_receipts

    cfg, settings = env

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated restore failure")

    monkeypatch.setattr(verify, "_restore_archive", _boom)
    verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    rehearsals = [
        r
        for r in read_receipts(service.receipts_directory(settings))
        if r.operation == "backup_rehearse"
    ]

    assert rehearsals and not rehearsals[-1].succeeded


def test_rehearsal_writes_durable_evidence(env, backup, tmp_path):
    import json

    cfg, settings = env

    evidence = verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    assert evidence.evidence_key
    stored = json.loads((tmp_path / "store" / evidence.evidence_key).read_text())
    assert stored["backup_id"] == backup.backup_id
    assert stored["ok"] is True
    assert stored["checks"]


def test_rehearsal_evidence_lands_under_the_documented_key(env, backup):
    cfg, settings = env

    evidence = verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    assert "/rehearsals/" in evidence.evidence_key
    assert evidence.evidence_key.endswith(".json")
    assert backup.backup_id in evidence.evidence_key


def test_rehearsal_leaves_live_data_untouched(env, backup):
    from daylily_tapdb.backup import introspect

    cfg, settings = env

    def counts():
        with service.open_session(cfg, app_username="pytest") as conn:
            with conn.session_scope(commit=False) as session:
                return introspect.capture_row_counts(session, cfg["schema_name"])

    before = counts()
    verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    assert counts() == before


def test_rehearsal_keeps_the_database_when_asked(env, backup):
    cfg, settings = env

    evidence = verify.rehearse_restore(
        cfg, settings, backup_id=backup.backup_id, keep=True
    )

    assert evidence.kept
    from daylily_tapdb.backup import engine as eng

    eng.run_command(
        eng.build_psql_command(
            cfg,
            sql=f'DROP DATABASE IF EXISTS "{evidence.database}"',
            database="postgres",
        ),
        env=eng.client_env(cfg),
    )


def test_rehearsal_writes_evidence_even_when_it_fails(env, backup, monkeypatch):
    import json

    cfg, settings = env

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated restore failure")

    monkeypatch.setattr(verify, "_restore_archive", _boom)

    evidence = verify.rehearse_restore(cfg, settings, backup_id=backup.backup_id)

    # A failed rehearsal is the most valuable kind; losing its record would
    # defeat the purpose of running one.
    assert not evidence.ok
    assert evidence.error
    assert evidence.evidence_key
    stored = json.loads(
        (
            __import__("pathlib").Path(settings["config_dir"])
            / "store"
            / evidence.evidence_key
        ).read_text()
    )
    assert stored["ok"] is False
    assert stored["error"]


def test_rehearsal_dry_run_creates_nothing(env, backup):
    cfg, settings = env

    evidence = verify.rehearse_restore(
        cfg, settings, backup_id=backup.backup_id, dry_run=True
    )

    assert evidence.dry_run
    from daylily_tapdb.backup import engine as eng

    found = eng.run_command(
        eng.build_psql_command(
            cfg,
            sql=f"SELECT 1 FROM pg_database WHERE datname = '{evidence.database}'",
            database="postgres",
        ),
        env=eng.client_env(cfg),
    )
    assert found.stdout.strip() == ""


def test_high_water_compares_next_value_not_last_value(env, backup, restored):
    """The comparison that makes no-EUID-reuse true.

    The discriminating case: a restored sequence whose `last_value` *equals*
    what the backup recorded but whose `is_called` is false. It is therefore
    poised to reissue the value the backup says was already handed out, while
    a `last_value` comparison sees them as equal and reports healthy. That is
    the exact bug found and fixed once already; reverting the comparison
    survived every test.
    """
    cfg, settings = env
    schema = cfg["schema_name"]
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)

    recorded = next(
        (
            seq
            for seq in manifest.sequences
            if seq.is_called and seq.last_value is not None
        ),
        None,
    )
    assert recorded is not None, "no called sequence in the manifest to exercise"

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=True) as session:
            # Same last_value, is_called flipped -> next value loses one increment.
            session.execute(
                text(
                    f'SELECT setval(\'"{schema}"."{recorded.name}"\', '
                    f"{recorded.last_value}, false)"
                )
            )
    target_cfg = dict(cfg, database=restored.target_database)
    with operator_connection(target_cfg, isolation_level="REPEATABLE READ") as session:
        target = service.inventory_target(target_cfg)
        live = {
            q.name: q
            for q in introspect.capture_sequences(session, schema, target=target)
        }
        check = postrestore.check_sequence_high_water(
            session, manifest, schema, target=target
        )

    current = live[recorded.name]
    assert current.last_value == recorded.last_value, "premise: last_value matches"
    assert current.next_value < recorded.next_value, "premise: next_value is behind"
    assert check.failed, (
        "a sequence poised to reissue an already-issued value passed "
        f"({check.to_payload()})"
    )


def test_audit_continuity_uses_next_value_not_last_value(env, backup, restored):
    """The identity sequence must be ahead of max(uid), measured correctly.

    `audit_log_uid_seq` at `last_value=N, is_called=false` issues N next, so
    with `max(uid)=N` the next audit insert collides on the primary key --
    while `last_value < max_uid` reports healthy. This is a *blocking* check
    that gates the in-place rollback, so it asserted something positively
    false.
    """
    cfg, settings = env
    schema = cfg["schema_name"]
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, backup.backup_id)
    manifest = service._load_manifest(storage, prefix)

    with _session(
        cfg, restored.target_database, schema, connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            max_uid = session.execute(
                text(f'SELECT max(uid) FROM "{schema}".audit_log')
            ).scalar()
        assert max_uid, "no audit rows to exercise the check"

        with conn.session_scope(commit=True) as session:
            # Poised to issue exactly max(uid): the next insert collides.
            session.execute(
                text(
                    f"SELECT setval('\"{schema}\".audit_log_uid_seq', "
                    f"{int(max_uid)}, false)"
                )
            )
    target_cfg = dict(cfg, database=restored.target_database)
    with operator_connection(target_cfg, isolation_level="REPEATABLE READ") as session:
        check = postrestore.check_audit_continuity(
            session, manifest, schema, target=service.inventory_target(target_cfg)
        )

    assert check.failed, f"a colliding identity sequence passed: {check.to_payload()}"


def test_rehearsals_choose_distinct_primary_targets_at_the_same_time(env, backup):
    cfg, settings = env
    moment = datetime(2026, 9, 10, tzinfo=UTC)
    first = verify.rehearse_restore(
        cfg, settings, backup_id=backup.backup_id, now=moment
    )
    second = verify.rehearse_restore(
        cfg, settings, backup_id=backup.backup_id, now=moment
    )
    assert first.ok and second.ok, (first.error, second.error)
    assert first.rehearsal_id != second.rehearsal_id
    assert first.database != second.database
    assert first.evidence_key != second.evidence_key
    assert first.database.endswith(first.rehearsal_id)
    assert second.database.endswith(second.rehearsal_id)


def test_a_failing_lookup_reports_the_cause_not_just_the_symptom(
    env, restored, monkeypatch
):
    """ "12 of 12 do not resolve" is true and useless.

    When every sample fails it is almost never the data -- it is the lookup
    path erroring identically each time. Against a real Aurora restore this
    reported total non-resolution when the cause was
    `column generic_template.validator_ref does not exist`: a schema older
    than the code. An operator chasing that message would look for missing
    rows instead of a schema version mismatch.
    """
    cfg, settings = env
    schema = cfg["schema_name"]
    storage = service.storage_for(settings)
    prefix = service.find_backup_prefix(cfg, storage, restored.backup_id)
    manifest = service._load_manifest(storage, prefix)

    import daylily_tapdb.services.object_operations as operations

    def _boom(session, selector, *, include_deleted):
        raise RuntimeError("simulated lookup failure")

    monkeypatch.setattr(operations, "get_object", _boom)
    with _session(cfg, restored.target_database, schema) as conn:
        with conn.session_scope(commit=False) as session:
            check = postrestore.check_representative_objects(session, manifest)

    assert check.failed
    assert "simulated lookup failure" in check.detail, check.detail
    assert check.data.get("lookup_error"), check.data
