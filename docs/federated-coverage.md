# How much of a distributed answer did the owners return?

Read `coverage.complete` before interpreting an empty result. It describes
the requested traversal under the caller’s visible scope. Each owner reads
its own PostgreSQL snapshot. The composition makes no claim about a shared
point in time or the existence of objects outside that scope.

## What if a semantic explanation ends at another owner?

An analysis service can prove which **local reference** its input assertion
used. If a file service owns the referenced record, ask that service for the
remote evidence under the caller's credentials. A reference alone cannot
establish which revision the file service would return.

Keep `meta.complete` from an [owner-local semantic query](semantic-queries.md)
separate from `coverage.complete` on the federated walk. A complete local
answer can coexist with an unavailable file service. Report the known input
and the unresolved owner separately. Retain the individual owner revisions
if the result will be reviewed later.

## How does a restricted owner affect the result?

```mermaid
sequenceDiagram
    title What happens when a third owner restricts access?
    participant Client
    participant A as Root owner
    participant B as Second owner
    participant C as Third owner
    Client->>A: Read scoped root
    A-->>Client: Owner revision and two typed assertions
    Client->>B: Read admitted target
    B-->>Client: Owner revision, matches and cursor
    Client->>C: Read admitted target
    C-->>Client: Restricted
    alt Strict
        Client->>Client: Fail the operation
    else Explicit partial
        Client->>B: Continue with the bound cursor
        B-->>Client: Same revision and remaining matches
        Client->>Client: Export matches, assertions and restricted coverage
    end
```

## Which results may a client use?

Use a separate [federation client](../daylily_tapdb/federation.py) per
authenticated caller and active walk. Supply exact admitted HTTPS origins
and an owner-authenticated transport. The client accepts `mode="strict"`
by default for `search`, `graph`, `combined_search` and `combined_export`.
Callers able to display incomplete results may explicitly pass
`mode="partial"`. A failed root, contradictory combined evidence or stale
continuation always ends the walk. A failed exact ownership lookup cannot
establish that another owner is authoritative.

| Field | Interpretation |
| --- | --- |
| `coverage.complete` | All requested branches returned without reported omissions and the final page has been consumed. |
| `coverage.pending_pages` | Follow the returned continuation on the same client. Earlier pages remain provisional. |
| `coverage.owner_revisions` | Evidence scoped to each service and requested root. A reverse query has one assertion owner and multiple targets. Discovery search carries no ownership proof. |
| `coverage.owners_by_outcome` | Groups affected services by outcome. A service can have multiple outcomes across branches. |
| `coverage.truncated_reasons` | Owner or client traversal bounds. Increasing page size alone cannot recover unseen branches. |
| `receipts`, `warnings`, `assertions` | Cumulative owner outcomes and source-owned evidence on combined pages and exports. Graphs carry assertions on their bridges. |

An owner transport reports `PermissionError` for restricted access (HTTP
401 or 403), `FileNotFoundError` for a missing visible resource (404), and
`StaleContinuationError` when a bound traversal changes (409). A missing
resource can also reflect visibility policy. An absent required capability
is `unsupported`. A transport failure is `unavailable`. A traversal
boundary or unsupported assertion is `blocked`. The public failure record
contains a fixed outcome and service identifier. Keep exception text,
connection details, credentials and private diagnostics inside the owner.

`meta.partial` reports service or evidence gaps. `meta.truncated` reports
bounds independently, including in strict mode. A successful bounded call
can be truncated. Discovery search reports `owner_page` or `search_limit`
when it shows only a subset. Use combined search for a paged walk.

When the last available edge leads to another owner, combined search still
evaluates the remote root at depth zero. The owner's existing lookahead
distinguishes an exact fit from an omitted edge. A remote leaf can complete
the walk. If another eligible edge exists and the caller requested more
depth, the owner receipt and coverage record `max_edges`. If the requested
depth also ended at this root, the reason remains `max_depth`.

## How do the GUI and automation run the same recall?

Register the [saved recall executor](../daylily_tapdb/services/saved_federation.py)
with the [host API](api-host.md) and, if installed, its GUI. Pass the same
`saved_query_executors` mapping into both factories.

```python
from daylily_tapdb.services.saved_federation import RECALL, recall_executor

def recall_queries(open_client):
    return {RECALL: recall_executor(open_client)}
```

`open_client(principal, owner)` is a host-supplied async context manager. It
authorizes the calling tenant and principal, opens a new scoped client for
each execution and closes its transports on exit. Construct the transports
inside that context. The synchronous saved-query handler runs it on a worker
thread. Async Python hosts can await `recall(client, definition, parameters)`.

Use `POST /api/saved-queries` with a name and a definition whose contract is
`tapdb.saved-query-definition/v1`, executor is `tapdb.federated-recall/v1`,
and specification contains `service_id` and a [combined request](combined-search.md)
in `request`. Use an existing visible root. Cursors belong to a single walk.
The definition cannot select partial mode or contain credentials.

