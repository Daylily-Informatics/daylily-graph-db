# Integrating the read-only graph browser

TapDB 20 renders a graph the host has already obtained for the current
caller. Selecting a node, reversing arrows, tracing parents or children,
expanding a visual group and playing time steps all operate on that snapshot.
They issue no database queries or service requests. Installing the assets
changes neither the owner's API nor its permissions.

```mermaid
flowchart LR
    A[Authenticated caller] --> B[Host API]
    B --> C[Owner DAG API]
    C --> D[Authorized graph snapshot]
    D --> E[Read-only browser]
    D --> F[Automated client]
    E --> G[Local presentation]
```

## What a host can use today

| Host responsibility | Existing interface |
| --- | --- |
| Explain why one record qualifies as an input | Use the owner's [semantic API](semantic-queries.md#expose-the-same-reads-to-http-callers) with the selected predicate and rule version. Preserve the returned path and coverage separately from the browser layout. |
| Identify an admitted DAG provider | Read `GET /api/dag/manifest` at its configured origin and match the expected service identity. |
| Find a root or inspect its details | Use `GET /api/dag/v2/search` or exact `GET /api/dag/v2/object/{euid}` under caller authorization. |
| Load a rooted graph | Use `GET /api/dag/v2/data` with `start_euid` and the owner's existing limits. The management host has its own `GET /api/graph` contract. |
| Compose approved neighborhoods | Run the existing [federation client](external-references-and-federation.md) in the host. Preserve the returned IDs, warnings, receipts and limits. |
| Load a view and execute its query | Follow the [saved query and view API](saved_queries.md). Supply the current caller and expected revisions. |

The host exposes its reads to equally authorized automated clients. It owns
authorization, tenant scope and any decision to request another neighborhood.
Pass the returned snapshot to `TapDBGraphBrowser.mount(container, snapshot, options)`.
Destroy the previous browser when leaving the page or changing caller, tenant
or dataset. Never carry a previous caller's snapshot into a new session.
For bounded lineage and property filters, see [combined search](combined-search.md).

### Adapting an existing client

1. **Keep identity and geometry separate.** Key each element by the supplied
   `data.id`. A federated identity includes its service. Preserve the owner's
   exact EUID, declared specification and lineage EUID independently. Repeated
   edges between the same pair are distinct. A group or a drawn connector
   alone has no record identity.
2. **Preserve stored roles.** DAG v2 puts the parent at `source` and the child
   at `target`. If an older drawing arranged them in reverse, use the owner's
   explicit roles when adapting it. Reversing the arrows changes neither
   lineage nor trace direction. Never infer roles from screen coordinates.
3. **Keep external identities visible.** Show the exact foreign ID and issuer
   alongside the local reference EUID and owner. Retain leading zeros,
   punctuation and case. The typed reference and its lineage establish the
   assertion. A copied string in JSON, metadata or a display bridge cannot
   create another edge. An opaque identifier may be a valid terminal node.
4. **Preserve limits and uncertainty.** Keep `meta.partial`, truncation,
   `warnings`, `graph_issues` and `traversal_boundary` visible. Distinguish
   an owner-stopped branch from a group collapsed locally. Several warnings
   may concern one branch. A missing timestamp gives no evidence of order.
   A partial snapshot cannot establish absence of a relationship.

### Overlapping federation results

The current federation client compares complete node projections. Within one
owner reply it checks the owner's exact EUID. Across replies it uses the
service-qualified identity. Identical copies coalesce. A difference **only
in valid `graph_issues`** can produce `conflicting_node_response`, just like
a change of tenant, record revision or properties. A node claiming the wrong
service for its reply instead violates the owner contract.

Show the returned boundary and reason. The affected projection loses its
expandable data and traversal stops there. Other reachable branches can remain
visible. A conflict does not prove that a record changed. Do not choose a
preferred copy, merge diagnostics in the browser, infer missing descendants
or fetch around the boundary. [Offline examples](../tests/test_graph_browser_contract.py)
cover both duplicate rows and overlapping service replies.

### Saved presentation in v2

New unsaved views default to parent → child and relationship color. For
supported presentation fields, local choices override saved intent, then host
and organization defaults. Reopening starts from the saved settings and the
caller's current access. A saved definition supplies presentation intent,
never access to past results.

