# Runtime template authoring and GUI API parity

TapDB's canonical GUI creates application templates through its published JSON
API. The runtime never calls the operator seed loader, changes the runtime
principal, provisions an allocator, or changes schema. Operator provisioning must
already grant the selected owner its exact prefix and allocation privileges.

```mermaid
flowchart LR
  GUI[Template editor / object editor] --> API[Published JSON APIs]
  Client[API client] --> API
  API --> Native[Native authoring / InstanceFactory / revision operations]
  Native --> DB[(Scoped TapDB objects, lineage and audit)]
  Operator[Operator CLI provisioning] --> DB
```

## Explicit identity and scope

The normalized configuration must contain `issuance_profile`. Its source is
`meta.issuance_profile`. Follow the [issuance guide](identity-and-scoping.md)
for version 1 profiles and version 2 site and role assignments. A new application
template explicitly declares its effective `instance_prefix`; the runtime never
rewrites it. Semantic four-part coordinates and polymorphic classes are
independent of this allocation prefix.

`owner_repo_name` is the governed object owner. `client_id` is the producing
service recorded in authenticated audit attribution. They are distinct values.
The connection's existing tenant, global-row, domain and owner controls remain
in force. Template definitions use native global template scope; the runtime
must already have permission to create them. Instance creation uses the
configured native tenant.

### When validation succeeds but Save fails

Validation checks the JSON shape. Save uses the authenticated actor and the
configured database login. A tenant-only login can read a visible definition
and still lack permission to create a global definition. A host admin role
does not grant that permission.

| Response from `POST /api/templates` | What to do |
|---|---|
| 403 | Check host admin access and the approved database scope. If PostgreSQL denied the write, ask the operator to provision the definition through the owning workflow. Keep operator credentials out of the host. |
| 409 | The coordinates already exist or conflict with a native constraint. Use a new version for a changed definition. |
| 422 | Correct the definition, issuance assignment or prefix provisioning reported by the API. |

The same PostgreSQL permission denial during an applied runtime repository
import returns 403. A refused insertion rolls back the pack. The database
retains its existing grants and row-level policies.

Reserved operational prefixes and installed native core template coordinates
remain operator-provisioned. A shared application prefix does not authorize
replacing native core definitions. Existing template coordinates, including
retired ones, are immutable; publish a new version instead.

## Published operations

All paths below are relative to the canonical GUI mount. Authentication is the
same host or native session used by the GUI; write endpoints require its existing
admin role. Configured scope and native revisions apply equally to both clients.

| Operation | API | GUI |
|---|---|---|
| Create template definitions atomically | `POST /api/templates` | New Template / Save |
| Validate definition JSON shape | `POST /api/templates/validate` | Validate |
| Create typed instance and declared children | `POST /api/create/{template_euid}` | Create Instance |
| Update object fields | `PATCH /api/objects/{euid}` | Name, status and JSON editors use the corresponding published operations |
| Replace object JSON | `POST /api/object/{euid}/edit-json` | Save JSON |
| Create lineage | `POST /api/object/{euid}/lineage` | Add lineage |
| Export repository definitions and receipt | `POST /api/templates/repository/export` | Export New Repository Pack |
| Import repository definitions | `POST /api/templates/repository/import` | API; runtime authoring path |

A template body is an object containing a nonempty `templates` array. Each item
requires `name`, `polymorphic_discriminator`, `category`, `type`, `subtype`,
`version`, `instance_prefix`, `instance_polymorphic_identity` and `json_addl`.
Optional native fields are `json_addl_schema`, `validator_ref`, `bstatus` and
`is_singleton`. Unknown fields and caller-supplied database identities are
rejected. The response uses contract `tapdb.runtime-template-authoring/v1` and
contains `inserted` plus the persisted template payloads and their real EUIDs.

The instance body contains an exact nonblank `name`, object-valued `properties`
and explicit boolean `create_children`. Creation goes through `InstanceFactory`
and the native template manager, retaining mapped types, native property defaults
and child layouts. The response supplies `instance_euid`, `template_euid`,
`template_code` and `record_revision`.

