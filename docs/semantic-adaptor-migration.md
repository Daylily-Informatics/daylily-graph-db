# Upgrading to TapDB 20.0.6

Start with [what semantic lineage changes](tapdb-20-release-notes.md).
Then identify the interfaces and writer permissions that each service uses.
A consumer can adopt a semantic read without changing who issues identifiers.
The database operator owns [migration and recovery](operator-migrations.md).

**FIG-1 / What can change before the first write?**

~~~mermaid
flowchart TD
    A[Identify the client, writer and source revision] --> B[Review owner rules and incompatible interfaces]
    B --> C[Choose provider version and operator procedure]
    C --> D[Provision approved templates and authenticated APIs]
    D --> E[Move read clients and review visible evidence]
    E --> F{Will issuance move?}
    F -->|No| G[Keep the current allocator]
    F -->|Yes| H[Fence predecessor and apply the holder decision]
    G --> I[Enable selected writers]
    H --> I
    I --> J[Owner records outcome and acceptance]
~~~

## Which release differences matter?

| Starting point | Adoption consequence |
| --- | --- |
| 19.0.3 | Consumers may still impose the earlier short export limit. Carry the 19.0.4 optional read-only principal and the 19.0.5 assertion-provenance behavior through readers, maintenance tools and restore clients. Update consumers before allowing longer writes. |
| 19.0.5 | Keep supported assertion provenance through 2,048 characters end to end. Preserve source, reference and assertion identities independently. A change to assertion proof leaves the target key intact. |
| 19.1.0 | Keep the current-template rule. The service writer policy supersedes per-version grants. This source integrates them with the 19.0.4 read-only login and 19.0.5 assertion-provenance changes. Reuse a prior identity at its original coordinates. Only the active highest numeric family version can create an identity. |
| 19.1.1 | Replace use of `db runtime-principal object-reference-access`. Review all tenant writers with instance insert access, including those never enrolled. An existing explicit revocation blocks migration. Resolve it with the owner under the previous release. |
| 20.0.0 | If a standalone registry update left the idle checkpoint behind, [supply the paired transition receipts](tapdb-19-release-notes.md#recognize-a-registry-revision-already-applied-to-the-active-member) when planning an in-place update. Other migrations keep the same request. |

### Which changes require an operator?

Before installing the [20.0.0 writer policy](tapdb-20-release-notes.md#who-can-create-an-object-reference),
compare the current tenant bindings, instance insert rights and active issuer
templates with historical approvals. Review newly eligible writers with
the owner. Preserve the original grants and revocations as evidence.
Read-only bindings retain SELECT only. Keep successor transfers and
allocator ownership independent of object registration.

Carry an existing reference to a historical 1.0.1 target using its stored
2.0 definition. New TapDB object references require the 3.0 template and
the owner-declared 2.0.0 target specification. Keep opaque import sources
on their own template. A rejected template selection is a
`TemplateVersionError` in Python or HTTP 409 with
`X-TapDB-Error: template_version` on the creation API. Select an eligible
template deliberately. A mapping with an existing record identity requires
an explicit owner migration to change its version.

The [successor procedure](grant-lifecycle.md) requires an installed v2
profile. Its reviewed transfer covers every writable APP, the original
sequences, predecessor and restore evidence. A holder's approval for one
APP cannot admit an entire multi-APP profile. Close the prior runtime
sessions before binding and create fresh sessions afterward.

A restored database retains its recorded writer, allocator history,
templates and labels. Installing the package leaves them unchanged.
The [reference guide](external-references-and-federation.md) distinguishes
opaque external identifiers from typed TapDB targets. Keep the original
identifier specification on existing data. Do not reinterpret external text
as a new native identifier.

## What changes in client code?

1. **Choose installation and authentication.** Keep a single distribution.
   Use the [API host](api-host.md) for an independent HTTP client. Enable the
   GUI extra only for presentation. Move integrity, principal and saved-query
   imports to the public web exports. Pass an absolute `config_path`.
   Each request uses one target for both authorization and database work.
   Update signed host sessions to supply username, email, role, `is_active`,
   `actor_kind`, `actor_issuer`, `actor_subject` and `tenant_id` (explicit
   null at the root). Reissue incomplete sessions through the host.
   Preserve existing admin and service-only decisions.
   Publish supported operations before presenting them in the GUI.
2. **Update graph consumers.** Import the current helper names from
   `daylily_tapdb.graph_contracts` or `daylily_tapdb.graph_contracts.v0`.
   New canonical metadata carries `TAPDB_V0`. Retain stored historical
   writer labels when reading, displaying or exporting prior evidence. No
   bulk relabeling or compatibility aliases are part of this change.
3. **Update web deployment settings.** Serve `tapdb-ui.js` with the
   corresponding templates. Embedded pages use `tapdb.ui.theme`,
   `tapdb.ui.theme.mode.` and `tapdb.ui.theme.service.` keys. A prior
   preference does not migrate automatically. Review the current
   [trusted domain list](../admin/domain_access.py). Move clients using
   removed suffixes to an approved origin or make an explicit host policy
   decision before cutover. Preserve authentication on every service route.
4. **Update provisioning inputs.** The [Aurora configuration](../daylily_tapdb/aurora/config.py)
   requires `tapdb-cost-center` and `tapdb-project`. Coordinate billing
   filters, tag policies and IaC with the operator. Changing the source
   configuration does not retag existing resources.
5. **Enable new readers by owner.** Provide a versioned [semantic registry](semantic-queries.md),
   read-only snapshot and visibility policy. Keep original assertion labels
   and query direction. A local proof ends at the typed reference. Configure
   [federation](federated-coverage.md) with named targets, scoped transport and
   revision-bearing owner replies. Save the definition without credentials,
   and let each run explicitly choose its coverage mode. Bind displayed
   results to the executed query, revision and mode. Restart a walk after
   a rejected continuation or a change in scope or owner contract.
6. **Enable new writers explicitly.** Seed the exact [installed templates](template-authoring.md)
   for each selected owner through the supported operator procedure. Register
   the seven reader types as needed and supply authorized profiles and complete
   [adapter definitions](ingestion.md). Mapper identity, typed key and policy
   changes require an owner migration. Keep receipt access available to
   callers who must retry a committed import. Resolve local edits and retired
   source links before appending another observation.
   Bind [input corrections](input-corrections.md) to the owner's registry,
   predicate and explicit input limit. Replace bare evidence identifiers
   with each authorized `euid` and observed `revision`. A stale decision
   requires a new review. Retain the original operation and its receipt.
7. **Decide writer continuity.** Keep [Meridian decisions](grant-lifecycle.md)
   separate from acknowledgements and applied permissions. During disconnection
   retain the last applied grant. A suspended predecessor must be fenced
   before a replacement receives the continuing allocator. Use the existing
   [handoff procedure](writer-handoff.md) and keep a restored inspection copy
   unable to issue.

## How does recovery differ before and after a write?

Before new data or issuance changes, a compatible earlier read client can
remain on the existing service. Once the new writer has committed, keep
its identities, labels, evidence, operation keys and allocator continuity.
Stop the affected operation using its owning controls. Locate any committed
receipt before deciding whether to replay. Correct disputed inputs forward.
Do not delete imported history or rewind a shared cluster to remove one
service's records. A writer transfer uses the applicable operator recovery
receipt and [typed migration procedure](typed-migrations.md).

Record the provider version, client pin, enabled operations, writer decision,
operator outcome, deployment and owner acceptance separately. The
[local study](studies/semantic-postgres/README.md) covers two fixed paths
and an owner-defined semantic API on PostgreSQL 16.14. Apply the
[measurement design](semantic-evaluation.md) to the selected deployment
before setting performance targets. PostgreSQL remains the production store. A disposable
projection and licensed GraphDB belong only to evaluation.
