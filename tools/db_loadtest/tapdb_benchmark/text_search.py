"""TapDB 18 text diagnostics, restricted to opt-in synthetic dataset runs."""

from time import perf_counter

from daylily_tapdb.services.object_search import TEXT_STRATEGIES, search_objects
from sqlalchemy import text

from .reads import _summary, _table_reads

_TERMS = (
    ("rare", "rare-focus"),
    ("common", "Record"),
    ("absent", "absent-fragment"),
    ("short", "Re"),
    ("wildcard", "re_ord"),
    ("escaped", r"re\_ord"),
    ("unicode", "café"),
)

_INDEX = text("""
    SELECT i.indisvalid, pg_catalog.pg_relation_size(i.indexrelid)
    FROM pg_catalog.pg_index AS i
    JOIN pg_catalog.pg_class AS idx ON idx.oid = i.indexrelid
    JOIN pg_catalog.pg_namespace AS ns ON ns.oid = idx.relnamespace
    JOIN pg_catalog.pg_class AS tbl ON tbl.oid = i.indrelid
    WHERE ns.nspname = :schema AND tbl.relname = 'generic_instance'
      AND idx.relname = 'tapdb_instance_search_trgm'
""")


def _measure_page(rt, session, term, strategy, cursor):
    before = _table_reads(session, rt.schema)
    start = perf_counter()
    response = search_objects(
        session,
        service_name=rt.client_id,
        record_type="instance",
        q=term,
        text_strategy=strategy,
        limit=50,
        cursor=cursor,
    )
    elapsed = (perf_counter() - start) * 1000
    after = _table_reads(session, rt.schema)
    delta = {k: v - before[k] for k, v in after.items()}
    return response, {
        "total_ms": elapsed,
        "returned": len(response["items"]),
        "has_next_page": int(response["page"]["next_cursor"] is not None),
        "partial": 0,
        "partial_reasons": [],
        **delta,
    }


def measure_text(rt, db, repeat):
    with (
        rt.actor("text-index-storage"),
        db.session_scope(read_snapshot=True) as session,
    ):
        index = session.execute(_INDEX, {"schema": rt.schema}).one_or_none()
    yield {
        "operation": "text/index-storage",
        "present": index is not None,
        "valid": index[0] if index is not None else None,
        "index_bytes": index[1] if index is not None else None,
    }
    for label, term in _TERMS:
        cells = {}
        for trial in range(repeat):
            # Rotate who sees the coldest buffers without changing the snapshot.
            start = trial % len(TEXT_STRATEGIES)
            order = TEXT_STRATEGIES[start:] + TEXT_STRATEGIES[:start]
            with (
                rt.actor("text-strategy"),
                db.session_scope(read_snapshot=True) as session,
            ):
                cursor = ""
                for page in (1, 2):
                    expected = None
                    for strategy in order:
                        response, sample = _measure_page(
                            rt, session, term, strategy, cursor
                        )
                        if expected is not None and expected != response:
                            raise ValueError(
                                "Visible text results or pagination differ"
                            )
                        expected = response
                        cells.setdefault((page, strategy), []).append(sample)
                    cursor = expected["page"]["next_cursor"]
                    if cursor is None:
                        break
        for (page, strategy), samples in cells.items():
            seconds = sum(sample["total_ms"] for sample in samples) / 1000
            yield {
                **_summary(f"text/{label}/{strategy}/page-{page}", samples),
                "call_seconds": seconds,
                "pages_per_s": len(samples) / seconds,
            }
