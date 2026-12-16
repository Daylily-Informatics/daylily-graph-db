"""TapDB 19 operator and checkpoint contract."""

from uuid import uuid4

import pytest

from daylily_tapdb.migration19 import RecoveryError, adopt, journal, scope
from daylily_tapdb.migration19.engine import Migration, stages
from daylily_tapdb.migration19.schema import index_changes
from daylily_tapdb.migration19.state import FORMAT
from daylily_tapdb.runtime_catalog_contract import _asset_path
from daylily_tapdb.security_context import Attribution


@pytest.fixture
def recovery(tmp_path):
    family = str(uuid4())
    path = tmp_path / "family.sqlite"
    member = {
        "target": {"database": "archive"},
        "physical_target": {"database_oid": 13},
    }
    document = {
        "family_id": family,
        "format": FORMAT,
        "source_release": "18.0.9",
        "positions": {str(tmp_path / "closed"): "end"},
        "pending": {},
        "member": member,
        "members": [member],
        "authorization": "outgoing operator",
        "issuer": {"version": 1, "mode": "canonical"},
        "historical_roles": {
            "backup_id": "original",
            "source_contract": "original",
            "retained_core": {},
        },
        "floors": [{"name": "counter", "value": 15}, {"name": "counter", "value": 30}],
        "definitions": [
            {
                "name": "counter",
                "increment_by": 1,
                "min_value": 1,
                "max_value": 10000,
                "start_value": 1,
                "cache_size": 10,
                "cycle": False,
            }
        ],
    }
    adopt(path, document, actor="owner")
    return path, family, document


def test_scopes():
    assert scope(skip_internal_update=False, internal_update_only=False) == "both"
    assert stages("both", True) == [
        "target_quarantine",
        "source_quarantine",
        "export",
        "import",
        "allocators",
        "sql",
        "issuance_plan",
        "issuance",
        "binding",
    ]
    assert "sql" not in stages("transfer", False)
    assert stages("internal", False) == [
        "target_quarantine",
        "backup",
        "allocators",
        "sql",
        "binding",
    ]
    with pytest.raises(RecoveryError):
        scope(skip_internal_update=True, internal_update_only=True)
    with pytest.raises(RecoveryError):
        stages("transfer", True)


def test_legacy_or_pending_handoff_is_not_a_checkpoint(recovery, tmp_path):
    path, _, doc = recovery
    with pytest.raises(RecoveryError):
        adopt(tmp_path / "new", {"schema_version": "18"}, actor="owner")
    with pytest.raises(RecoveryError):
        adopt(tmp_path / "new", {**doc, "pending": {"held": True}}, actor="owner")
    with pytest.raises(FileExistsError):
        adopt(path, doc, actor="owner")


def test_only_bound_path_can_replace_restore_config(recovery, monkeypatch, tmp_path):
    from daylily_tapdb import runtime_principal

    _, family, doc = recovery
    target = {
        "database": "archive",
        "config_path": str(tmp_path / "runtime.yaml"),
        "user": "client",
        "issuance_profile": doc["issuer"],
    }
    monkeypatch.setattr(runtime_principal, "_target", lambda cfg: cfg)
    binding = {
        "format": "tapdb-runtime-principal/v1",
        "operation": "bind",
        "status": "applied",
        "target": target,
        "scope": {"config_identity": target["config_path"]},
        "plan_sha256": "bound",
    }
    path = tmp_path / "adopted"
    with pytest.raises(RecoveryError):
        adopt(
            path,
            doc,
            actor="owner",
            binding=binding,
            cfg={**target, "database": "foreign"},
        )
    member = adopt(path, doc, actor="owner", binding=binding, cfg=target)
    assert member["physical_target"] == doc["member"]["physical_target"]
    with journal(path, family, "owner", write=False) as log:
        assert log.member_position(doc["member"]) is not None
        assert (
            log.current().member["target"]["config_identity"] == target["config_path"]
        )


