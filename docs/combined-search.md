# Find typed instances across lineage and JSONB

Use combined search for questions such as “Which specimens reachable from
this transfer have a recorded QC score of at least 90?” A container traversed
on the way to a specimen need not have a QC score. Use [ordinary search](search-and-graph.md)
when the question has no lineage root.

For “Which specimens **contributed material** to this transfer?”, use a
[semantic query](semantic-queries.md) with a rule that defines contribution.
Filtering a reachable endpoint by specimen type or QC score cannot explain
why the intervening links establish that relationship.

```mermaid
flowchart LR
    A[Authorized local root] --> B[Follow matching lineage]
    B --> C[Visit each reachable instance]
    C --> D[Apply endpoint predicates]
    D --> E[Return ordered matches]
    B --> X[Typed external reference]
    X -->|Local mode| L[Stop at boundary]
    X -->|Explicitly admitted owner| F[Remote owner applies scope and predicates]
    F --> G[Merge matches by service and EUID]
```

## Local request

The Python library, `tapdb objects combined-search` and authenticated
`POST /api/dag/combined/v1/search` use the same request model. The admin
search panel sends this POST to its own service. The endpoint never connects
to peers. The host authenticates the principal and selects the configured
owner and tenant scope.

Use an **existing instance EUID** and the exact vocabulary of your
application's template pack. Here the application's numeric score lives at
`json_addl.properties.qc.score`. The function receives an authorized
`TAPDBConnection` and the owning service ID.

```python
from daylily_tapdb import CombinedSearchRequest, PropertyFilter, search_combined


def find_specimens(connection, service_id, root_euid, cursor=None):
    query = CombinedSearchRequest(
        root_euid=root_euid,
        direction="parent_to_child",
        max_depth=4,
        relationship_types=["contains", "split_into"],
        type="specimen",
        filters=[PropertyFilter(key="qc", path=["score"], op="gte", value=90)],
        limit=25,
        cursor=cursor,
    )
    with connection.session_scope(read_snapshot=True) as session:
        return search_combined(session, request=query, service_name=service_id)
```

For a local SQLAlchemy query, `query.endpoint_predicate()` produces the
instance predicate. Pass a mapped alias when composing with a join.
`PropertyFilter.predicate()` produces one property predicate. Neither expression
performs traversal or grants authority. Apply it inside the caller's scoped
session and retain the applicable owner and tenant constraints.

For a CLI request, set `ROOT_EUID` from the owning service, `REQUEST` to a
new absolute JSON file path, `ACTOR` to the display actor and `TAPDB_CONFIG`
to the absolute configuration path. This example uses the same filters.

```bash
jq -n --arg root "$ROOT_EUID" '{
  root_euid: $root, direction: "parent_to_child", max_depth: 4,
  relationship_types: ["contains", "split_into"], type: "specimen",
  filters: [{key:"qc", path:["score"], op:"gte", value:90}], limit:25
}' > "$REQUEST"
tapdb --config "$TAPDB_CONFIG" --json objects combined-search \
  --actor "$ACTOR" --request "$REQUEST"
```

### Request rules

| Field | Meaning |
| --- | --- |
| `root_euid`, `direction`, `max_depth` | Required. Choose `parent_to_child`, `child_to_parent` or `both`. Depth is 1 through 8 hops. Zero is allowed only with `include_root=true`. |
| `relationship_types` | Up to 32 exact relationship names. Omit to traverse all permitted live relationships. Each hop must qualify. |
| `max_nodes`, `max_edges` | Default 200 nodes including the root and 500 edges. Ceilings are 1,000 and 5,000 respectively. |
| `category`, `type`, `subtype`, `version`, `bstatus` | Optional exact endpoint selectors. They do not restrict intermediate nodes. |
| `filters` | Up to 32 predicates. All supplied predicates and endpoint selectors must match. |
| `limit`, `cursor` | Local default 50 items, maximum 100. Return the same request with the prior page's cursor. Owner limits can be lower. |
| `include_root`, `project_references` | Both default to false. The former allows the root to match. The latter asks for typed assertion details and blocked references on the first local page. Neither enables outbound connections. |

Use a public property `key` and optionally a `path` of up to 12 further
object keys. Pass segments separately. SQL fragments, dotted expressions,
array subscripts, target IDs and private credential keys are unsupported.

