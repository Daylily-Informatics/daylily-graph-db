"""Experimental execution must leave native row evidence and failure order intact."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import event

from daylily_tapdb import audit_inventory as audit
from daylily_tapdb import identity_inventory as inv
from daylily_tapdb.inventory_execution import current_execution, inventory_execution
from tests.test_audit_inventory_compact import table
from tests.test_identity_inventory_pg import capture as capture_postgres
from tests.test_identity_inventory_pg import historical as historical
from tests.test_inventory_limits import capture as capture


def test_database_cursor_remains_on_owner_snapshot(historical):
    engine, target = historical
    fetches = []
    with engine.begin() as owner:

        @event.listens_for(owner, "before_cursor_execute")
        def record_fetch(db, cursor, statement, params, context, many):
            if statement.startswith("SELECT to_jsonb(t)::text"):
                fetches.append(context.execution_options["yield_per"])

        reference = capture_postgres(owner, target)
        with inventory_execution(workers=4):
            assert capture_postgres(owner, target) == reference
        assert fetches == [256, 256, 4096, 4096]


def _compact(rows, *, legacy=False, fetch=64, **options):
    catalog = table([])
    catalog["columns"].extend(
        {"name": k} for k in ("issuer_app_code", "domain_code", "is_deleted")
    )
    closed = []

    def stream():
        try:
            yield from rows
        finally:
            closed.append(True)

    def execute(sql, *, execution_options):
        assert execution_options == {"stream_results": True, "yield_per": fetch}
        return stream()

    try:
        return audit.capture(
            SimpleNamespace(execute=execute),
            schema="inventory",
            entry=catalog,
            limits=inv.InventoryLimits(**options),
            processed_rows=3,
            receipt_bytes=41,
            legacy=legacy,
        )
    finally:
        assert closed


def _audit_rows():
    return [
        (
            '{"uid":%d,"changed_by":"%s","domain_code":"Z","issuer_app_code":"owner",'
            '"is_deleted":%s,"payload":["café",%s]}'
            % (
                uid,
                "  " if uid % 2 else "actor",
                "true" if uid % 3 else "false",
                number,
            ),
            bool(uid % 2),
        )
        for uid, number in enumerate(["1.50", "1.5", '"1.50"', "2", "true"] * 3, 1)
    ]


def _failure(call):
    with pytest.raises(inv.InventoryLimitExceededError) as exc:
        call()
    return exc.value.diagnostics


@pytest.mark.parametrize("workers", [1, 4])
def test_same_receipt_exact_numeric_tokens_and_ordered_frames(capture, workers):
    rows = [
        '{"id":%d,"payload":{"nested":[%s,"café"]}}' % (i, value)
        for i, value in enumerate(["1.50", '"1.50"', "1.5", "true", "1"] * 3)
    ]
    audits = _audit_rows()
    versions = (inv.INVENTORY_VERSION, inv.LEGACY_INVENTORY_VERSION)

    def full(version):
        cursor, run = capture(rows, {}, inventory_evidence_version=version)
        receipt = run()
        assert cursor.closed
        return receipt

    reference = [full(version) for version in versions]
    compact = [_compact(audits, legacy=legacy) for legacy in (False, True)]
    assert reference[0]["sha256"] != reference[1]["sha256"]
    assert compact[0]["raw_sha256"] != compact[1]["raw_sha256"]
    with inventory_execution(rows_per_fetch=8, audit_rows_per_fetch=8, workers=workers):
        owner = current_execution()
        assert [full(version) for version in versions] == reference
        assert [
            _compact(audits, legacy=legacy, fetch=8) for legacy in (False, True)
        ] == compact
        assert current_execution() is owner
        # Cross a chunk boundary with two equal UIDs.
        repeated = audits[:4] + audits[3:]
        with pytest.raises(inv.IdentityInventoryError, match="strictly increasing"):
            _compact(repeated, fetch=8)
        with pytest.raises(inv.IdentityInventoryError, match="SQL boolean"):
            _compact([(audits[0][0], 1)], fetch=8)
    assert current_execution() is None


def test_limits_and_first_failure_keep_native_diagnostics(capture):
    rows = [{"id": n, "word": "café" * n} for n in range(1, 9)]
    duplicates = [{"name": "same"}] * 10
    audits = _audit_rows()
    _, nine = capture(duplicates[:9], {}, keyed=False)
    nine_bytes = nine()["usage"]["evidence_bytes"]

    def failures(fetch):
        results = []
        for records, keyed, policy in (
            (rows, True, {"max_rows": 3}),
            (rows, True, {"max_row_bytes": 39}),
            (rows + ["invalid JSON"], True, {"max_receipt_bytes": 1}),
            (duplicates, False, {"max_receipt_bytes": nine_bytes}),
        ):
            cursor, run = capture(records, policy, keyed=keyed)
            results.append(_failure(run))
            assert cursor.closed
        for options in (
            {"max_rows": 6},
            {"max_row_bytes": 1},
            {"max_audit_source_bytes": sum(len(r.encode()) for r, _ in audits[:3])},
        ):
            results.append(_failure(lambda: _compact(audits, fetch=fetch, **options)))
        return results

    expected = failures(64)
    with inventory_execution(rows_per_fetch=16, audit_rows_per_fetch=8, workers=4):
        assert failures(8) == expected
        _, run = capture([{"id": 1}, {"id": 1}, "invalid JSON"], {})
        with pytest.raises(inv.IdentityInventoryError, match="Duplicate primary-key"):
            run()
        _, ten = capture(duplicates, {}, keyed=False)
        assert ten()["usage"]["evidence_bytes"] == nine_bytes + 1


@pytest.mark.parametrize("name", ["rows_per_fetch", "audit_rows_per_fetch", "workers"])
@pytest.mark.parametrize("invalid", [True, 0, -1, 1.5])
def test_experimental_resources_require_positive_integers(name, invalid):
    with pytest.raises(ValueError, match=name), inventory_execution(**{name: invalid}):
        pytest.fail("invalid execution settings were accepted")
