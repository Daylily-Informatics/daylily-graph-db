"""Version labels never waive physical source or recovery-family evidence."""

from copy import deepcopy

import pytest

from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.recovery import build_recovery_family
from daylily_tapdb.backup.source_contract import (
    capture_source_contract,
    contract_hash,
    source_contract_descriptor,
    validate_source_contract,
    verify_source_contract,
)
from daylily_tapdb.identity_inventory import seal_receipt
from tests.test_identity_inventory import snapshot
from tests.test_recovery_floor import TARGET, inventory


@pytest.fixture
def captures(monkeypatch):
    sequence = inventory()
    identity = seal_receipt(
        {
            **snapshot(),
            "schema_name": TARGET["schema_name"],
            "target": TARGET,
            "physical_target": dict(sequence["physical_target"]),
        }
    )
    monkeypatch.setattr(
        "daylily_tapdb.identity_inventory.capture_identity_inventory",
        lambda *_a, **_k: identity,
    )
    monkeypatch.setattr(
        "daylily_tapdb.sequences.capture_sequence_inventory", lambda *_a, **_k: sequence
    )
    return identity, sequence


def _capture():
    return capture_source_contract(
        object(),
        schema_name=TARGET["schema_name"],
        target=TARGET,
        source_version="9.0.9",
    )


def test_source_contract_binds_inventories_without_raw_rows_in_descriptor(captures):
    result = _capture()
    validate_source_contract(result)
    verify_source_contract(result, deepcopy(result))
    assert result["source_version_evidence"] == "operator_declared"
    descriptor = source_contract_descriptor(result)
    assert descriptor["identity_inventory_sha256"] == captures[0]["sha256"]
    assert descriptor["sequence_inventory_sha256"] == captures[1]["sha256"]
    assert descriptor["identity_asset"] == "identity-inventory.json"
    assert "identity_inventory" not in descriptor
    assert "sequence_inventory" not in descriptor


@pytest.mark.parametrize("version", ["", "latest", "9", "9.0", "Bloom9.0.0", "9.0.9 "])
def test_source_version_is_exact_and_never_inferred(version):
    with pytest.raises(BackupVerificationError, match="explicit exact version"):
        capture_source_contract(
            object(),
            schema_name=TARGET["schema_name"],
            target=TARGET,
            source_version=version,
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "format",
        "checksum",
        "provenance",
        "version",
        "identity",
        "sequence",
        "target",
        "physical",
        "behind",
    ],
)
def test_source_contract_rejects_invalid_evidence(captures, mutation):
    result = deepcopy(_capture())
    if mutation == "format":
        result["schema_version"] = "unsupported"
    elif mutation == "checksum":
        result["sha256"] = "changed"
    elif mutation == "provenance":
        result["source_version_evidence"] = "inferred_from_application"
    elif mutation == "version":
        result["source_version"] = "unknown"
    elif mutation == "identity":
        result["identity_inventory"] = None
    elif mutation == "sequence":
        result["sequence_inventory"] = None
    elif mutation == "target":
        result["identity_inventory"]["target"] = dict(
            TARGET, config_identity="/different/explicit.yaml"
        )
        result["identity_inventory"] = seal_receipt(result["identity_inventory"])
    elif mutation == "physical":
        result["identity_inventory"]["physical_target"]["database_oid"] += 1
        result["identity_inventory"] = seal_receipt(result["identity_inventory"])
    else:
        result["sequence_inventory"]["sequences"][0]["assigned_floor"] = 50
        result["sequence_inventory"] = seal_receipt(result["sequence_inventory"])
    if mutation != "checksum":
        result["sha256"] = contract_hash(result)
    with pytest.raises(BackupVerificationError):
        validate_source_contract(result)


def test_shared_identity_verification_failure_is_blocking(captures, monkeypatch):
    result = _capture()
    monkeypatch.setattr(
        "daylily_tapdb.identity_inventory.verify_identity_inventory",
        lambda *_a: {"ok": False},
    )
    with pytest.raises(BackupVerificationError, match="does not verify"):
        validate_source_contract(result)


