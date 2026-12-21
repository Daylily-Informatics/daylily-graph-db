# How does an external record become a TapDB object?

An owner authorizes a reader against a named source, maps fields to its own
templates and commits the result in PostgreSQL. Merely opening a reference
does no source I/O. An import creates local evidence about an observation.
It gives the caller no extra access to the source or to another owner.

**A recorded observation and a conclusion have different lifetimes.** The
import receipt explains what the reader saw and how the owner mapped it.
A [semantic query](semantic-queries.md) explains what follows from the
currently visible assertions under a named rule. Keep both pieces of
evidence when a decision depends on the mapping. After a correction, a
fresh explanation may change while the original receipt stays intact.

## Which object holds the key?

**FIG-1 / Which links survive a change in price?**

~~~mermaid
flowchart LR
    A[JSON adapter] -->|import_source| X[Typed external source]
    P[Product record] -->|record_source| X
    O[Price record] -->|record_source| X
    P -->|mapped_instance| C[Catalog product]
    O -->|mapped_instance| F[USD 12 observation]
    O -->|mapped_instance| S[USD 15 observation]
    C -->|has_price| F
    C -->|has_price| S
    R[Second import receipt] -->|uses_adapter| A
    R -->|import_result| C
    R -->|import_result| S
~~~

All arrows represent native lineage. One tenant-scoped opaque external
reference holds a namespace, kind and exact external value. For each source
type the owner seeds the corresponding [core template](template-authoring.md).
Each named adapter is an instance linked to that reference. The owner can
revise the selector and the fields in `json_addl.properties`. The adapter
uses an explicit connection name. The host binds it to approved queries,
credentials, a file or a page stream.

Two adapter names on the same source may read different selectors. The same
mapping name on that source denotes the same projection. Use different names
for independent projections. A record identity includes the local owner,
domain and tenant, exact source, typed composite key and mapping name. Row
order, selector, file position and adapter revision are excluded. A string
and integer with the same displayed value have distinct keys.

## What must the operator supply?

1. Seed the installed adapter, record, receipt and opaque-reference templates
   using normal owner provisioning. Register each target template, including
   its type, version and issuance authority. An inactive or singleton target,
   reserved writer or unknown mapping cannot be used for an ordinary projection.
2. Provide an authenticated per-request `ImportScope` with tenant UUID,
   domain, owner, issuer, subject and an authorization function. Its actor
   and operation must match native transaction attribution. Give each caller
   only the profiles and fields they may use. Use the [reader reference](source-readers.md)
   for all seven schemas, the complete product mapping and optional rclone
   transport. Install the ingestion extra for MongoDB and HTML.
3. Provide `session_for(None)` for a scoped read and `session_for(operation_id)`
   for one attributed write transaction. Commit only on normal context exit.
   `registry_for(source)` resolves the exact typed target after authorization.
   Its registry admits only that source's approved profiles. A request never
   supplies a password, SQL statement, executable or arbitrary fetch address.

~~~python
from daylily_tapdb.ingestion.service import IngestionService
from daylily_tapdb.ingestion.write import ImportScope
from daylily_tapdb.web import ingestion_router

def build_import_service(principal, authorize, session_for, registry_for):
    scope = ImportScope(
        tenant_id=principal.tenant_id, domain=principal.domain,
        owner=principal.owner, actor_issuer=principal.actor_issuer,
        actor=principal.actor_subject, authorize=authorize,
    )
    return IngestionService(scope=scope, session_for=session_for, registry_for=registry_for)

def import_api(authenticated_service):
    return ingestion_router(service_dependency=authenticated_service)
~~~

Pass the router in `additional_routers` on the [management host](api-host.md).
Its dependency must authenticate the current caller. The owner grants each
action using `authorize(action, context)`. The context contains the bound
source and specification for `configure`, `definition`, `revise`, `preview`,
`apply` and `read_source`. Treat preview as permission to see mapped data.
Authorize every `cast` and `write` for the exact template and selected
fields. The existing target accompanies `update` or `retain`. An append
requires `retain` for the last observation as well as `write` for the
proposed one. The two endpoints and proposed label accompany `link`.
Check `receipt` by operation and `schema` by source type. Only an explicit
true decision permits the action.

## Which calls perform work?

All paths are relative to the authenticated mount. The base is
`/api/ingestion/v1`. The same operations serve interactive and automated callers.

