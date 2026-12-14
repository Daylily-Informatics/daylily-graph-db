# Upgrading to TapDB 15

TapDB 15.0.0 is a breaking Python and operator release for Python 3.12 or newer.
It requires `meridian-euid==2.0.2`. The [package release](https://github.com/lsmc-bio/meridian-euid/releases/tag/2.0.2)
updates the [registry reference to 0.3.0](https://github.com/lsmc-bio/meridian-registry/releases/tag/0.3.0).
The codec, checksum and identifier grammar still follow specification `2.0.0`.
Keep `spec_version` at `2.0.0` for that contract.

Keep the selected registry revision, local holder policy, assigned grants and
existing issuance profiles. A reference update neither selects a snapshot
nor activates reserved prefixes. The allocator SQL retains its original
implementation reference. This dependency patch requires no database change
and leaves persisted identifiers unchanged.

The [2.0.2 migration guide](https://github.com/lsmc-bio/meridian-euid/blob/2.0.2/reference-implementations/python/README.md#moving-from-1x)
and [2.0.0 Base23 vectors](https://github.com/lsmc-bio/meridian-euid/blob/2.0.2/test-vectors/base23-2.0.0.json)
are the implementation references. Historical vector-set numbers describe
test collections. They do not select the wire contract for an object.

## Select the contract before decoding

```mermaid
flowchart LR
  A[Exact input] --> B{Authorized binding}
  B -->|Historical row| C[Original 1.0.1 reader]
  B -->|Declared 2.0.0| D[Meridian Base23]
  B -->|Unavailable or ambiguous| E[Unresolved]
  C --> F[Typed record and lineage]
  D --> F
  G[Local policy and assigned grants] --> H[Prospective allocation]
  H --> I[Persist declared key with owner]
```

Use a typed selector and fetch by the exact persisted string in the caller's
authenticated scope. UID and machine UUID remain separate selectors. Do not
trim the input, case-fold it, infer a type from a prefix, pick an algorithm
by counting hyphens or retry another parser on error. A SITE is allocation
provenance. It cannot select the database, owner, tenant or principal.

| Prior call or assumption | TapDB 15 contract |
| --- | --- |
| `parse_euid(value)` | `parse_euid(value, spec_version=declaration)` returns immutable parts |
| Unqualified validation | `validate_euid(value, spec_version=declaration)` checks syntax. Use authorized lookup for access. An explicitly empty allowed domain set denies all. |
| Prefix-based formatting | `format_euid(site=site, app=app, x=allocated_integer, spec_version="2.0.0")` formats an already allocated integer. Only the native writer issues a key. |
| Assumed external object format | Supply `target_euid_spec_version` to `TapDBObjectTarget` and `external_euid_spec_version` to exact reverse search. Carry the declaration with the remote projection. |
| CLI identifier cleanup | Pass the exact value from the owner to `objects get --actor ACTOR --euid` or `templates export --euid` with root `--config`. Unpadded, case-sensitive input is required. |

Use the scoped database binding for a native row. Its nullable historical
column reserves SQL NULL for the specifically retained 1.0.1 reader. This
rule is local to migrated native records. An absent declaration in a foreign
payload gives no such authority. Historical two- and three-separator keys
retain their original checksums. The new reader uses the declared 2.0.0
alphabet, including L, with one to four uppercase letters per SITE and APP,
a positive signed BIGINT encoded without padding, and a check letter.
Preserve integer precision, using decimal text across transports with limited
integer precision. Surface VERSION, CHARACTER, STRUCTURE, NONCANONICAL,
RANGE and CHECK errors separately from lookup, denial and availability.

Treat the check letter as a transcription aid. In historical v3 a swap of the
last body symbol and the check can pass. With the hyphens fixed, the
[2.0.0 checksum](https://github.com/lsmc-bio/meridian-euid/blob/2.0.2/SPEC.md)
detects every swap of unequal letters through 24 printed bytes. At the
25-byte maximum the first SITE letter and CHECK have equal weight and can
trade places undetected. Always resolve the complete, unchanged text against
the authorized owner. Never correct a scan by guessing a nearby key.

## Prepare a database

1. Keep the explicit runtime and operator target configurations separate.
   Preserve the issuer, holder, registry revision, allocation floors and
   receipts with the recovery set. Check the constraints in
   [service readiness](service-readiness.md) for the selected database path.
2. For an empty database use `db create`, `db schema apply` and `db data seed`
   against the selected configuration. Schema application sets the operator's
   default privileges before it creates tables and sequences. It commits the
   objects, initial migration records, issuer binding and runtime grants in
   one transaction. If binding fails, correct the reported configuration or
   grant and repeat schema application on the same empty target. Reapplication
   never stamps missing migration records on an existing installation.

   For an existing database use the
   [operator migration procedure](operator-migrations.md) with the existing
   writer fence, preflight, receipts and recovery authority. Older supported
   databases first reach the pre-adoption boundary using the packaged
   10.1.11 SQL dependencies. Complete explicit integrity adoption before
   applying later migrations. Never bootstrap over unadopted history.

   Allow a maintenance window, free disk space and WAL capacity for the
   stored lineage endpoints. Adding these columns rewrites `audit_log` and
   `tapdb_history_baseline` once per populated table under a DDL lock.
   They project the original typed lineage state. Row security and the
   historical snapshot still govern which revision can be read. The
   additional columns count toward backup inventory limits.

   The upgrade also updates row security on instances and lineage.
   PostgreSQL resolves the domain, issuer and allowed tenant IDs once per
   statement. Each row must still match the domain and issuer and be either
   global or in the allowed tenants. Write checks remain unchanged. Prepare
   the runtime binding against the upgraded policies.
3. Keep all original keys, references, audit rows and sequence positions.
   The migration installs versioned allocation support. It does not switch
   profiles. Keep existing services on their explicit version 1 profiles until
   all of their readers can accept declared 2.0.0 keys. A version 1 profile
   still requires its historical policy and prefix inputs.
4. When separately authorized, specify profile version 2, mode `canonical`,
   `spec_version` equal to `2.0.0`, `site`, `registry_revision` and
   `role_prefixes` with `generic`, `template`, `lineage` and `instances`.
   Obtain the exact local domain policy and assigned-only prefix export for
   that revision. Include the deployment environment and required holder
   authorization. The assigned APP must match the issuer and environment for
   every role. Do not reuse version 1 override fields or edit the export to
   create a grant.
5. Use the native `db issuance-profile transition` plan and apply process.
   Supply root `--config` and `--attribution`, the old
   `--expected-profile-json`, the proposed `--new-profile-json` and an
   absolute `--receipt`. Keep the old configuration through review and apply.
   When using TapDB 17 for a format change, follow the
   [explicit acceptance procedure](identity-and-scoping.md#review-an-euid-format-change).
   Use `--apply --accept-euid-format-change 2.0.0` for the approved v1 to v2
   transition on 17. For a same-format change use `--apply` alone. Update the
   operator and runtime profiles only after success. Do not switch an
   established version 2 issuer back to historical issuance. The transition
   retires surplus writer grants from the previous profile. If the reviewed
   grant inventory has changed, stop and obtain a fresh plan before applying.

Runtime binding compares the installed issuer for the selected domain and
owner with the complete requested profile. Reusing the same sequence names
cannot authorize a different SITE, registry revision or role mapping.
Fresh schema provisioning commits issuer binding and runtime grants together.
A conflicting issuer requires the reviewed transition above. Reapplying
schema cannot change it.

The version 2.0 object-reference template retains the historical target
contract. Version 3.0 explicitly carries the remote 2.0.0 declaration.
Opaque identifiers remain distinct. Use typed external-reference instances
and `generic_instance_lineage` for cross-service assertions. The operator
command `db runtime-principal object-reference-access` requires an explicit
`--template-version` and reviewed grant or revoke receipt. Revoke the old
writer enrollment before granting a different one. Do not rewrite old links.

### Template allocation diagnostics

Two issuers can seed the same canonical reference coordinates and use the
reserved `XRF` prefix. Each issuer still needs its own active template.
An operator can see both definitions. Select through `TemplateManager` in the
intended issuer's transaction and create references through
`ExternalReferenceService`.

* **Template unavailable** means that no live template with the supplied UID
  matched the transaction's domain, issuer and visibility. Check the selected
  scope and its seeded template. The error does not reveal whether a different
  issuer owns the UID or a row has been retired.
* **Missing template instance_prefix** means the allocator found a live,
  scoped template but its required prefix is absent or blank. Review the
  definition with its owner. Changing prefix ownership cannot make a foreign
  template available.

## CLI and Cognito migration

TapDB uses [CLI Core 3.0.3](https://github.com/Daylily-Informatics/cli-core-yo/blob/3.0.3/docs/migration-v3.md).
Place global flags before the command, for example
`tapdb --config "$TAPDB_CONFIG" --json info`. On success, read the JSON
result from stdout. On failure, use the exit status and stderr. For commands
that support previews, `--dry-run` returns the planned result without
applying it or persisting a receipt. Run the explicit planning command
without that flag when you need a durable operator receipt.

The `cli` extra installs `daylily-auth-cognito[cli]==4.0.0` for
administration. The `gui` extra pins `daylily-auth-cognito[web,cli]==4.0.0`.
Select a flat Daycog config and use explicit callback URLs. Update scripts
to deliver new credentials through private files and to specify the email
verification state when adding a user. See the [TapDB command guide](daycog.md)
and [Cognito migration guide](https://github.com/Daylily-Informatics/daylily-auth-cognito/blob/4.0.0/MIGRATING_TO_4_0_0.md).

## CLI configuration

Use `tapdb --config CONFIG db-config init` for new operator-managed files and
`tapdb --config CONFIG db-config update` for explicit updates. Supply
`--issuance-profile-json` when creating a file. To retain canonical version 1
allocation, the exact value is `{"version":1,"mode":"canonical"}`. Existing
database bindings can only change through the reviewed transition. The
embedded Typer application exposes the configuration group as `config`.
The installed command uses `db-config` because the CLI framework owns `config`.

Supply `--actor` for object commands. An operating-system login no longer
supplies the actor. For writes, also provide the root `--attribution` file.
Each `objects update --set` accepts one field and one JSON value, for
example `--set 'name="Reviewed"'`. Duplicate fields and unquoted strings fail.
See [reviewed scope correction](reviewed_scope_correction.md) for the required
operator tenant and revision, and [saved queries](saved_queries.md) for
versioned DAG view selectors.

Backup callers using `snapshot_transaction()` receive a connection and an
exported snapshot. A failed snapshot export propagates the PostgreSQL error.
A dump must use the exporting connection's route. No replacement transaction
is started on failure.

## Runtime ownership

Keep one explicitly configured engine per target and credential policy.
Use `TAPDBConnection.session_scope(commit=True)` for a bounded write and
the normal read scope for reads. Provide an explicit issuance profile and
attribution for native writes. Do not retain an ORM session, actor or template
row across requests or targets. The web runtime owns pooled engines and
disposes them at shutdown. IAM authentication resolves credentials when a
physical connection opens. Runtime transactions install the ordered local settings and check the
runtime role in one statement. The query consumes all settings before
calling the schema-qualified role assertion. Any failure aborts the
transaction. Operators retain a separate authority check.

Use the exact `euid` parameter of `search_objects` for a known key. A free-text
`q` still searches within each eligible field and can visit every visible row.
For printable ASCII terms without wildcards or escapes, PostgreSQL first
tests the combined text and then checks the original fields on candidates.
The field boundary, wildcard behavior and keyset cursor are preserved.
Only lineage can match a relationship type.

Repeated layout children share successful template and imported action
lookups within the same transaction, owner, domain, tenant and sibling group.
Each child still gets independent properties, action parameters, execution
history, lineage and audit records. Creation and issuance order are unchanged.

An exact natural-identity replay returns the original winner. A lifetime
singleton that has been retired raises `SingletonRetiredError` with the
original instance. Do not allocate a replacement on retry. Resolve an
uncertain commit against the original request before trying another write.

Descendant walks include the visible active root and each active reachable
child once. The undirected lineage result retains unique edges and minimum
hop depths. DAG rendering retains the documented cycle and truncation rules.
The native graph routes open a read-only repeatable-read transaction before
lookup. A caller supplying a session owns its isolation and lifetime. Keep
the snapshot short and materialize the result before releasing it.

## Embedded applications

For [native sign-in](cognito-native-admin.md), complete or restart pending
sign-ins during cutover. Sign in again after upgrading from 14.x. Login
state and password challenges belong to the selected target. A change of
database, schema, owner, tenant, issuance policy or Cognito pool/client
requires a fresh sign-in. Rotating the database password alone keeps the
same target.

Host applications keep their own sign-in flow. Provide an active host
identity with access to the configured tenant. Map the verified principal
to `actor_issuer` and `actor_subject` in the [host bridge](integration-and-embedding.md).
The host verifies its own sessions and owns application grants, sign-in
and logout. Test those flows in the host application. TapDB accepts the
verified host identity through the bridge. No shared login broker, private
repository or deployment of another product is required.

Database metrics use the explicit engine configuration even when the caller
has no CLI context. Each target has its own queue, dropped count and rotating
TSV file. The filename includes an opaque target digest and the period start.
Existing unscoped TSV files remain on disk and stay outside the target view.
Use `current_metrics_path("target", config_path=path)` for the selected file.

The administrative Meridian validation response contains only the submitted
values, syntax and prefix results, domain and registry metadata. Clients
must supply their own approved database configuration. The readiness page
and API use the signed-in administrator as the database actor.

## Outbox workers

`dispatch_batch` returns a claim count. Zero means an idle poll. A failed
claim raises. Each destination has an independent result, even when several
share one payload. The transport must return `DeliveryResult`. A rejection
is distinct from a non-retryable transport failure, which goes directly to
dead letter. A retryable transport failure observes the existing attempt limit.

Custom workers must replace unconditional `mark_received(session, row_id)`
and the other `mark_*` completion calls. Capture the token and attempt before
committing the claim and delivering outside the claim transaction.

```python
applied = mark_received(
    session, row_id, claim_token=token, attempt_no=attempt,
    receipt_machine_uuid=receipt_uuid,
)
```

The boolean is false for a stale claim. The dispatcher records the original
attempt and token in the same transaction, even if another worker already
owns the row. Never reapply an old receipt or schedule a retry after a false
result. The execution row records the winning outcome. Consumers still need
idempotent handling for a repeated external delivery.

## Recovery and publication

Inventory capture reuses canonical field encodings and processes ordered
receipt hashes a row at a time. Restore shares repeated immutable text.
The full evidence document still occupies memory. The existing receipt
format, exact numeric evidence and configured inventory limits still apply.

Continue using the native backup and restore procedures and the original
receipt journal. A refused backup provides no restore point. Preserve the
declared evidence version, including the historical representation of decimal
values. Reconcile a migration interruption against the original target, plan,
command index and attempt through `migration-run reconcile` before any retry.
A restore requires its own runtime binding and acceptance. Do not reopen a
quarantined database outside the native recovery controls.

For an application table carrying EUIDs, preserve a declaration for each
stored key. An extension cannot use SQL NULL to select the historical
contract. Its sampled keys require an explicit `1.0.1` declaration or
`2.0.0` and the original SITE and registry revision. An unresolved
declaration blocks staging even with a prefix ownership override. Preserve
the original evidence and resolve the declaration with its issuing owner.

Release maintainers pass the exact annotated numeric tag and a new absolute
output directory to `bin/release_build.sh`. The script builds the selected
Git archive through setuptools-scm and emits a wheel and a source distribution.
Publication changes no consumer pin, service or live database.