`tapdb.dag-view-definition/v2` accepts **only** `child_to_parent` and has no
edge-color field. Preserve that direction on reopen. Keep overrides local.
Tell users when a setting cannot be represented. Retain the original definition
separately from the renderer's effective settings. Never serialize browser
defaults back over stored offsets, lanes, replay, labels, visibility or viewport.

* Fetch `GET /api/dag-views/{euid}` before editing. A tenant user can create
  a separate variant via `POST /api/dag-views/{euid}/variants` with the source
  `expected_revision`. Omitting the definition copies the source presentation.
  A variant initially shares the query binding.
* Only the creator or a tenant administrator may update the source through
  `PUT /api/dag-views/{euid}`. Submit a complete supported definition and
  `expected_revision`. Keep copying and updating separate human choices.
* Run the bound query through `POST /api/dag-views/{euid}/run` with the view
  and query revisions. A binding follows the current query. Handle a revision
  conflict by presenting the current state for review before resubmission.

### Existing administration

The read-only component exposes no mutations. Existing management routes
still require administrator authorization. `POST /api/object/{euid}/lineage`
takes the related object, direction, relationship type and both expected
endpoint revisions. `DELETE /api/objects/{euid}` previews by default. Applying
a soft deletion requires `apply=true` and the selected record's
`expected_revision`. Template and service-owned record restrictions still
apply. A DAG read response alone cannot authorize an edit.

## Reserved owner capabilities

The following contracts describe future host integration. **TapDB 19.0.3
does not implement these switches, grant checks or a new saved-view format.**
Clients must not send new fields to existing endpoints or present these
capabilities as available based on the browser version.

### Discovery, following and metadata

* Let a provider advertise its graph separately from a consumer's decision
  to follow a configured destination. For each destination, allow reference
  only, explicit expansion on request, or automatic following within the
  existing traversal limits. Admit only configured peers. Never use an origin
  or credential supplied by a graph record.
* Independently allow a provider to publish supported identifier namespace
  and kind pairs and a consumer to enable a named provider for specific pairs.
  Start both choices disabled. Keep credentials, individual identifiers and
  record data out of advertisements. Removing metadata advertising leaves
  ordinary graph discovery intact.
* The host API must expose permitted actions to interactive and automated
  clients. Each lookup still needs owner authorization. Display the provider
  and retrieval time with any returned metadata. Reading it creates no lineage.
  Keep both authorized reference identities visible when a lookup is disabled
  or unavailable. Use only disclosed failure reasons.

### Independent edit grants

The owner would evaluate three explicit grants for an authorized administrator.
All start disabled. Each row assumes that the current tenant, caller, record
type and service policy permit the action. A non-administrator gets none.

| Create edge | Soft-delete edge | Soft-delete node | Eligible operations |
| --- | --- | --- | --- |
| Off | Off | Off | Read only |
| Off | Off | On | Soft-delete a node |
| Off | On | Off | Soft-delete a relationship |
| Off | On | On | Soft-delete a relationship or a node |
| On | Off | Off | Create a relationship |
| On | Off | On | Create a relationship or soft-delete a node |
| On | On | Off | Create or soft-delete a relationship |
| On | On | On | Create or soft-delete a relationship, or soft-delete a node |

Soft deletion preserves history. The owner must
resolve the stored record type before checking a grant, including on a generic
delete route. An edge targets its lineage EUID and revision. Neither endpoint
is an implied deletion target. A node targets its own EUID and revision.
Creating an edge requires review of owner, parent, child, relationship type
and both revisions. Display bridges, groups and foreign records cannot be
edited as local objects.

Expose an operation only after the owner supports the same authorized API for
automation. Check policy again on apply. Preserve preview, confirmation,
revision conflict handling, actor attribution, audit history and receipts.
An earlier capability advertisement or saved setting grants no authority.

### Future saved intent and diagnostic reconciliation

Persist both arrow directions and edge color only under an explicitly
supported view contract. Keep v2 unchanged and make conversion a deliberate
save or variant action. Preserve existing query bindings and revision checks.

If federation later reconciles diagnostic-only differences, do so in the
owner-aware composition layer. Require matching identity, scope, revision,
payload and boundary state. Retain distinct authorized diagnostics. Never
relax the stop behavior for substantive conflicts or incompatible owners.
