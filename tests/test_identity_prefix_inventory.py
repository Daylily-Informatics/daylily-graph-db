"""Native prefix discovery on archived targets and retained allocator journals."""

import json
from uuid import uuid4

import pytest
from cli_core_yo.app import run

from daylily_tapdb.backup.receipts import write_receipt
from daylily_tapdb.backup.recovery import build_recovery_family
from daylily_tapdb.backup.source_contract import source_contract_from_capture
from daylily_tapdb.cli.spec import spec
from daylily_tapdb.identity_inventory import (
    LEGACY_INVENTORY_VERSION,
    IdentityInventoryError,
    seal_receipt,
)
from daylily_tapdb.identity_prefix_inventory import (
    project_prefix_from_evidence,
    project_source_contract_prefix,
)
from tests.test_identity_inventory import snapshot
from tests.test_recovery_floor import ACTOR, TARGET, inventory


@pytest.fixture
def archive(tmp_path):
    original = inventory(name="lx_instance_seq")
    physical = original["physical_target"]
    source = source_contract_from_capture(
        identity_inventory=seal_receipt(
            dict(
                snapshot(),
                schema_version=LEGACY_INVENTORY_VERSION,
                target=TARGET,
                schema_name=TARGET["schema_name"],
                physical_target=physical,
            )
        ),
        sequence_inventory=original,
        source_version="10.1.11",
    )
    copy = seal_receipt(
        dict(
            original,
            target=dict(TARGET, database="explicit_recovery_copy"),
            physical_target=dict(
                physical, database="explicit_recovery_copy", database_oid=124
            ),
        )
    )
    journal = tmp_path.resolve() / "recovery"
    journal.mkdir()
    family = build_recovery_family(
        family_id=str(uuid4()), origin_inventory=copy, receipts_dirs=[journal]
    )
    result = {
        "status": "copy_created_source_remains_fenced",
        "completed_at": "2026-12-13T00:00:00Z",
        "fingerprint": {
            "source": physical["database"],
            "source_oid": physical["database_oid"],
            "source_physical": physical,
            "source_contract_sha256": source["sha256"],
            "target": copy["target"]["database"],
            "acceptance_reference": "copy-accepted",
        },
        "copied_database": {"datname": "explicit_recovery_copy", "oid": 124},
        "final_database_gates": {
            physical["database"]: {
                "datname": physical["database"],
                "oid": physical["database_oid"],
                "datallowconn": False,
            }
        },
    }
    return dict(
        evidence_kind="archived_source_contract",
        evidence=source,
        evidence_path=tmp_path / "source.json",
        archive_result=result,
        archive_result_path=tmp_path / "copy.json",
        recovery_family=family,
        recovery_family_path=tmp_path / "family.json",
        prefix="LX",
    )


