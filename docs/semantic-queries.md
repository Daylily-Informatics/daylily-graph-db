# Explain a service's local lineage

Which records contributed to a result, and which merely shared a run? The owner
defines this distinction with an immutable, versioned vocabulary. TapDB follows
only the declared native lineage rows visible in the caller's transaction.
Each returned record includes one supporting chain. No derived record is written.

## How does run membership differ from origin?

```mermaid
flowchart LR
    A[Specimen A] -->|input_to| B[Extract A]
    B -->|input_to| C[Library A]
    C -->|member_of| R[Run]
    D[Specimen B] -->|input_to| E[Library B]
    E -->|member_of| R
    C -->|documented_by| F[Receipt]
    C -->|stored_at| G[Typed external reference]
```

A run inquiry starts at the run, reverses membership and follows material
inputs. Both specimens qualify. An origin inquiry starting at Library A
finds Specimen A. Neither co-membership nor the receipt proves another input.
Similarly, a service can require both placement and a collection assertion
to infer origin. A shared storage location alone cannot identify a producer.

## Register a vocabulary in the service

These example coordinates and labels belong to the example service. Hosts
must declare their own persisted template and lineage versions. No template
is installed by this declaration.

```python
from daylily_tapdb.semantics import (
    NativeRule, Predicate, Role, SemanticRegistry,
)

specimen = "content/material/specimen/1.0/"
registry = SemanticRegistry(
    service_id="catalog",
    version="1",
    roles=(
        Role(name="run", templates=("workflow/run/batch/1.0/",)),
        Role(name="material", templates=(
            specimen, "content/material/extract/1.0/", "content/material/library/1.0/",
        )),
        Role(name="specimen", templates=(specimen,)),
    ),
    predicates=(
        Predicate(name="member", source="material", target="run",
                  inverse="has_member"),
        Predicate(name="source", source="material", target="material",
                  broader=("ancestor",)),
        Predicate(name="ancestor", source="material", target="material",
                  transitive=True),
        Predicate(name="represented", source="run", target="material",
                  paths=(("has_member", "ancestor"),)),
    ),
    rules=(
        NativeRule(predicate="member", relationship_type="member_of",
                   version="1.0.0", direction="parent_to_child"),
        NativeRule(predicate="source", relationship_type="input_to",
                   version="1.0.0", direction="child_to_parent"),
    ),
)
```

- A role is a named set of exact instance template coordinates. A native
  rule uses the exact `generic_instance_lineage.relationship_type` and
  lineage `version`. Direction specifies the physical join starting at the
  predicate's source role. The owner declares all these values.
- Unannotated relations and v0 assertions are distinct. For an annotated
  relation declare `writer_contract` with the writer's exact stored label.
  The assertion's edge type must agree with the native relationship and
  its edge state must be active. Register each accepted historical label
  explicitly. A copied identifier in metadata never supplies a join.
- A narrower predicate can support its declared broader predicates. An
  inverse name creates a reverse query. A path requires every named step
  in sequence. Multiple paths are alternatives. A transitive predicate
  repeats one or more times and requires identical endpoint roles.
- A reference can only be a terminal target. The answer identifies the
  local reference and local assertion. No remote lookup, inference or
  access grant follows. Use [explicit federation](combined-search.md)
  for separately authorized owner queries.
- Construction rejects ambiguous physical mappings, duplicate declarations,
  unsupported reference templates, unknown or incompatible endpoints, and
  cyclic rule dependencies. Only explicit transitivity permits repetition.
  A service installs a new registry version for a change of meaning. Keep
  earlier declarations with the owning service's versioned contracts.

## Read a complete answer in one snapshot

The owner authenticates the caller, authorizes the operation, selects the
runtime connection and supplies trusted SQLAlchemy predicates for the
caller. These predicates must work with mapped aliases. Apply service policy
to every instance and lineage, including intermediary records. Use
`SemanticVisibility.rls_only()` only when runtime row security already
expresses all service visibility and validity rules.

```python
from daylily_tapdb.semantics import (
    ExplainQuery, SemanticQuery, SemanticVisibility, explain, related,
)

visibility = SemanticVisibility(
    instance=policy.visible_instance,
    lineage=policy.visible_active_lineage,
    coverage_complete=policy.can_cover_requested_scope,
)
options = dict(registry=registry, tenant_scope=tenant_scope, visibility=visibility)
question = dict(
    root_euid=run.euid, predicate="represented", rule_version=registry.version,
    target_role="specimen", mode="strict",
    max_nodes=5000, max_edges=10000, max_depth=12, max_results=1000,
)
with connection.session_scope(read_snapshot=True) as session:
    answer = related(session, SemanticQuery(**question), **options)
    evidence = explain(
        session, ExplainQuery(**question, target_euid=specimen_record.euid), **options
    )
```