| Method and resource | Input | Result |
| --- | --- | --- |
| GET `/schemas/{source_type}` | One of postgresql, sqlite, mongodb, csv, tsv, json or html | Exact versioned template and properties schema |
| POST `/adapters` | Name, namespace, kind, value, json_addl and operation_id | Adapter EUID, revision and native receipt. No extraction |
| GET `/adapters/{euid}` | Persisted adapter EUID | Current definition and revision |
| PUT `/adapters/{euid}` | Complete json_addl, expected_revision and operation_id | Guarded definition change and receipt |
| POST `/adapters/{euid}/preview` | expected_revision | Mapped rows, units, links and continuation. No local changes |
| POST `/adapters/{euid}/apply` | expected_revision and operation_id | Counts, checkpoint, new revision and receipt |
| GET `/receipts/{operation_id}` | Original caller and operation | Committed result without reading the source |

The [service](../daylily_tapdb/ingestion/service.py) reads a binding, closes
the read transaction, exhausts the approved source and resolves every key
before writing. It locks the binding and checks the observed revision
again because the source read can overlap an edit. A concurrent change
invalidates the proposal. Claims, casts to native properties, relationships,
continuation and receipt commit as a unit. Preview and apply are two separate
source observations. A preview freezes no external content.

Use a distinct operation ID for each intended application. Repeat exactly
the original ID, actor, adapter and **original** expected revision after a
lost response. A committed retry returns the prior receipt before source I/O.
A simultaneous retry can perform a source read, then finds the winning
receipt under the operation lock. Both paths require current receipt permission
and the original authenticated issuer and subject. This rule also applies to
configuration and revision retries. A caller who has lost receipt access
receives HTTP 403 even if the original operation is still permitted. The
committed result stays intact. A different request under the same ID conflicts.
A new extraction must use the latest binding revision.

## What should happen to two products?

Use the [two-mapping definition](source-readers.md) with one product at
USD 12 and one other product. The following are expected outcomes in
[the integration cases](../tests/test_ingestion_service.py). Counts refer
to mapped business objects. Adapter, state and receipt objects are separate.

| Event | Expected effect |
| --- | --- |
| First import | Two products, two observations and two product-to-observation links. Each mapping has a record linked to the same external source. |
| Reordered file, new operation | Four unchanged projections. One new import receipt and checkpoint. |
| First price changes to USD 15 with a new revision | One product update with history, one new linked observation and two unchanged projections. The earlier observation remains. |
| Authorized retry of the correction | Return the original receipt. No additional observation, revision or checkpoint. |
| Nested JSON boolean changes to a number under a new revision | Store the new type and advance the projection revision. |
| A local edit or withdrawal affects the latest observation before a new price arrives | Reject the unit, including any product changes in that transaction. Keep the previous checkpoint. |
| Same supplier key text at a different source | Independent claims. A link across sources requires explicit owner action. |
| Missing row | Keep its objects and relationships. Absence never implies withdrawal. |
| Duplicate key, invalid cast, broken stream or unresolved target | Fail the entire unit before local publication. The reader identifies the row or field where available. |
| Conflicting revision, changed mapping identity, local edit or retired link | Stop for an owner decision. Keep the committed data and checkpoint. |

A declared revision is opaque. Conflicting payloads under the same current
source revision are refused. Supply an ordered source query or immutable
snapshot when historical source replay would be unsafe. The reader cannot
order arbitrary vendor revisions. Updates replace only the declared property
values, including complete nested values. JSON booleans remain distinct from
numbers in nested objects, arrays and database query parameters. For example,
a change from **true** to **1** must persist as a number.

The writer locks the active projection edge and latest target under the same
tenant and owner as the mapping record. Before an append, it checks the
recorded target revision for the previous generation. A missing, ambiguous
or retired projection, or an intervening local edit, stops the transaction
before allocating another observation. Correcting a mapped relationship
requires a separate explicit owner decision.

An invalid declaration or cast returns HTTP 422. A stale proposal returns
409. A native template version conflict returns 409 with the response header
**X-TapDB-Error** set to **template_version**. Resolve the template version
with the owner before trying another write. Denied access returns 403.
An unavailable scoped resource returns 404.
Resolve the cause before submitting another operation. The first version
buffers a complete mapped unit and retains its keys for duplicate detection.
Use an owner-sized extraction. The returned continuation records source
progress. The host must explicitly select the next approved extraction.
There is no unattended import, polling, write-back or cross-database commit.