| Operator | Operand |
| --- | --- |
| `exists`, `missing`, `is_null` | Omit `value`. A present JSON null satisfies `exists` and `is_null`. An absent path satisfies `missing`. |
| `eq` | Non-null JSON value. Numeric and text values are distinct. |
| `gt`, `gte`, `lt`, `lte` | A number. Strings that resemble numbers do not qualify. |
| `contains` | JSON object or array for PostgreSQL JSONB containment. |
| `text` | Nonempty, case-insensitive literal substring. Percent and underscore are escaped. |

### Reading a result

A repeatable-read snapshot covers one local call. Each subsequent page
re-evaluates visibility and traversal. There is no pinned snapshot across
requests. Result instances are distinct, ordered by ascending local UID
and annotated with their shortest reachable depth. Local references are
terminal nodes. The service returns 404 for an unavailable root and 422
for an invalid request or cursor.

- `page.next_cursor` means more matches can be read in the current traversal.
- `traversal.truncated` and `traversal.reason` identify a depth, node or edge
  limit. Finishing pagination cannot expand that traversal.
- `traversal.reference_boundaries` counts local reference boundaries. Local
  absence says nothing about objects owned by another service.

## Explicit federation

The existing [DAG v2 manifest](dag_spec.md) stays unchanged. Each service
must also support authenticated `GET /api/dag/combined/v1/capabilities`
with contract `dag:combined:v1`, its exact service ID and local limits.
The caller admits exact origins and supplies a separate authenticated
transport for the fleet. Each owner evaluates the structured request under
the caller's local authority. Neither SQL nor an access decision travels
with the query.

Use one `DagV2FederationClient` per authenticated caller and active walk.
Implement the [combined transport protocol](../daylily_tapdb/federation.py)
on the host's DAG v2 transport. The additional methods are
`combined_capabilities(target)`, `combined_search(target, *, request)`
and synchronous `combined_scope(target)`. The scope identifies the principal,
tenant and current permissions without containing credentials.

```python
async def owner_pages(client, service_id, query, *, mode="strict"):
    continuation = None
    while True:
        page = await client.combined_search(
            service_id=service_id,
            request=query,
            mode=mode,
            continuation=continuation,
        )
        yield page
        continuation = page["page"]["next_cursor"]
        if continuation is None:
            break
```

Begin with no local query cursor. Consume each continuation once on the
same client with unchanged request, caller scope, inventory and mode.
Starting another search retires the prior continuation. Owners can have
different page sizes. The client retains unconsumed matches and owner
positions while the walk is active. Each service has its own snapshot.

Only outbound typed TapDB-object assertions can lead to another owner.
The assertion consumes a hop. Opaque identifiers and incidental metadata
cannot produce edges. Two sources can share one remote target. The result
keeps the individual assertions and deduplicates matching targets by
`(service_id, euid)`. Each result reports the shortest observed hop count
across the admitted paths. If another root on that owner could yield a
shorter path, the client reads ahead in UID order before returning the
result. A missing or truncated branch can still hide a shorter path.
[Reference lifecycle](external-references-and-federation.md)
describes authority-scoped detach and reverse lookup.

| Outcome | Caller action |
| --- | --- |
| Strict mode, required owner unavailable | The operation fails. Resolve the missing capability, access or availability before retrying. |
| Explicit partial mode | Inspect `meta.partial`, `warnings` and `receipts`. An empty incomplete set cannot establish absence. |
| `meta.truncated` | Report `meta.truncated_reasons` independently of service failures and pagination. |
| Root failure, contradictory evidence or overall deadline exceeded | The operation fails even in partial mode. |

### CLI federation

Set `FLEET` to the absolute path of a trusted JSON array containing one
[service endpoint](service-cli.md) per admitted owner. Set `SERVICE_ID` to
the owner of the root and `REQUEST` to the local request file without a
cursor. Each host must support authenticated bearer access to the DAG routes.
Choose distinct service-scoped credentials. Keep credentials outside the file.

```bash
tapdb --config "$TAPDB_CONFIG" --json objects federated-search \
  --service-id "$SERVICE_ID" --fleet "$FLEET" --request "$REQUEST"
```

The CLI consumes the bounded walk within one process and emits the combined
`items`, `returned`, `assertions`, `meta`, `warnings` and `receipts`.
Add `--partial` only when the caller can represent incomplete coverage.
