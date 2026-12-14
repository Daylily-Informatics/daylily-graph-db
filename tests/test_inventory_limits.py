"""Resource-policy regressions without database deployment or migration."""

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from daylily_tapdb import identity_inventory as inv
from daylily_tapdb.backup.service import _source_contract_config, inventory_target
from daylily_tapdb.cli import identity as cli
from daylily_tapdb.migration_identity import write_json_receipt
from tests.test_identity_inventory import snapshot


@pytest.fixture
def capture(monkeypatch):
    original = snapshot()
    table = deepcopy(original["tables"]["history"])
    table["primary_key"] = ["id"]
    table["columns"] = [{"name": "id"}]
    table["immutable_columns"] = ["id"]
    for key in ("rows", "row_count", "content_sha256"):
        table.pop(key)
    monkeypatch.setattr(inv, "require_snapshot", lambda connection: None)
    monkeypatch.setattr(inv, "physical_target", lambda *a: original["physical_target"])
    monkeypatch.setattr(
        inv, "catalog_tables", lambda *a: [{"kind": "r", "name": "history"}]
    )
    monkeypatch.setattr(inv, "_metadata", lambda *a, **kw: deepcopy(table))

    def run(values, limits, *, keyed=True, key_columns=("id",), **options):
        table["primary_key"] = list(key_columns) if keyed else []

        class Cursor:
            closed = False

            def __iter__(self):
                for row in values:
                    yield (row if isinstance(row, str) else inv.canonical_json(row),)

            def close(self):
                self.closed = True

        cursor = Cursor()
        connection = SimpleNamespace(execute=lambda *a, **kw: cursor)
        return cursor, lambda: inv._capture_identity_inventory(
            connection,
            schema_name="inventory",
            target=dict(original["target"], **options),
            limits=limits,
        )

    return run


@pytest.mark.parametrize(
    "limits",
    [
        {"max_rows": 0},
        {"max_row_bytes": True},
        {"max_receipt_bytes": "512MiB"},
        {"unknown": 1},
        {"max_rows": 2**63},
    ],
)
def test_invalid_resource_policy_fails_before_capture(limits):
    with pytest.raises(inv.IdentityInventoryError):
        inv.InventoryLimits.parse(limits)


@pytest.mark.parametrize("name", ["max_rows", "max_row_bytes", "max_receipt_bytes"])
def test_selected_limit_failure_is_structured_and_closes_cursor(capture, name):
    cursor, run = capture(
        [{"id": "first", "private": "DO_NOT_DISCLOSE"}, {"id": "second"}], {name: 1}
    )
    with pytest.raises(inv.InventoryLimitExceededError) as caught:
        run()
    detail = caught.value.diagnostics
    assert detail["table"] == "history" and detail["phase"] == "identity.capture"
    assert detail["limit_name"] == name and detail["configured_value"] == 1
    assert detail["attempted_value"] > 1 and detail["processed_rows"] >= 0
    assert "DO_NOT_DISCLOSE" not in str(caught.value)
    assert cursor.closed


def test_unkeyed_duplicate_rows_account_for_count_growth_at_limit(capture):
    identical = [{"name": "same"}] * 10
    _, nine = capture(identical[:9], {}, keyed=False)
    size = nine()["usage"]["evidence_bytes"]
    cursor, run = capture(identical, {"max_receipt_bytes": size}, keyed=False)
    with pytest.raises(inv.InventoryLimitExceededError) as caught:
        run()
    assert cursor.closed
    assert caught.value.diagnostics["processed_rows"] == 9
    assert caught.value.diagnostics["attempted_bytes"] == size + 1
    _, ten = capture(identical, {"max_receipt_bytes": size + 1}, keyed=False)
    result = ten()
    assert result["usage"]["rows"] == 10
    assert result["usage"]["evidence_bytes"] == size + 1
    assert inv.verify_identity_inventory(result, result)["ok"]


def test_keyed_duplicate_rows_are_an_error_and_never_collapse(capture):
    cursor, run = capture([{"id": 7}, {"id": 7}], None)
    with pytest.raises(inv.IdentityInventoryError, match="Duplicate primary-key"):
        run()
    assert cursor.closed


def test_unreviewed_evidence_version_and_missing_compact_source_fail(capture):
    from daylily_tapdb.audit_inventory import MODE

    _, unsupported = capture([], None, inventory_evidence_version="unknown")
    with pytest.raises(inv.IdentityInventoryError, match="Unsupported identity"):
        unsupported()
    _, missing = capture([], None, inventory_mode=MODE)
    with pytest.raises(inv.IdentityInventoryError, match="requires audit_log"):
        missing()