For an old or inactive definition, the database refuses the insert before
allocating an instance EUID. The factory reports `TemplateVersionError`.
The create API returns HTTP 409 with `X-TapDB-Error: template_version` and
the reason in `detail`. The service CLI and GUI use this API. A missing or
hidden template cannot be selected. See [creation rules](template-authoring.md#creating-instances).

Runtime template authoring and the regular instance factory construct the exact
SQLAlchemy class registered for the selected discriminator. They do not construct
a generic Python object carrying a different typed discriminator. The existing
native optional instance-class hint remains supported for bundled definitions;
runtime-authored definitions require that field explicitly. Unknown identities
fail. Natural-identity claims use the same class selection and native polymorphic
query when returning their persisted row.

JSON edits contain `apply`, `expected_revision`, a complete `json_addl` object and
an explicit `reason`. They update the actual object through the native revision
operation; they do not create an attribute-only repair record. Native history
retains the old and new values with actor, producer, operation and reason.

Lineage creation contains `related_euid`, `expected_revision`,
`related_expected_revision`, `direction` and `relationship_type`.
`direction: "parent"` means the related object is a parent of the addressed
object; `"child"` means it is a child. Canonical edge types require their native
`v0_edge` metadata. The response supplies the persisted lineage EUID and revision.
External-reference objects, saved queries and DAG views use their dedicated
native APIs, including their dedicated lineage operations.

The library entry point is
`daylily_tapdb.templates.runtime.author_templates(session, payload,
governance=..., issuance_profile=...)`. Its caller owns the existing native
transaction and attribution. It does not commit. Library template resolution
continues to use `TemplateManager.get_template` for exact four-part coordinates
and `get_template_by_euid` for persisted native identities.

Repository import explicitly selects `execution="runtime"` or
`execution="operator"` and supplies the issuance profile. The GUI API selects
runtime; the repository CLI selects operator. Existing repository receipts,
conflict handling and identical-definition skip behavior remain in that native
repository service.

## Backup form parity

Backup create, verify, rehearse, restore stage and restore apply forms submit to
the existing `/api/admin/backups` endpoints. Their service authorization,
operation results, receipts, staged plan fingerprints and required typed target
confirmation remain native. The GUI renders the API result and links any receipt
returned by that operation. A failed apply leaves the old apply form unavailable;
the operator reviews the failure and explicitly stages another attempt.

No backup operation is implied by installing this change. The duplicate HTML
POST mutation routes were removed; the HTML GET pages remain views.

## Embedding saved queries

`create_tapdb_gui_router` and `create_tapdb_gui_app` accept
`saved_query_executors`, an optional mapping of explicit executor names to native
`QueryExecutor` definitions. The mapping is passed to the canonical saved-query
router; hosts do not mount a second saved-query API. See
[saved queries](saved_queries.md) for definition ownership and execution contracts.

## Dedicated template identifiers

Canonical issuance can explicitly select a repository-owned `template_prefix`:

```yaml
meta:
  issuance_profile:
    version: 1
    mode: canonical
    template_prefix: RGT
```

This changes the EUID allocator for future templates in the configured
owner/domain. It does not change a template's `instance_prefix`, stored EUIDs,
relationships, audit identifiers or core-instance semantics. Application
instance prefixes remain declared by their native templates.

For a fresh target, use native `db-config update --issuance-profile-json` to
author the explicit profile before schema creation. The optional native
`db schema apply --claim-template-prefix` registers that selected canonical
template prefix to the configured owner. Complete the registry's historical
first-assignment review before making a new claim; conflicting ownership fails.

For an existing target, retain its old config and use the receipt-bound native
`db issuance-profile transition` operation with exact `--expected-profile-json`,
`--new-profile-json` and an absolute `--receipt` path. Supply explicit root
`--attribution`. Review the returned plan, then apply that same request and
receipt with `--apply`. Only after native success, update the configuration to
the returned new profile and restart its consumers. This replaces the 13.1
`db schema apply --adopt-template-prefix-from` path.

The transition supports canonical template-prefix changes and
`single_prefix` to `template_split`, preserving the instance policy and all
previous EUIDs. A later split profile may change its template prefix without
changing the base prefix. Native schema apply/migrate reconciles the 13.0.3 and
13.1 constraints; installing a package alone does not migrate a database.

Bloom's explicit split profile uses `prefix: BG` and `template_prefix: BTX`.
This is distinct from a canonical profile: every new non-template identity,
including lineage, audit and core instances, remains under its base prefix.
Runtime services retain constrained accounts and read-only registry mounts.
