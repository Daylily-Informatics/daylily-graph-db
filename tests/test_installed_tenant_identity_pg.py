"""Exercise the bundled upgrade against a disposable, populated, untracked install."""

import json
from time import perf_counter
from uuid import uuid4

from sqlalchemy import text
from typer.testing import CliRunner

from daylily_tapdb.cli import db, framework_app
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.runtime_principal import operator_connection
from tests.test_community_observer_pg import observer_target as observer_target
from tests.test_identity_inventory_helpers import verified_source_sequence_mappings
from tests.test_installed_tenant_identity import INSTALLED, MIGRATIONS, ORIGINAL
from tests.test_postgres_identity_concurrency import _attribution, _set_operator_context


def test_untracked_install_migrates_all_assets_with_control_observer(
    observer_target, tmp_path, monkeypatch
):
    case = observer_target
    runner = CliRunner()
    owner = case.pin["owner"]
    schema = case.cfg["schema_name"]

    def invoke(action, *arguments):
        actor = tmp_path / f"{action}-actor.json"
        actor.write_text(_attribution(action).to_json(), encoding="utf-8")
        actor.chmod(0o600)
        start = perf_counter()
        result = runner.invoke(
            framework_app,
            [
                "--config",
                case.cfg["config_path"],
                "--attribution",
                str(actor),
                "db",
                *arguments,
            ],
        )
        print(f"{action} seconds={perf_counter() - start:.4f} exit={result.exit_code}")
        (tmp_path / f"{action}.log").write_text(result.output, encoding="utf-8")
        assert result.exit_code == 0, (result.output, result.exception)

    # Model a historical base-SQL installation. Only suppress the fresh install
    # stamp. Never remove tracking rows or intercept migration planning or apply.
    admin_cfg = get_db_config(config_path=case.observer_path)
    with operator_connection(admin_cfg) as admin:
        admin.exec_driver_sql(f'ALTER ROLE "{owner}" CREATEROLE')
    try:
        with monkeypatch.context() as setup:
            setup.setattr(db, "_migration_baseline_sql", lambda root: "")
            invoke("install", "schema", "apply")
    finally:
        with operator_connection(admin_cfg) as admin:
            admin.exec_driver_sql(f'ALTER ROLE "{owner}" NOCREATEROLE')
    invoke("seed", "data", "seed")

    tenants = [uuid4(), uuid4()]
    identities = set()
    populate_start = perf_counter()
    with operator_connection(case.cfg, isolation_level="REPEATABLE READ") as conn:
        _set_operator_context(conn, schema, "pytest:installed-identity")
        for tenant in tenants:
            conn.execute(
                text("SELECT set_config('session.current_tenant_id', :tenant, true)"),
                {"tenant": str(tenant)},
            )
            issued = conn.execute(
                text("""
                    INSERT INTO generic_instance (
                        name, polymorphic_discriminator, category, type, subtype,
                        version, template_uid, tenant_id, identity_key, json_addl,
                        bstatus, is_singleton, is_deleted
                    )
                    SELECT 'Tenant identity', 'generic_instance', category, type,
                           subtype, version, uid, :tenant, 'catalog:shared-tenant-key',
                           '{}'::jsonb, 'active', false, false
                      FROM generic_template
                     WHERE category='message' AND type='webhook'
                       AND subtype='event' AND version='1.0'
                    RETURNING euid
                """),
                {"tenant": tenant},
            ).scalar_one()
            identities.add((str(tenant), issued))
        print(f"populate seconds={perf_counter() - populate_start:.4f}")
        mapping_start = perf_counter()
        mappings = verified_source_sequence_mappings(
            conn,
            schema_name=schema,
            source_schema_path=MIGRATIONS.parent / "tapdb_schema.sql",
        )
    print(f"mappings seconds={perf_counter() - mapping_start:.4f}")
    mapping_path = tmp_path / "sequences.json"
    mapping_path.write_text(json.dumps(mappings), encoding="utf-8")
    provider = tmp_path / "provider.json"
    provider.write_text(json.dumps(case.pin), encoding="utf-8")
    preflight = tmp_path / "preflight.json"
    result_path = tmp_path / "migration.json"
    migrate = [
        "schema",
        "migrate",
        "--sequence-mappings",
        str(mapping_path),
        "--receipts-dir",
        str(case.journal),
    ]
    invoke("preflight", *migrate, "--dry-run", "--receipt", str(preflight))
    plan = json.loads(preflight.read_text(encoding="utf-8"))
    expected = [
        INSTALLED if path.name == ORIGINAL else path.name
        for path in sorted(MIGRATIONS.glob("*.sql"))
    ]
    assert not plan["applied_migrations"]
    assert [item["filename"] for item in plan["pending_migrations"]] == expected
    assert not plan["integrity_adoption_required"]
    print(f"pending={len(expected)} pg={case.pin['server_version_num']}")
    invoke(
        "apply",
        *migrate,
        "--apply",
        "--preflight-receipt",
        str(preflight),
        "--receipt",
        str(result_path),
        "--establish-writer-fence",
        "--control-config",
        case.control["config_path"],
        "--provider-contract",
        str(provider),
        "--observer-config",
        str(case.observer_path),
    )
    receipt = json.loads(result_path.read_text(encoding="utf-8"))
    result = receipt["migration_result"]
    assert result["applied_migrations"] == expected
    assert receipt["recovery_completion"]["status"] == "committed"
    assert receipt["writer_fence_release"]["phase"] == "released"
    after = result["postflight"]
    assert not after["pending_migrations"]
    # The inventory protects identity_key as a column digest. The native
    # preservation contract compares those values without revealing them.
    scope = {str(tenant) for tenant in tenants}
    for evidence in (plan, after):
        actual = evidence["tables"]["generic_instance"]["rows"]
        assert {
            (row["identity"]["tenant_id"], row["identity"]["euid"])
            for row in actual
            if row["identity"]["tenant_id"] in scope
        } == identities