Here `run` and `specimen_record` are already persisted. Use a caller-scoped
runtime connection. For the web runtime the corresponding session arguments
are `read_only=True, isolation_level="REPEATABLE READ"`. The reader does
not open a second transaction, commit, or retain a cursor. It batches the
active frontier per hop, applying roles, permissions, domain, issuer and
tenant restrictions before taking a limit. `tenant_scope=None` confines
all rows to the root tenant. To include approved shared rows, pass the
trusted scope from `configured_graph_tenant_scope` on the host's effective
configuration. Database permissions and the supplied predicates still apply.

A complete answer covers only the **declared visible local scope**. A caller
who can see a subset gets conclusions supported entirely in that subset.
If the requested report requires coverage the caller lacks, the host must
deny the operation or supply `coverage_complete=False`. The reader never
probes hidden records. A missing and an invisible root produce the same
`LookupError`. An unknown predicate, role or rule version fails explicitly.
A visible root outside the predicate's source role has no such conclusions.

| Required request bound | Meaning | Maximum |
| --- | --- | ---: |
| `max_nodes` | Distinct local instances, including the root | 10,000 |
| `max_edges` | Matching directed native steps examined across layers | 50,000 |
| `max_depth` | Physical lineage steps per witness | 32 |
| `max_results` | Distinct matching endpoints after the role or target filter | 10,000 |

The four bounds are specific to this operation. Existing graph search limits
stay unchanged. A result filter only selects endpoints and never prunes a
necessary intermediary. The root is excluded from its own answers.

## Expose the same reads to HTTP callers

Install the `api` extra. Mount the router with authenticated dependencies
that reject unauthorized access on **all** routes. No GUI import or prior
browser request is required.

```python
from daylily_tapdb.web.semantics import semantic_router

app.include_router(semantic_router(
    registry=registry,
    session_dependency=authorized_read_snapshot,
    visibility_dependency=authorized_visibility,
    tenant_scope=tenant_scope,
))
```

The host's `authorized_read_snapshot` dependency yields the scoped
SQLAlchemy session for this request. `authorized_visibility` returns
`SemanticVisibility` for the same authenticated principal. The caller cannot
supply an owner, SQL, policy, tenant list or new rule through the HTTP body.

| Method and route | Operation |
| --- | --- |
| `GET /api/semantics/v1/describe` | Return the installed service, version, roles, predicates and native bindings. |
| `POST /api/semantics/v1/related` | Accept the fields of `SemanticQuery`. Return distinct visible conclusions and their evidence. |
| `POST /api/semantics/v1/explain` | Accept the same fields plus `target_euid`. Return zero or one conclusion within that question. |

The default `strict` mode withholds an incomplete answer. Python raises
`SemanticIncompleteError` with `meta`. HTTP returns 409 with
`detail.code=incomplete_coverage` and `detail.meta`. An explicitly
`partial` query can return visible matches with `meta.complete=false`.
Inspect `restricted`, `truncated` and `truncation_reasons` independently.
An empty incomplete response cannot establish absence. A failed database
operation remains an error in either mode. HTTP 404 means the root was
unavailable in scope and 422 means the request or vocabulary was invalid.
The host retains its authentication and authorization errors.

## Interpret evidence after a correction

Read `meta.service_id`, `rule_version`, `root_revision`, `snapshot_at` and
`complete` together. The timestamp identifies the transaction start for
display. It is neither a commit watermark nor a reusable history token.
Within the same transaction, `related` and `explain` use the same snapshot.
A later call evaluates the current assertions and permissions again.

Each item includes a persisted identity, revision and template. A direct
claim uses one native mapping for the queried predicate. Inversion,
broadening, repetition over multiple rows and composites produce inferred
claims. A direct witness wins, then the shortest chain and then ascending
lineage UID sequence. The ordered `witness` carries each physical assertion,
direction, writer binding, role, endpoint identity and revision. A converging
answer appears once with one proof, even when other supporting paths exist.

Use the owner's [forward correction and history APIs](tapdb-11-integrity.md)
to withdraw or replace assertions. Deleted endpoints and edges, inactive
lineage and inactive v0 assertions cannot support a current answer. The host
owns any additional business state or effective-date policy. Once the first
support is withdrawn, a different visible chain may still prove the claim.
After the last support is withdrawn a fresh complete query omits the claim.
This operation does not interpret historical snapshots, infer remote facts
or make a lagging replica current.