def test_complete_capture_above_original_128mib_roundtrips(capture, tmp_path):
    # Text primary keys are fixture data, not invented TapDB/Meridian EUIDs.
    rows = ({"id": ("x" * 65536) + str(index)} for index in range(2050))
    cursor, run = capture(rows, {"max_receipt_bytes": 160 * 1024 * 1024})
    receipt = run()
    assert cursor.closed and receipt["usage"]["rows"] == 2050
    assert receipt["usage"]["evidence_bytes"] > 128 * 1024 * 1024
    assert inv.verify_identity_inventory(receipt, receipt)["ok"]
    path = tmp_path / "large-inventory.json"
    write_json_receipt(path, receipt)
    with path.open() as handle:
        restored = json.load(handle)
    assert restored["sha256"] == receipt["sha256"]
    assert restored["limits"] == receipt["limits"]
    assert len(restored["tables"]["history"]["rows"]) == 2050
    path.unlink()


def test_receipt_policy_is_retained_and_conflicting_config_rejected(
    capture, monkeypatch
):
    _, run = capture([{"id": "source"}], {"max_receipt_bytes": 256 * 1024 * 1024})
    original = run()
    target = inv.with_inventory_limits(original["target"], original)
    assert target["inventory_limits"] == original["limits"]
    assert inv.validate_target(target, "inventory") == original["target"]
    with pytest.raises(inv.IdentityInventoryError, match="differ"):
        inv.with_inventory_limits(
            dict(target, inventory_limits={"max_rows": 1}), original
        )
    invalid = deepcopy(original)
    invalid["usage"]["evidence_bytes"] -= 1
    invalid = inv.seal_receipt(invalid)
    with pytest.raises(inv.IdentityInventoryError, match="usage"):
        inv.verify_identity_inventory(original, invalid)
    from daylily_tapdb.backup import source_contract

    monkeypatch.setattr(source_contract, "validate_source_contract", lambda *a: None)
    cfg = dict(original["target"], config_path=original["target"]["config_identity"])
    contract = {
        "identity_inventory": original,
        "sequence_inventory": {"sequence_mappings": {}},
    }
    resolved = _source_contract_config(cfg, contract)
    assert inventory_target(resolved)["inventory_limits"] == original["limits"]
    monkeypatch.setattr(cli, "get_db_config", lambda: resolved)
    assert cli._resolve()[1]["inventory_limits"] == original["limits"]


def test_decimal_evidence_is_distinct_from_a_string_in_nested_json(capture):
    _, numbers = capture([{"id": "one", "evidence": [1.25]}], None)
    _, strings = capture([{"id": "one", "evidence": ["1.25"]}], None)
    first, second = numbers(), strings()
    assert first["schema_version"] == inv.INVENTORY_VERSION
    assert (
        first["tables"]["history"]["content_sha256"]
        != second["tables"]["history"]["content_sha256"]
    )
    legacy = dict(first, schema_version=inv.LEGACY_INVENTORY_VERSION)
    target = inv.with_inventory_limits(first["target"], legacy)
    assert target["inventory_evidence_version"] == inv.LEGACY_INVENTORY_VERSION
    resolved = inventory_target(dict(target, config_path=target["config_identity"]))
    assert resolved["inventory_evidence_version"] == inv.LEGACY_INVENTORY_VERSION
    _, historic = capture(
        [{"id": "one", "evidence": [1.25]}],
        None,
        inventory_evidence_version=resolved["inventory_evidence_version"],
    )
    assert (
        historic()["tables"]["history"]["content_sha256"]
        == (second["tables"]["history"]["content_sha256"])
    )
    with pytest.raises(inv.IdentityInventoryError, match="receipt format"):
        inv.verify_identity_inventory(first, legacy)


def test_streamed_row_and_column_hashes_retain_canonical_json_types(capture):
    rows = [
        {"id": index, 'quoted"key': [value], "category": "α", "deleted": None}
        for index, value in enumerate((1.25, 1.25, "1.25", True, 1))
    ]
    _, run = capture(rows, None)
    evidence = run()["tables"]["history"]["rows"]
    for values in rows:
        row = evidence[inv.content_hash([values["id"]])]
        assert row["sha256"] == inv.content_hash(values)
        assert row["columns"] == {
            column: inv.content_hash(value) for column, value in values.items()
        }
        assert row["identity"] == {"id": values["id"], "category": "α"}