Search → **Run a saved cross-service impact query** submits the saved EUID and
revision to `POST /api/saved-queries/{euid}/run`. The body contains
`expected_revision` and `parameters.mode`. Strict execution drains the
bounded walk. If any branch is incomplete, it withholds the count and returns
HTTP 409. Choose `partial` for a particular run to see a visible subtotal,
owner outcomes and assertion evidence. An empty subtotal leaves total impact
unknown. A changed definition requires a new explicit revision.

The search page labels a completed run with the saved query EUID, revision
and executed mode from the API response. Editing any of those inputs clears
the displayed result and evidence. A late response from the earlier run
cannot repopulate the form. Submit again to run the edited request.

In the [three-owner case](../tests/test_federated_coverage.py) the third
owner fails after its first page. The direct export and saved run must
agree on every visible match, owner revision and outstanding gap. The
browser displays the saved result without joining records or recomputing
coverage. Owner identifiers accompany each result so a remote record never
becomes a link to a different owner's local object.

## How do revisions survive paging and export?

[Graph reads](../daylily_tapdb/web/dag_v2.py) supply the owner’s
`graph_revision`. Request `include_revisions=true` on
`GET /api/dag/v2/data` for native node, edge and assertion revisions.
The client namespaces service identities, shares one manifest request per
owner during each graph composition and follows only typed references.
Separate assertions to the same target retain their original authority,
time, provenance and lineage identity. Opaque identifiers remain leaves.

[Combined search](../daylily_tapdb/services/combined_search.py) binds local
positions to the request, principal, owner, tenant scope and the revisions
of the root, discovered nodes and traversed lineage. Each subsequent owner
read reconstructs its bounded view in the caller’s current scope. A stale
view returns HTTP 409. A malformed or mismatched local cursor returns 422.
A federated continuation is single-use and bound to the caller, inventory,
request, limits and mode. Each page attempt consumes the previous continuation,
including an unknown service, a local cursor, an invalid mode or an excessive
limit. Restart at the root after a rejected attempt.
Already buffered rows carry the revision observed when read. The client
does not poll owners for changes between pages. Implement
`combined_scope(target)` so a change in the caller’s authorization changes
the scope value. Restart the walk after a stale continuation.

The [export](../daylily_tapdb/combined_federation.py) consumes the same
owner pages, retaining the final cumulative receipts, revisions and
assertions even if an owner fails late in partial mode. The CLI command
`objects federated-search` uses the same method. Exporting the result
requires the caller’s existing export authority.

```python
result = await client.combined_export(service_id=owner, request=query)
if result["coverage"]["complete"]:
    present_matches(result["items"])
else:
    present_bounded_result(result)
```

The presentation functions above belong to the host application.

## Which local records assert links to these remote targets?

Send an authenticated `POST /api/dag/federation/v1/reverse` to the service
that owns the assertions. The [mounted router](../daylily_tapdb/web/federation.py)
uses the same authentication dependency and a read-only repeatable-read
transaction. The [owner service](../daylily_tapdb/services/federation_reverse.py)
uses the caller’s existing RLS scope and joins live local sources, canonical
global TapDB-object references and their approved lineage. Each lineage
must match its source tenant. Authority filters select historical writer
labels without changing them. No target owner is contacted.

| Request field | Contract |
| --- | --- |
| `targets` | 1–100 distinct bindings. Each includes `target_service_id`, `target_object_euid` and `target_euid_spec_version` exactly as issued. |
| `relationship_type`, `assertion_authority` | Optional exact filters. No caller-supplied tenant scope. |
| `limit` | Page size, default 50, maximum 100 and subject to the owner’s published search page size. |
| `max_edges` | Maximum matching assertions in the bounded view, default 500, maximum 5,000. |
| `cursor` | Omit initially. Pass the previous `page.next_cursor` with the same targets and filters. |

The `dag:reverse:v1` response contains one item per visible assertion in
owner lineage order. The response preserves source, reference and lineage
identities, declarations, revisions, relationship, assertion authority,
time and provenance. The owner reads bounded revision columns for all
targets together and loads only the requested page of evidence. Inspect
`meta.owner_revision`, `meta.truncated` and `page.next_cursor`. No matches
means no visible assertions in this owner’s scope.

```python
from daylily_tapdb.federation import ReverseReferenceRequest

request = ReverseReferenceRequest(targets=issued_bindings, limit=20)
while True:
    response = await client.reverse_references(service_id=owner, request=request)
    consume_visible_assertions(response)
    cursor = response["page"]["next_cursor"]
    if cursor is None:
        break
    request = request.model_copy(update={"cursor": cursor})
```

Here `issued_bindings` comes from authoritative owner records and
`consume_visible_assertions` is the host’s consumer. A reverse lookup has
one required owner. It cannot silently substitute another service or
expand arbitrary source metadata.