def test_failed_reservations_survive_host_replacement(recovery):
    path, family, _ = recovery
    op = str(uuid4())
    with journal(path, family, "owner", write=True) as log:
        assert log.current().floors == {"counter": 30}
        log.start(op, {}, generation=0)
        attempt = log.intent(op, "allocators", generation=1)
        log.reserve(
            op,
            "allocators",
            attempt=attempt,
            sequences=[],
            floors=[{"name": "counter", "value": 49}],
        )
    with journal(path, family, "operator", write=True) as log:
        with pytest.raises(RecoveryError):
            log.start(str(uuid4()), {}, generation=log.current().generation)
        with pytest.raises(RecoveryError):
            log.retry(op, "allocators", attempt + 1, resolution="wrong attempt")
        log.retry(op, "allocators", attempt, resolution="owner rollback disposition")
        new = log.intent(op, "allocators", generation=log.current().generation)
        with pytest.raises(RecoveryError):
            log.finish(op, "allocators", {}, attempt=attempt)
        log.finish(op, "allocators", {}, attempt=new, terminal=True)
        assert log.current().floors["counter"] == 49
        with pytest.raises(RecoveryError):
            log.start(str(uuid4()), {}, generation=0)


@pytest.mark.parametrize("count", [10, 10_000])
def test_history_size_does_not_add_receipt_reads(recovery, count, monkeypatch):
    path, family, _ = recovery
    from daylily_tapdb.backup import receipts

    def forbidden(*args, **kwargs):
        pytest.fail("closed archive read")

    monkeypatch.setattr(receipts, "_receipt_paths", forbidden)
    monkeypatch.setattr(receipts, "read_journal", forbidden)
    with journal(path, family, "owner", write=True) as log:
        with log.db:
            log.db.execute("BEGIN")
            log.db.executemany(
                "INSERT INTO events VALUES (?,?, 'sql','committed','owner','then','invalid')",
                [(i, str(uuid4())) for i in range(1, count + 1)],
            )
            log.db.execute("UPDATE current SET generation=?", (count,))
        op = str(uuid4())
        log.start(op, {"mode": "both"}, generation=count)
        attempt = log.intent(op, "export", generation=count + 1)
        log.finish(op, "export", {"archive": "selected"}, attempt=attempt)
        assert log.results(op) == {"export": {"archive": "selected"}}
        assert len(log.events(op)) == 3


def test_resume_skips_committed_import_and_waits_for_approval(
    recovery, tmp_path, monkeypatch
):
    path, family, doc = recovery
    op = str(uuid4())
    plan = {
        "stages": stages("both", True),
        "requires_acceptance": "2.0.0",
        "destination": doc["member"],
        "previous_issuer": doc["issuer"],
        "target_issuer": {"version": 2},
    }
    actor = Attribution("human", "operator", "owner", "migration", str(uuid4()), op)
    executed = []
    with journal(path, family, "owner", write=True) as log:
        log.start(op, plan, generation=0)
        for stage in plan["stages"][:4]:
            attempt = log.intent(op, stage, generation=log.current().generation)
            log.finish(op, stage, {}, attempt=attempt)
        runner = Migration(
            log=log,
            target=None,
            source=None,
            attribution=actor,
            work=tmp_path,
            mode="internal",
        )
        runner.mode = "both"
        monkeypatch.setattr(runner, "_match", lambda _: None)
        monkeypatch.setattr(
            runner, "_execute", lambda _, stage, *args: executed.append(stage) or {}
        )
        assert runner.run(plan, resume=True)["status"] == "awaiting_approval"
        assert executed == ["allocators", "sql", "issuance_plan"]
        with pytest.raises(RecoveryError):
            runner.run(plan, resume=True, acceptance="wrong")
        result = runner.run(plan, resume=True, acceptance="2.0.0")
        assert result["status"] == "completed"
        assert result["previous_issuer"] == doc["issuer"]
        assert executed == ["allocators", "sql", "issuance_plan", "issuance", "binding"]
        assert log.current().active is None


def test_index_comparison_uses_definition_including_same_name():
    name = "idx_generic_instance_singleton_global"

    class Catalog:
        def execute(self, query, params):
            return self

        def mappings(self):
            return [
                {
                    "name": name,
                    "relation": "generic_instance",
                    "usable": True,
                    "ddl": self.ddl,
                }
            ]

    catalog = Catalog()
    fresh = _asset_path("tapdb_schema.sql").read_text()
    catalog.ddl = (
        f"CREATE UNIQUE INDEX {name} ON managed.generic_instance USING btree "
        "(domain_code, issuer_app_code, template_uid) WHERE ((is_singleton = true) AND (tenant_id IS NULL))"
    )
    assert name not in index_changes(catalog, "managed", fresh)
    catalog.ddl = catalog.ddl.replace("tenant_id IS NULL", "tenant_id IS NOT NULL")
    assert index_changes(catalog, "managed", fresh)[name].startswith("DROP INDEX")