def test_changed_valid_source_contract_requires_fresh_review(captures):
    expected = _capture()
    actual = dict(expected, source_version="9.1.0")
    actual["sha256"] = contract_hash(actual)
    with pytest.raises(BackupVerificationError, match="no longer matches"):
        verify_source_contract(expected, actual)


def test_source_family_is_preserved_in_descriptor(captures, tmp_path):
    family = build_recovery_family(
        family_id="aaaaaaaa-2222-4333-8444-555555555555",
        origin_inventory=captures[1],
        receipts_dirs=[tmp_path],
    )
    result = capture_source_contract(
        object(),
        schema_name=TARGET["schema_name"],
        target=TARGET,
        source_version="9.0.9",
        recovery_family=family,
    )
    validate_source_contract(result)
    assert source_contract_descriptor(result)["recovery_family"] == family


def test_capture_must_use_the_reviewed_physical_target_and_sequence_mappings(captures):
    from daylily_tapdb.backup import service

    source = _capture()
    cfg = {**TARGET, "config_path": TARGET["config_identity"]}
    bound = service._source_contract_config(cfg, source)
    assert (
        bound["sequence_mappings"] == source["sequence_inventory"]["sequence_mappings"]
    )
    assert "sequence_mappings" not in cfg
    for key, value in (
        ("database", "replacement"),
        ("config_path", "/test/other.yaml"),
        ("server_port", 5433),
    ):
        with pytest.raises(
            BackupVerificationError, match="different configured target"
        ):
            service._source_contract_config({**cfg, key: value}, source)
    with pytest.raises(BackupVerificationError, match="conflicting sequence mappings"):
        service._source_contract_config(
            {**cfg, "sequence_mappings": {"other_seq": []}}, source
        )


