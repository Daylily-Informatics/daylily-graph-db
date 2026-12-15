"""Source admission is separate from target writer authority."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from daylily_tapdb import community_observer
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
