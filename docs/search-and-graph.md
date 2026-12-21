# Search and graph performance

TapDB projects only the columns returned by object search. It leaves the
session identity map free of search-result entities. Graph reads use a
request-local frontier and hydrate retained objects after traversal. Both
operations use the caller's database session, row-level security (RLS) and
tenant scope.

## Choose a read

When an investigation asks which inputs contributed to a result, a broad
graph walk can include co-located or co-processed objects. Use the rule
declared by the owner and inspect its supporting path. For exploration,
use graph traversal to see which connections were recorded.

| Goal | Supported API | Behavior |
| --- | --- | --- |
| Find records satisfying an owner's versioned rule | [`POST /api/semantics/v1/related`](semantic-queries.md) | Returns distinct visible results and one supporting path per result |
| Explain one proposed relationship | [`POST /api/semantics/v1/explain`](semantic-queries.md#what-should-the-reviewer-see) | Evaluates the same question for a particular target, with local coverage |
| Find a known local instance | `GET /api/dag/v2/search?record_type=instance&euid=…` | Exact, case-sensitive EUID and active rows only |
| Find text across visible objects | `GET /api/dag/v2/search?q=…` | PostgreSQL case-insensitive matching in each searchable field |
| Get a detailed local record | `GET /api/dag/v2/object/{euid}` | Exact ownership lookup and typed public properties |
| Follow lineage | `GET /api/dag/v2/data?start_euid=…` | Bounded graph with warnings, truncation reasons and revision |
| Filter reachable instances by nested properties | [Combined search](combined-search.md) | Owner-evaluated predicates, bounded multi-hop traversal and optional federation |

Use an EUID returned by the owning service. [DAG v2](dag_spec.md) describes
mounting, authentication and limits. The Python example uses the host's
authorized SQLAlchemy session and registered service ID.

```python
from daylily_tapdb.services.object_search import search_objects
from daylily_tapdb.timing import debug_timing


def find_instances(session, service_id, term, cursor=""):
    with debug_timing() as trace:
        page = search_objects(
            session,
            service_name=service_id,
            record_type="instance",
            q=term,
            limit=25,
            cursor=cursor,
        )
    return page, trace.report()
```

Keep filters stable across pages and pass back `page["page"]["next_cursor"]`
until it is null. Ordering is by template, instance, lineage, then ascending
UID within a kind. The `relationship_type` filter selects lineage alone.

## Text strategy selection

In 18, the Python `text_strategy` keyword on `search_objects`,
`objects search --text-strategy` and the DAG v2 search parameter
`text_strategy` select a SQL predicate for free text. Keep the same scope,
terms and page order when comparing choices.

| Strategy | Behavior |
| --- | --- |
| `candidate` (default) | Uses the 17 index-compatible prefilter for eligible terms and retains the individual field tests. |
| `guarded` | Uses the 16 guarded expression for printable ASCII literals before matching fields. |
| `fields` | Tests searchable fields directly without a concatenated candidate. |

Use the [opt-in benchmark kit](../tools/db_loadtest/README.md) to compare
these strategies. The `read-text` diagnostic and index creation are separate
operations. Changing a strategy creates no database index.

## Optional substring index

With `candidate`, for printable ASCII literals with at least three consecutive letters or
digits and no wildcard or escape characters, PostgreSQL gets an additional
candidate predicate. The query and optional GIN index share the same
immutable expression over active rows. Each candidate must still match a
single original field. The fields are EUID, name, category, type, subtype,
version, status and, on lineage, relationship type. Short terms, Unicode,
`%`, `_` and backslash patterns use the individual field tests directly.

**Use an isolated qualification copy first.** GIN consumes storage and adds
write work. PostgreSQL can choose a scan for common terms. RLS can also
prevent index access for `ILIKE` because the operator is not leakproof.
Compare plans under the actual runtime role with the same scope, pagination
and dataset. Measure rare hits, common hits and misses, p95 latency,
heap fetches, index bytes and write cost. Keep RLS enabled. Never grant a
bypass or mark a function leakproof to obtain a plan. Index creation alone
establishes no speedup.

The database administrator must first provision `pg_trgm` in a trusted
extension schema. The command uses the configured target and its operator
credentials. It creates no extension, grants or policies. Set
`TAPDB_CONFIG` to an absolute configuration path and
`TRGM_SCHEMA` to the approved extension schema. Preview one table at a time.

```sh
tapdb --config "$TAPDB_CONFIG" db schema search-index \
  --record-type instance --extension-schema "$TRGM_SCHEMA"
```

**The build scans the table and blocks writes during construction.** Use
an approved maintenance window. Choose `instance`, `template` or `lineage`.
Only an explicit `--apply` starts installation.

```sh
tapdb --config "$TAPDB_CONFIG" db schema search-index \
  --record-type instance --extension-schema "$TRGM_SCHEMA" --apply
```

Missing operator authority, an unavailable operator class or a conflicting
index name aborts the transaction. PostgreSQL maintains the resulting index
on writes. Ordinary TapDB setup and migrations leave installation opt-in.

## How a rooted graph is read

```mermaid
flowchart LR
    A[Authorized root] --> B[Ordered adjacency pages]
    B --> C[Bounded nodes and edges]
    C --> D[Scoped payload batches]
    B --> E[Open boundaries and typed assertions]
    E --> D
    D --> F[Project nodes and edges]
    F --> G[Resolve graph issues and cycles]
    G --> H[Compute graph revision]
```

The mounted reader uses a read-only repeatable snapshot. Each endpoint gets
its own cursor and lookahead. A complete, unrestricted adjacency read can
establish that a node has no typed external assertions. A truncated frontier
cannot establish that. TapDB still fetches canonical external assertions
beyond a depth boundary, without expanding the local graph. It joins the
typed target and template once and excludes those rows from subsequent
hydration. Ordinary nodes require no template load.

## Interpret debug timing

| Phase | Work measured |
| --- | --- |
| `search.candidate` | Build the projection, predicates and cursor restriction |
| `search.load` | Execute the ordered query and load result rows, including database-side candidate evaluation |
| `search.format` | Convert result rows into public descriptors |
| `graph.prefetch`, `graph.page` | Group the frontier and fetch bounded adjacency pages |
| `graph.references`, `graph.hydrate` | Fetch external assertions and remaining retained payloads |
| `graph.nodes`, `graph.edges` | Project rooted graph objects and relationships |
| `graph.revision` | Serialize canonical revision input and hash it |

Durations are in milliseconds. Nested phases overlap. Use exclusive time
for attribution. A database query plan is needed to distinguish predicate
work from row retrieval within a statement. HTTP encoding or benchmark
serialization after the builder returns is separate from revision hashing.