def test_fenced_restore_requires_the_reviewed_source_and_destination_journals(
    captures, tmp_path
):
    from daylily_tapdb.backup import service, verify
    from daylily_tapdb.backup.recovery import source_recovery_state

    cfg = {**TARGET, "config_path": TARGET["config_identity"]}
    settings = {"config_dir": str(tmp_path)}
    destination = service.receipts_directory(settings)
    destination.mkdir(parents=True)
    origin = tmp_path / "original"
    origin.mkdir()
    family = build_recovery_family(
        family_id="aaaaaaaa-2222-4333-8444-555555555555",
        origin_inventory=captures[1],
        receipts_dirs=[origin, destination],
    )
    source = capture_source_contract(
        object(),
        schema_name=TARGET["schema_name"],
        target=TARGET,
        source_version="9.0.9",
        recovery_family=family,
    )
    assert service._backup_recovery_family(settings, source, family) == family
    with pytest.raises(BackupVerificationError, match="unchanged recovery family"):
        service._backup_recovery_family(settings, source, None)

    def evidence(**changes):
        return verify._recovery_plan_evidence(
            cfg,
            settings,
            target_database="replacement",
            target_schema=TARGET["schema_name"],
            recovery_source={
                "purpose": "fenced_source_recovery",
                "source_contract": source,
                "source_receipts_dir": str(origin),
                "recovery_family": family,
                **changes,
            },
            writer_fence=None,
        )

    assert (
        evidence()["source_state_sha256"]
        == source_recovery_state(origin, target=TARGET)["state_sha256"]
    )
    with pytest.raises(
        BackupVerificationError, match="unchanged source recovery family"
    ):
        evidence(recovery_family=None)
    with pytest.raises(BackupVerificationError, match="source_receipts_dir"):
        evidence(source_receipts_dir=None)
    with pytest.raises(BackupVerificationError, match="outside the explicit"):
        evidence(source_receipts_dir=str(tmp_path))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("target", "explicitly named target_database"),
        ("authority", "explicit recovery_source"),
        ("inventory", "complete source contract"),
        ("source", "complete source contract"),
        ("schema", "exact source schema"),
        ("family", "exact recovery family"),
        ("fence", "verified writer fence"),
        ("purpose", "unknown recovery purpose"),
    ],
)
def test_restore_apply_refuses_missing_authority_before_opening_an_import(
    captures, tmp_path, monkeypatch, change, reason
):
    from types import SimpleNamespace

    from daylily_tapdb.backup import service, verify

    cfg = {**TARGET, "config_path": TARGET["config_identity"]}
    settings = {
        "storage_uri": (tmp_path / "store").as_uri(),
        "config_dir": str(tmp_path),
    }
    stage = verify.RestorePlan(
        backup_id="prior",
        mode=verify.MODE_ISOLATED,
        target_database="replacement",
        target_schema=TARGET["schema_name"],
        source_schema="different" if change == "schema" else TARGET["schema_name"],
        source_label=None,
        required_confirm_target="",
        plan_fingerprint="reviewed",
    )
    source = _capture()
    manifest = SimpleNamespace(
        sequence_inventory=None
        if change == "inventory"
        else source["sequence_inventory"],
        source_contract=None if change == "source" else source,
    )
    monkeypatch.setattr(verify, "plan_restore", lambda *a, **kw: stage)
    monkeypatch.setattr(service, "find_backup_prefix", lambda *a: "prior")
    monkeypatch.setattr(service, "_load_manifest", lambda *a: manifest)
    authority = {"purpose": "isolated_rehearsal"}
    if change == "family":
        authority["recovery_family"] = {}
    elif change == "fence":
        authority["purpose"] = "fenced_source_recovery"
    elif change == "purpose":
        authority["purpose"] = "backup_only"
    with pytest.raises(BackupVerificationError, match=reason):
        verify.restore_backup(
            cfg,
            settings,
            backup_id=stage.backup_id,
            options=verify.RestoreOptions(
                target_database=None if change == "target" else stage.target_database
            ),
            recovery_source=None if change == "authority" else authority,
        )
    assert not service.receipts_directory(settings).exists()


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (None, None),
        ("scope", "scope"),
        ("revoked", "issuance_profile"),
        ("missing_registry", "issuance_profile"),
        ("empty_without_registry", "issuance_profile"),
        ("missing_prefix", "sample"),
        ("missing_site", "LX"),
        ("unknown_format", "TPX"),
    ],
)
def test_versioned_restore_authorizes_current_roles_without_reissuing_history(
    versioned_issuance_config, change, expected
):
    from types import SimpleNamespace

    from daylily_tapdb.backup import service, verify

    cfg = versioned_issuance_config
    governance = service._governance_block(cfg)
    assert governance["issuance_profile"]["registry_revision"] == "approved-revision"
    historic = {"euid_prefix": "TPX", "euid_spec_version": "1.0.1"}
    current = {
        "euid_prefix": "LX",
        "euid_spec_version": "2.0.0",
        "euid_site": "LAB",
        "euid_registry_revision": "original-revision",
    }
    manifest = SimpleNamespace(
        governance=governance,
        representative_objects=[historic, current],
    )
    if change == "scope":
        governance["domain_code"] = "T"
    elif change == "revoked":
        cfg["governance_authorization"] = {}
    elif change == "missing_registry":
        del cfg["prefix_ownership_registry_path"]
    elif change == "empty_without_registry":
        manifest.representative_objects.clear()
        del cfg["domain_registry_path"]
    elif change == "missing_prefix":
        del current["euid_prefix"]
    elif change == "missing_site":
        del current["euid_site"]
    elif change == "unknown_format":
        historic["euid_spec_version"] = None

    check = verify._check_prefix_claimability(cfg, manifest)
    if expected is None:
        assert check.status == "pass", check.detail
    else:
        assert check.failed and expected in check.data["unclaimable"]
        assert verify._check_prefix_claimability(
            cfg, manifest, allow_unclaimable=True
        ).failed
