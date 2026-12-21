# Hosting the TapDB management API

An owning service can publish every TapDB management operation to an authorized
HTTP caller without running a browser, starting a GUI server or installing
Cognito. A single Python distribution supplies these profiles.

| Host | Install | Entry point | Authenticator |
| --- | --- | --- | --- |
| Library or local CLI | `daylily-tapdb` | Python services or `tapdb --config` | Explicit target and authorized database role |
| Management API | `daylily-tapdb[api]` | `daylily_tapdb.web.create_tapdb_api_router` | Owning service dependencies, including non-browser credentials |
| Semantic reads | `daylily-tapdb[api]` | `daylily_tapdb.web.semantic_router` | Owner-authorized snapshot and visibility dependencies |
| Native GUI | `daylily-tapdb[gui]` | `tapdb ui` or `create_tapdb_gui_app` | Native TapDB actor and login policy |
| Embedded GUI | `daylily-tapdb[gui]` | `create_tapdb_gui_app` with `TapdbHostBridge` or direct `create_tapdb_gui_router` | Authenticated host session |
| Additional storage clients | `daylily-tapdb[aurora]` or `daylily-tapdb[ingestion]` | Selected connection or source reader | Explicitly configured owner credentials |

The API extra adds FastAPI. The host supplies its ASGI server, transport
security, request middleware and lifetime. The GUI extra adds browser login,
presentation and standalone serving. Installing a source client grants no
read or issuance rights.

## How does a client ask why two records are related?

