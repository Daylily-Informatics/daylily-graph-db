# Adopting TapDB 18

## 18.0.2 · Documentation and benchmark archive

This Git tag adds the [performance guide](performance.md), [PDF report](../tools/db_loadtest/results/TapDB-benchmarks-2026-12.pdf)
and [recorded experiments](../tools/db_loadtest/results/README.md). The
measurements identify their actual client versions. The latest measured
client is 18.0.0. The installation examples use the 18.0.1 distribution.
There are no SQL, schema, index, pool default or runtime changes in this tag.

## 18.0.1 · Explore a loaded graph

The [reusable browser](graph-browser.md) ships as static package assets. Select
**Explore loaded lineage** to enter the read-only view. In the classic explorer,
selecting a record now uses its snapshot. **Load full details** requests the
current record. Use **View Details** for navigation. Double-tapping a node
no longer opens the record. Existing write operations remain in the classic
explorer. Upgrading from 18.0.0 requires no data migration or change of grants.

## 18.0.0 · Breaking changes

Use [the installation instructions](../README.md#install) in an isolated
environment. Follow [the 17 guide](tapdb-17-release-notes.md) for the
preceding release. No performance claim or permission to deploy follows
from these changes.

TapDB 18 retains the PostgreSQL 18.6 and Aurora PostgreSQL 18.6.2 targets.
A library upgrade does not upgrade an Aurora cluster. The native restore
checks the source engine version, so plan a separate engine migration for
a 16.13 source before using this restore path.

## Decide what needs to change

TapDB 18 keeps SQLAlchemy polymorphic models, PostgreSQL 18.6, Aurora
PostgreSQL 18.6.2 and `meridian-euid==2.1.0`. The combined search request uses Pydantic 2.12 or newer to omit unused filter operands. A package upgrade alone does
not select an issuance profile, rewrite stored keys or change a business
template. An existing 17 database may be compatible. Use the
[typed migration decision](typed-migrations.md) before scheduling a write
outage. A PostgreSQL 16.13 source still needs its own
[engine and data migration](tapdb-16-release-notes.md).

| If a 17 integration does this | Change for 18 | Acceptance example |
| --- | --- | --- |
| Reuses an unexecuted M-2 plan | Generate and review a fresh plan with the allocator advisory. Keep previous receipts. | A reserved next value produces a named conflict with the prior floor. Retain the reservation. |
| Relies on every selector observing a separate statement | Choose an independent read for each observation. Grouped reads batch compatible consecutive typed selectors. | Request the same selector twice. Grouped results preserve order and return independent payloads, but can observe the same committed version. |
| Uses display identity alone for a repair | Pass authenticated root attribution and an explicit display actor. Supply the domain when calling `repair_template`. | The receipt pins the subject revision. The instance repair and its lineage carry the authenticated actor. |
| Reads all relationships from one object response | Follow both relationship cursors. External reference projection follows the children page. | A second child remains discoverable with page size one. |
| Sends a relationship change based only on object keys | Send both displayed revisions and handle a 409 with a fresh human review. | A stale revision on either endpoint prevents the link. |
| Treats an empty result as proof of absence | Inspect coverage, traversal limits and page position independently. | An unreachable owner causes strict failure or an explicit partial receipt. |
| Copies identity strings into properties to form a graph | Use typed external-reference objects and source lineage. | Two sources can share a target while retaining distinct authority and audit evidence. |

## Read the right data

- `connection.read_objects(selectors)` uses one transaction. Contiguous typed
  selectors of the same kind and lookup field are grouped in chunks of up
  to 1,000. Untyped EUID lookups retain ambiguity checks. Use
  `connection.read_object(selector)` for each independent transaction.
- Use [combined search](combined-search.md) for bounded multi-hop lineage
  and nested JSONB predicates. Ordinary searches retain their unrestricted
  time semantics. [Query windows](query-windows.md) remain explicit.
- Use [debug timing](debug-timing.md) for pool checkout, context, query,
  materialization and flush costs. [Text strategy selection](search-and-graph.md)
  and index installation remain independent. Measure actual search, write,
  storage and build costs before changing an index policy.
- The [benchmark kit](../tools/db_loadtest/README.md) scores only complete
  graph responses as complete throughput. Keep historical scoring versions
  separate. Load studies run only when expressly invoked.

## Update an administration client

Routes below are relative to the mount. A host must authenticate API callers
under the same principal and tenant rules used by its interactive clients.
A UI visit is never the source of authority. In particular, the service
CLI requires a host that accepts its scoped bearer credentials. A standalone
session login alone does not enable that transport.

| Operation | Authenticated API | Command |
| --- | --- | --- |
| Local text, kind and name filters | `GET /api/search` | `objects search` |
| Rooted or visible management graph | `GET /api/graph` | `objects graph` |
| Bounded lineage with property filters | `POST /api/dag/combined/v1/search` | `objects combined-search` |
| Link two local instances | `POST /api/object/{euid}/lineage` | `objects link --apply` |
| Record repair evidence | `POST /api/object/{euid}/repairs` | `objects repair` for preview, then `--apply` for a write |
| Saved queries, DAG views and templates | [Service endpoints](service-cli.md) | `service` commands |

Use `GET /api/object/{euid}` with `relationship_limit` from 1 to 100
(default 25). For each direction, pass the non-null
`relationship_page.next_children_after` or `next_parents_after` back as
`children_after` or `parents_after`. Each cursor is exclusive. Stop collecting
a direction once its cursor is null. The two lists progress independently.

For a local relationship, supply `related_euid`, `expected_revision`,
`related_expected_revision`, `direction` (`child` or `parent`, relative to
the subject) and `relationship_type`. The CLI uses hyphenated options,
`--euid`, `--actor`, root `--attribution` and explicit `--apply`. Canonical
edges require their governed `v0_edge` metadata. Use the dedicated reference
and saved-definition APIs for those objects. Never substitute a generic
relationship to bypass a dedicated operation.

## Trace a specimen at two boundaries

Use real instance keys from the owning service's committed create receipts.
The specimen, aliquot and transfer types in this example belong to the
application's [template pack](template-authoring.md). The labels below
describe roles, not identifiers or bundled template names.

```mermaid
flowchart LR
    S[Specimen] -->|split| A[Aliquot A]
    S -->|split| B[Aliquot B]
    A -->|transfer| T[Transfer record]
    T -->|source assertion| X[Typed external reference]
    X -.->|Remote owner boundary| R[Receiving specimen]
    A -->|has_repair_evidence| E[Repair record]
```

1. Create the two aliquots and the transfer using the application's typed
   operations. Persist the split and transfer relationships as lineage.
   For a receiving service, use its returned key and specification to
   [register and attach](external-references-and-federation.md) the reference.
   Keep the per-source lineage receipt. A shared reference can have more
   than one legitimate incoming assertion.
2. After the transfer commits, record the **before** boundary on the
   originating service. Use the original specimen's stored EUID as the seed.
3. A reviewer records a correction to the observation for aliquot A using
   [an attributed repair](runtime-and-cli.md#evidence-validation-and-repair).
   Preserve the returned repair and lineage identifiers. The original
   observation remains unchanged. An approved forward change to the
   subject is a separate operation.
4. After that transaction commits, record the **after** boundary on the
   same service. The second local graph can include the repair edge and
   evidence object. The first graph predates them. Existing JSON-only
   evidence is never converted into edges by a history read.

Call this helper once at each indicated boundary. Retain both tokens for
subsequent reads. The argument `specimen_euid` comes from the service,
and `connection` is the scoped connection to the originating database.

```python
from daylily_tapdb.history import HistoryService


def capture_transfer(connection, specimen_euid):
    with connection.session_scope() as session:
        history = HistoryService(session)
        boundary = history.capture_boundary()
        return history.graph_at([specimen_euid], boundary=boundary, max_depth=4)
```

Each result contains `boundary`, `nodes`, `edges` and `complete`. A false
`complete` requires interpreting missing seeds, missing endpoints and
traversal bounds before reaching a conclusion. An external boundary does
not establish the receiving service's historical state. Obtain its own
authorized boundary for that question. To revisit a stored local boundary,
use `history graph-at --payload` with a JSON object containing `seeds`
(an array of persisted keys) and the exact `boundary` string.

## Preserve identity and recovery

Treat the fourth template field as an exact coordinate. The
[version example](template-authoring.md#what-changes-between-tube-versions)
explains why 1.1 and 2.0 do not imply compatibility. The shipped object
reference templates target two different wire declarations. Template 2.0
represents Meridian 1.0.1 targets. Template 3.0 requires a declared 2.0.0
target. Do not derive the target declaration from the local prefix or
renumber existing rows.

A committed or uncertain migration must be reconciled through its original
[recovery journal](backup-and-recovery.md). Do not replay SQL, remove
reservations or reopen writers on the strength of a plan or CLI printout.

## Removed development scripts

The one-time source transformer `replace_tapdb.py` has no runtime purpose.
Replace `bin/fresh_start.sh` with `tapdb --config "$TAPDB_CONFIG" bootstrap local`
only for an explicitly selected local installation. The blanket cleanup
script `bin/nuke_all.sh` has no wholesale replacement. Use a targeted,
authorized lifecycle operation with an explicit configuration.
