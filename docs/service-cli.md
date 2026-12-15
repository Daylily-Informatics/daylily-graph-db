# Saved queries, DAG views and templates from the CLI

Use `tapdb service` to call the same host APIs as an interactive client. The host
owns authentication, tenant scope, permissions and audit attribution. No direct
database connection or previous GUI visit is needed.

## Choose the host

Use an HTTPS host that accepts bearer tokens and supplies the authenticated
principal to its TapDB routes. A session-only deployment needs that host
integration before using this transport. The CLI never reads browser cookies,
follows redirects or discovers other service origins.

Set `ENDPOINT` to the absolute path of a trusted JSON file. Substitute the
service ID, HTTPS origin, mount prefix and token variable for the intended host.
Omit `prefix` for routes mounted at the origin root.

```json
{
  "service_id": "example",
  "base_url": "https://example.test",
  "prefix": "/tapdb",
  "token_env": "TAPDB_SERVICE_EXAMPLE"
}
```

Supply the host-issued token through the named environment variable. Keep the
token out of the endpoint document, arguments and saved query definitions.

```bash
tapdb --json service executors --endpoint "$ENDPOINT"
tapdb --json service list --endpoint "$ENDPOINT" --kind query --limit 25
```

## Read and run a saved definition

Use an issued `euid` and the corresponding `record_revision` from the service.
Pass `page.next_after_uid` as `--after-uid` to continue listing. A null value
ends the list. The following example takes `QUERY_EUID` and `QUERY_REVISION`
from the same selected query. Set `RUN_REQUEST` to an absolute path for an
input file you control. The parameters shown use the built-in object search
executor.

```bash
tapdb --json service get --endpoint "$ENDPOINT" --kind query --euid "$QUERY_EUID"
jq -n --argjson revision "$QUERY_REVISION" \
  '{expected_revision: $revision, parameters: {limit: 25}}' > "$RUN_REQUEST"
tapdb --json service run --endpoint "$ENDPOINT" --kind query \
  --euid "$QUERY_EUID" --request "$RUN_REQUEST"
```

For a view, supply `--kind view`, the view EUID, its `expected_revision` and
the bound query's `expected_query_revision`. Use the executor schemas for
host-specific parameters.

## Command reference

Every command requires `--endpoint`. Every POST, PUT and DELETE accepts the
corresponding JSON object in `--request`. The collection is `/api/saved-queries`
for `--kind query` and `/api/dag-views` for `--kind view`. A member appends the
issued `--euid` to its collection.

| Command | API | Inputs beyond the endpoint and resource selector | Write |
| --- | --- | --- | --- |
| `executors` | GET `/api/saved-query-executors` | None | No |
| `list` | GET collection | Optional `--limit` (1–100) and `--after-uid` | No |
| `get` | GET member | None | No |
| `revision` | GET member `/revisions/{revision}` | `--revision` and optional `--epoch` | No |
| `run` | POST member `/run` | Observed revision(s) and executor parameters | No |
| `create` | POST collection | Name, definition and optional description | Yes |
| `edit` | PUT member | Replacement body with `expected_revision` | Yes |
| `delete` | DELETE member | `expected_revision` for soft deletion | Yes |
| `variant` | POST member `/variants` | Name, source revision and optional changes | Yes |
| `bind` | PUT `/api/dag-views/{euid}/query` | View `--euid`, `expected_revision`, `query_euid` and `expected_query_revision`. To unbind, use a null query EUID and omit the query revision | Yes |
| `template-validate` | POST `/api/templates/validate` | Template pack. Read the returned `valid` and `issues` fields | No |
| `template-create` | POST `/api/templates` | Template pack | Yes |

Writes require `--apply`. A revision conflict requires reviewing current state
before choosing whether to resubmit. Template operations require administrator
access. Validation checks shape only. Publishing also requires approved
coordinates, prefix ownership and database authority.

See [saved query definitions and ownership](saved_queries.md) and
[runtime template packs](runtime_template_authoring.md) for request examples.

## Administrative reads and instance creation

Use the same authenticated endpoint for these commands. A receipt lookup never
restarts the operation. Keep the same filters when following an audit cursor.

| Command | Service API | Inputs |
| --- | --- | --- |
| `overview` | GET `/api/admin/overview` | None |
| `inventory` | GET `/api/admin/inventory` | Administrator |
| `audit` | GET `/api/audit` | Optional `--cursor`, `--limit`, `--euid`, `--changed-by`, `--operation-type` |
| `backup-receipt` | GET `/api/admin/backups/receipts/{receipt_id}` | Administrator, `--receipt-id` |
| `templates` | GET `/api/templates` | Optional `--category` |
| `template-seed` | GET `/api/templates/seed` | Administrator, optional `--seed-euid` |
| `creation-template` | GET `/api/create/{template_euid}` | Administrator, `--euid` |
| `instantiate` | POST `/api/create/{template_euid}` | Administrator, `--euid`, `--request`, `--apply` |