Mount the [semantic router](semantic-queries.md#expose-the-same-reads-to-http-callers)
explicitly with the service's registry, tenant scope and authenticated
dependencies. Installing the API extra or mounting the management router
alone does not publish the service's vocabulary.

1. Use `GET /api/semantics/v1/describe` to discover the owner, rule version,
   roles and allowed predicates.
2. Send the selected predicate, `rule_version`, persisted root and bounds to
   `POST /api/semantics/v1/related`. Check `meta.complete` before treating an
   empty set as evidence of absence.
3. Use `POST /api/semantics/v1/explain` with the same question and a
   `target_euid` to examine one conclusion. Each request reads a fresh
   snapshot. Keep the original response when the exact review matters.

A strict query that cannot cover the requested scope returns HTTP 409
with `detail.code=incomplete_coverage`. Show the gap to the caller.
Changing to partial mode requires an explicit caller choice.

## Where does a request go?

```mermaid
flowchart LR
    A[Automation] --> H[Host credential verifier]
    B[Browser] --> S[Host or native session]
    S --> P[Presentation]
    P --> R[Management API]
    H --> R
    R --> O[Owning service]
    O --> D[(PostgreSQL or Aurora PostgreSQL)]
    O --> E[Service result or receipt]
    E --> A
    E --> P
```

The GUI renders the registered endpoint handlers in process or calls their JSON
routes. The first configuration lookup binds a private snapshot of the explicit
target for that request. Authentication, tenant scope, administrative settings,
backup settings and the runtime pool use the same snapshot. A configuration
rotation takes effect for new requests. Each request gets its own actor and
transaction, including when a pooled engine is reused.
Authorization and business decisions belong to the owner. A form, page visit
or stored browser draft never establishes permission.

## Install a management router

The host supplies two FastAPI dependencies. This function accepts those
dependencies directly so it cannot infer credentials, a target or a policy.

```python
from collections.abc import Callable

from fastapi import FastAPI
from daylily_tapdb.web import create_tapdb_api_router


def install_management(
    app: FastAPI,
    *,
    config_path: str,
    verified_actor: Callable,
    authorize_admin: Callable,
) -> None:
    app.include_router(
        create_tapdb_api_router(
            config_path=config_path,
            require_user=verified_actor,
            require_admin=authorize_admin,
        ),
        prefix="/tapdb",
    )
```

Supply the absolute path of the selected target. The example exposes
`/tapdb/api/search`. For a GUI already mounted at `/tapdb`, expose the
automation router at a distinct prefix or a separate host. Give the
[service CLI](service-cli.md) the corresponding URL. A GUI cookie is unnecessary
for an independently authenticated service request. A host can also accept
both credentials at one URL by verifying them in its bridge resolver.

A direct GUI router supports FastAPI's `include_router(..., prefix="/console")`.
When its parent application is mounted at `/owner`, the page, links, JavaScript
and API all use `/owner/console`. Anonymous HTML requests redirect to login.
Anonymous requests to `/owner/console/api` routes receive JSON with HTTP 401.

Publish the [DAG v2 routes](integration-and-embedding.md#dag-v2-auth)
separately with `mount_tapdb_dag_surfaces` and an explicit authenticated
dependency. In a direct router mount the host supplies the DAG routes the
graph and combined-search clients use. The full GUI app installs its own local
DAG surface. Service discovery still belongs at the service root.

### Verified principal

`require_user` verifies the credential, checks the requested operation and
returns a mapping. Use the host's verified account and grants. Never pass through
request JSON, unverified headers or display labels as authority.

| Field | Contract |
| --- | --- |
| `username` | Exact nonempty audit display name. Optional `email` is also used in backup receipts. |
| `actor_kind` | `human` or `service` |
| `actor_issuer` and `actor_subject` | Exact, stable values from the verified identity. Email cannot substitute for either. |
| `role` | `user` or `admin`. Admin includes broad audit and saved-definition visibility. Grant this only to authorized target administrators. |
| `is_active` | Boolean `true`. `require_password_change` blocks operations while set. |
| `tenant_id` | Explicit canonical UUID string matching the bound primary tenant. Use explicit JSON `null` only for the root binding. |
| `additional_tenant_ids` | Entire authorized list of additional canonical tenant UUIDs for a multi-tenant runtime. |
| `allow_global_claims` | Must be explicitly `true` if the runtime admits global rows. |

**Host migration.** Supply the same explicit identity to the API dependency,
the GUI bridge resolver and any signed shared-host session. Include the exact
username even when an email address is present. An unknown role, omitted
activity flag, omitted tenant or missing actor kind prevents admission.
Signed shared-host cookies carry these fields in `user_data` along with the
email used to find the local account. An existing local account may restrict
the signed role. A signed session must satisfy the host contract before
account lookup or provisioning.

`require_admin` applies the host's additional decision for administrator
routes. It must return `True` or the same verified admin principal, or raise
a FastAPI `HTTPException`. A decision for another subject cannot replace the
transaction actor. Neither dependency may grant a caller service-only rights
or skip a required human decision.

**A connection role determines the SQL visibility boundary.** The
[PostgreSQL binding](../schema/rls.sql) matches the full configured tenant set.
Selecting a single member in a query does not narrow that binding. An actor
authorized for just one tenant must use an explicitly bound target for that
scope. Access to a multi-tenant management host requires authorization for its
entire scope. The GUI host resolver must carry the same scope, issuer and
subject. Native login uses the local actor identity established by TapDB.

### Optional routers and saved queries

- Supply `additional_routers=(router,)` for explicitly selected APIRouters.
  Each runs under the host user dependency. Keep each router's own grants,
  tenant selector, visibility, transaction and service-only requirements in
  force. The host registers these dependencies when constructing the router.
  Mount a capability separately when it has a narrower independent policy.
- Supply `saved_query_executors` at startup. Only registered executors are
  callable. Supply `owner_validators` for owner-approved integrity operations.
  No client can install either through a request.
- A host exposing only saved definitions can mount
  `daylily_tapdb.web.saved_queries_router(config_path=..., require_user=..., executors=...)`.
  Its dependency must authenticate, enforce active status and tenant grants,
  and provide the complete actor and explicit tenant. The service scopes
  definitions and visibility to that tenant and principal. A registered custom
  executor must restrict its own query to the authorized principal.
- Use `daylily_tapdb.web.saved_query_principal(user, conn)` to bind a verified
  actor to a request connection. It replaces the private `_principal` import.
  Use `daylily_tapdb.web.authenticated_attribution` and
  `daylily_tapdb.web.integrity_router` in API hosts. Both are independent of
  GUI imports. For an independent integrity mount, the host supplies the full
  user and administrator checks itself.

## Which API backs each action?

Paths below are relative to the mount. **User** includes authorized admins.
**Admin** requires both the administrator role and the appropriate owner
decision. An application can further restrict these operations.

| GUI feature | Supported routes | Scope and input |
| --- | --- | --- |
| Home and audit | `GET /api/admin/overview` and `GET /api/audit` | User. Audit filters include `euid`, `changed_by`, `operation_type`, `limit` and `cursor`. Ordinary readers see their own activity. |
| Search | `GET /api/search` and `POST /api/dag/combined/v1/search` | User. Bind filters and pagination to the authorized scope. Combined search uses the DAG mount. |
| Graph and object details | `GET /api/graph`, `GET /api/object/{euid}/graph`, `GET /api/object/{euid}` and `GET /api/dag/v2/object/{euid}` | User. Graph limits and relationship cursors apply. Layout, focus and local download are presentation operations. |
| Template catalog and editor | `GET /api/templates`, `GET /api/templates/seed`, `POST /api/templates/validate` and `POST /api/templates` | Catalog is user-readable. Other operations require admin. Submit a template pack. Shape validation grants no issuance rights. |
| Repository operations | `GET /api/templates/repository/status` and `/api/templates/repository/download`, `POST /api/templates/repository/export` and `/api/templates/repository/import` | Admin. Supply `repository_pack` for status, export or import. Import requires `apply: true` to persist. Download accepts optional `euid`. |
| Create instance | `GET /api/create/{template_euid}` and `POST /api/create/{template_euid}` | Admin. The POST body requires `name`, `properties` and explicit `create_children`. |
| Governed update and soft delete | `PATCH /api/objects/{euid}` and `DELETE /api/objects/{euid}` | Admin. Send `changes` for updates. Supply `expected_revision` and explicit `apply` in the body for PATCH or query for DELETE. |
| Edit name, status or JSON | `POST /api/object/{euid}/name`, `/api/object/{euid}/status` or `/api/object/{euid}/edit-json` | Admin. Supply `name`, `bstatus` or `json_addl` with revision and apply intent. JSON changes require a reason. |
| Add lineage | `POST /api/object/{euid}/lineage` | Admin. Include `related_euid`, `direction`, `relationship_type` and both expected revisions. The service owns edge validation and persistence. |
| Inspect and assess | `GET /api/object/{euid}/editor-data` and `/api/object/{euid}/repair-recommendations`, `POST /api/object/{euid}/assess` and `/api/object/{euid}/revalidate` | User. Assessment accepts `validator_ref` and `context` and does not mutate the subject. |
| Repair | `POST /api/object/{euid}/repairs` | Admin. Send `repair_payload`, `reason` and explicit apply intent. |
| History, references and corrections | `POST /api/integrity/read/{operation}` and `POST /api/integrity/write/{operation}` | User reads and admin writes. Only the matching service operation set is accepted. The owner enforces correction intent, conflict and replay rules. |
| Runtime and registry | `GET /api/admin/readiness`, `/api/admin/inventory`, `/api/admin/metrics`, `/api/admin/runtime` and `/api/admin/meridian/validate` | Admin. Meridian accepts `euid`, `spec_version` and `prefix`. It reports syntax and registry facts. A lookup grants no issuance authority. |
| Backup inventory and evidence | `GET /api/admin/backups`, `/status`, `/health`, `/plan`, `/receipts/{receipt_id}` and `/{ref}/restore` | Admin. Review the service plan, evidence and target before any authorized restore. |
| Backup operations | `POST /api/admin/backups` and `POST /api/admin/backups/{ref}/verify`, `/api/admin/backups/{ref}/restore/stage`, `/api/admin/backups/{ref}/restore/apply` and `/api/admin/backups/{ref}/rehearse` | Admin. Preserve the recovery service's exact staging fingerprint, approvals, target confirmation and evidence. The backup service records receipts. |
| Saved queries and DAG views | `GET /api/saved-query-executors`. `GET` and `POST` on `/api/saved-queries` or `/api/dag-views`. `GET`, `PUT` and `DELETE` on `/{euid}`. `POST` on `/{euid}/variants` and `/{euid}/run`. `GET` on `/{euid}/revisions/{revision}`. `PUT /api/dag-views/{euid}/query` | Tenant and ownership policy applies. The executor endpoint describes accepted definitions and parameters. Run and edit requests carry expected revisions. |

Saved query and view member paths extend their collection. Native login,
signup, logout and password challenges belong to the identity provider's
interactive flow. They are never prerequisites for a service credential.
Static assets, help, navigation and editor focus have no business operation.

## Errors, receipts and recovery

The same management handlers return the owning service's payload and receipts
to both clients. Follow the endpoint's success status. Preserve a returned
receipt, cursor, revision or operation ID where the service requires it. A
dry run has no write receipt. Do not replay a mutation after an uncertain
transport outcome without following that operation's own recovery contract.

Missing credentials return `401`. Authorization or tenant denial returns
`403`. Malformed bodies return `400` or `422` according to the endpoint.
A missing object returns `404`. Stale revisions and recovery conflicts use
`409`. Creation rejected for a template version conflict returns `409` with
`X-TapDB-Error: template_version`. Resolve the intended template version before
submitting a new creation request. An unavailable operation can return `503`. Preserve the response
`detail` and service-specific recovery information. See the
[backup contract](backup-and-recovery.md) for the operator workflow.