def test_canonical_inventory_bytes_and_digests_match_the_wire_format(capture):
    def digest(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def canonical(value):
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

    # Preserve numeric scale and distinguish adjacent equal-looking JSON
    # scalars, including the composite primary key in its declared order.
    tokens = ("1.200", '"1.200"', "true", "1", "false", "0", "null")
    raw = [
        '{"id": ' + token + ', "category": "α", "é": [{"v": ' + token + "}]} "
        for token in tokens
    ]
    _, run = capture(raw, {}, key_columns=("id", "category"))
    inventory = run()
    expected = {}
    for token in tokens:
        key = digest("[" + token + ',"α"]')
        nested = '[{"v":' + token + "}]"
        expected[key] = {
            "sha256": digest('{"category":"α","id":' + token + ',"é":' + nested + "}"),
            "count": 1,
            "columns": {
                "category": digest('"α"'),
                "id": digest(token),
                "é": digest(nested),
            },
            "identity": {"category": "α", "id": json.loads(token, parse_float=str)},
        }
    table = inventory["tables"]["history"]
    assert table["rows"] == expected
    assert table["content_sha256"] == digest(canonical(expected))
    unsigned = {key: value for key, value in inventory.items() if key != "sha256"}
    assert inventory["sha256"] == digest(canonical(unsigned))
    contract = {"identity_inventory": inventory, "source_version": "15.0.0"}
    assert inv.content_hash(contract) == digest(canonical(contract))
    assert inventory["usage"] == {
        "rows": len(tokens),
        "largest_source_row_bytes": max(len(row.encode("utf-8")) for row in raw),
        "evidence_bytes": sum(
            len(key) + len(canonical(row).encode("utf-8"))
            for key, row in expected.items()
        ),
    }


def test_loaded_rows_share_repeated_text_but_remain_independent(capture):
    _, run = capture(
        [
            {"id": index, "category": "retained category", "type": ["object"]}
            for index in (1, 2)
        ],
        {},
    )
    inventory = run()
    restored = inv.decode_identity_inventory(json.dumps(inventory, sort_keys=True))
    assert restored == inventory
    first, second = restored["tables"]["history"]["rows"].values()
    assert first["columns"]["category"] is second["columns"]["category"]
    assert first["identity"]["category"] is second["identity"]["category"]
    first["identity"]["type"].append("edited")
    assert second["identity"]["type"] == ["object"]
    with pytest.raises(inv.IdentityInventoryError, match="checksum mismatch"):
        inv.verify_identity_inventory(inventory, restored)
    with pytest.raises(inv.IdentityInventoryError, match="checksum mismatch"):
        inv.verify_identity_inventory(restored, restored)


def test_default_inventory_limits_remain_unchanged(capture):
    _, run = capture([{"id": "one"}], None)
    receipt = run()
    assert "limits" not in receipt
    assert inv.with_inventory_limits(receipt["target"], receipt) == receipt["target"]
    defaults = inv.InventoryLimits.parse()
    assert defaults.max_audit_source_bytes == 16 * 1024**3
    assert defaults.as_mapping() == {
        "max_rows": 250000,
        "max_row_bytes": 8388608,
        "max_receipt_bytes": 134217728,
    }


def test_native_config_update_sets_validated_inventory_policy(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from daylily_tapdb.cli import context, framework_app
    from daylily_tapdb.cli.db_config import get_db_config
    from tests.test_cli_registry import _write_config

    parent = _write_config(tmp_path / "parent" / "tapdb.yaml")
    config = _write_config(tmp_path / "child" / "tapdb.yaml")
    monkeypatch.setattr(context, "_ACTIVE_CONFIG_PATH", parent)
    args = [
        "--config",
        str(config),
        "db-config",
        "update",
        "--inventory-max-receipt-bytes",
        "536870912",
        "--inventory-max-rows",
        "1000000",
    ]
    result = CliRunner().invoke(framework_app, args)
    assert result.exit_code == 0, result.output
    limits = get_db_config(config_path=config)["inventory_limits"]
    assert limits == {
        "max_rows": 1000000,
        "max_row_bytes": 8388608,
        "max_receipt_bytes": 536870912,
    }
    assert "inventory_limits" not in get_db_config(config_path=parent)
    assert context.active_config_path() == parent
    before = config.read_bytes()
    invalid = CliRunner().invoke(framework_app, args[:-1] + ["0"])
    assert invalid.exit_code == 2 and config.read_bytes() == before


def test_embedded_invocation_returns_to_parent_target_on_success_and_failure(
    tmp_path, monkeypatch
):
    from cli_core_yo import runtime
    from typer.testing import CliRunner

    from daylily_tapdb.cli import app, context, framework_app
    from tests.test_cli_registry import _write_config

    parent = _write_config(tmp_path / "parent" / "tapdb.yaml")
    child = _write_config(tmp_path / "child" / "tapdb.yaml")
    monkeypatch.setattr(context, "_ACTIVE_CONFIG_PATH", parent)
    runner = CliRunner()
    outer = runner.invoke(framework_app, ["--config", str(parent), "--json", "version"])
    assert outer.exit_code == 0, outer.output
    with pytest.raises(runtime.ContextNotInitializedError):
        runtime.get_context()
    for command, success in (
        (["version"], True),
        (["config", "update", "--clear", "invalid"], False),
    ):
        inner = runner.invoke(app, ["--config", str(child), *command])
        assert (inner.exit_code == 0) is success
        assert context.active_config_path() == parent
        with pytest.raises(runtime.ContextNotInitializedError):
            runtime.get_context()


def test_source_contract_accepts_exact_prerelease_version(monkeypatch):
    from daylily_tapdb import sequences
    from daylily_tapdb.backup import source_contract

    monkeypatch.setattr(
        inv, "capture_identity_inventory", lambda *a, **kw: {"target": kw["target"]}
    )
    monkeypatch.setattr(sequences, "capture_sequence_inventory", lambda *a, **kw: {})
    result = source_contract.capture_source_contract(
        object(),
        schema_name="inventory",
        target=snapshot()["target"],
        source_version="10.1.1rc1",
    )
    assert result["source_version"] == "10.1.1rc1"