def test_offline_cli_projects_the_supplied_recovery_family(archive, tmp_path, capsys):
    args = [
        "--json",
        "db",
        "identity",
        "prefix-from-evidence",
        "--evidence-kind",
        archive["evidence_kind"],
        "--prefix",
        archive["prefix"],
        "--receipt",
        str(tmp_path / "projected.json"),
    ]
    for key in ("evidence", "archive_result", "recovery_family"):
        path = archive[f"{key}_path"]
        path.write_text(json.dumps(archive[key]), encoding="utf-8")
        args.extend(["--" + key.replace("_", "-"), str(path)])
    assert run(spec, args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["has_database_use"]
    assert report["native_sequences"][0]["name"] == "lx_instance_seq"
    assert run(spec, args) == 2
    failure = capsys.readouterr()
    assert not failure.out
    assert "absolute new file" in json.loads(failure.err)["error"]["message"]


def test_archived_projection_separates_database_use_and_retained_copy_reservations(
    archive,
):
    family = archive["recovery_family"]
    directory = family["receipts_dirs"][0]
    floor = {"name": "sa_instance_seq", "value": 25, "source": "retained"}
    copied = family["origin"]["target"]
    for named in (dict(TARGET, domain_code="T"), dict(TARGET, database="unrelated")):
        write_receipt(
            directory,
            operation="sequence_advance",
            actor=ACTOR,
            status="succeeded",
            detail={"target": named, "floors": [floor]},
        )
    retained = write_receipt(
        directory,
        operation="sequence_advance",
        actor=ACTOR,
        status="succeeded",
        detail={
            "target": copied,
            "recovery_family": family,
            "sequence_inventory": archive["evidence"]["sequence_inventory"],
            "allocation_reservation": {"floors": [floor]},
        },
    )
    report = project_prefix_from_evidence(**archive)
    assert report["has_database_use"]
    assert report["domain_code"] == TARGET["domain_code"]
    assert report["native_sequences"][0]["name"] == "lx_instance_seq"
    assert report["provenance"]["recovery_family_origin"] == family["origin"]
    reservation = project_prefix_from_evidence(**dict(archive, prefix="SA"))
    assert not reservation["has_database_use"]
    assert reservation["has_journal_reservations"]
    journal = reservation["allocation_journals"][0]
    assert len(journal["consumed_receipts"]) == 3
    assert [entry["receipt_id"] for entry in journal["reservations"]] == [
        retained.receipt_id
    ]
    assert journal["reservations"][0]["floors"] == [floor]


@pytest.mark.parametrize(
    "changed",
    [
        "gate",
        "copy",
        "completion",
        "journal",
        "unknown_kind",
        "missing_source_path",
        "family",
    ],
)
def test_archived_projection_requires_the_exact_fenced_source_and_its_copy(
    archive, changed
):
    result = archive["archive_result"]
    if changed == "gate":
        result["final_database_gates"][TARGET["database"]]["datallowconn"] = True
    elif changed == "copy":
        result["copied_database"]["oid"] += 1
    elif changed == "completion":
        del result["completed_at"]
    elif changed == "journal":
        archive["recovery_family"]["receipts_dirs"][0] += "-missing"
    elif changed == "unknown_kind":
        archive["evidence_kind"] = "unscoped"
    elif changed == "missing_source_path":
        archive["evidence_path"] = "relative.json"
    else:
        del archive["recovery_family"]
    with pytest.raises(IdentityInventoryError):
        project_prefix_from_evidence(**archive)


def test_census_observation_is_not_historical_absence(tmp_path):
    census = seal_receipt(
        dict(
            schema_version="tapdb-principal-census/v1",
            target=TARGET,
            physical_target=inventory()["physical_target"],
            authenticated_operator={"observed_at": "2026-12-13T00:00:00Z"},
            schemas=[],
            objects=[],
        )
    )
    args = dict(
        evidence_kind="catalog_schema_absent",
        evidence=census,
        evidence_path=tmp_path / "census.json",
        prefix="SA",
    )
    report = project_prefix_from_evidence(**args)
    assert report["schema_present"] is False
    assert report["historical_allocation_claim"] == "not_established_by_schema_absence"
    with pytest.raises(IdentityInventoryError, match="cannot include"):
        project_prefix_from_evidence(**args, recovery_family={})
    census["schemas"].append(TARGET["schema_name"])
    with pytest.raises(IdentityInventoryError, match="absent"):
        project_prefix_from_evidence(**args)


def test_projection_rejects_incomplete_or_cross_target_evidence(archive):
    source = archive["evidence"]
    with pytest.raises(IdentityInventoryError, match="prefix"):
        project_source_contract_prefix(source, prefix="L1")
    with pytest.raises(IdentityInventoryError, match="full row"):
        project_source_contract_prefix(dict(source, identity_inventory={}), prefix="LX")
    original = source["sequence_inventory"]
    other = dict(original, target=dict(TARGET, database="different"))
    with pytest.raises(IdentityInventoryError, match="different targets"):
        project_source_contract_prefix(
            dict(source, sequence_inventory=other), prefix="LX"
        )


def test_incomplete_archive_cannot_imply_prefix_absence(archive):
    source = archive["evidence"]
    identity = source["identity_inventory"]
    with pytest.raises(IdentityInventoryError, match="native source contract"):
        project_source_contract_prefix(identity, prefix="LX")
    with pytest.raises(IdentityInventoryError, match="native sequence inventory"):
        project_source_contract_prefix(
            dict(source, sequence_inventory=None), prefix="LX"
        )
    with pytest.raises(IdentityInventoryError, match="no table coverage"):
        project_source_contract_prefix(
            dict(source, identity_inventory=dict(identity, tables=None)), prefix="LX"
        )
    table = identity["tables"]["history"]
    table["columns"].append({"name": "euid"})
    with pytest.raises(IdentityInventoryError, match="canonical identity fields"):
        project_source_contract_prefix(source, prefix="LX")
    del table["rows"]
    with pytest.raises(IdentityInventoryError, match="lacks full rows for history"):
        project_source_contract_prefix(source, prefix="LX")
