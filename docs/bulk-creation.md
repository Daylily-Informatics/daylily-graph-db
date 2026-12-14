# Native batch creation

Use `InstanceFactory.create_batch` for explicit objects and links that
should succeed or fail together. It uses the caller's active PostgreSQL
transaction and the same template, issuer, actor and tenant rules as
`create_instance(..., create_children=False)` and `link_instances`.
No child layouts are expanded. Each link points into the supplied
object list using zero-based positions.

```python
from daylily_tapdb.factory import BatchInstance, BatchLink, InstanceFactory


def create_pair(session, factory: InstanceFactory, template_code: str, tenant_id):
    objects, links = factory.create_batch(
        session,
        [
            BatchInstance(template_code, "Original", tenant_id=tenant_id),
            BatchInstance(template_code, "Copy", {"reviewed": False}, tenant_id),
        ],
        [BatchLink(0, 1, "derived_from")],
    )
    return [obj.euid for obj in objects], links[0].euid
```

Supply an authorized, seeded template and an attributed runtime session
inside `connection.session_scope(commit=True)`. IDs come from the native
allocator and are provisional until the outer transaction commits.
The returned object and lineage lists preserve their respective input order.
Use the dedicated external reference, singleton and natural identity claim
APIs for those operations. A batch has no implicit idempotency key.

```mermaid
flowchart LR
  S[Active transaction] --> B[Savepoint]
  B --> N[Resolve scoped templates and add objects]
  N --> F[Flush objects and obtain IDs]
  F --> L[Add and flush requested links]
  L --> O[Release savepoint]
  O --> C[Caller commits or rolls back]
  N -- Error --> R[Roll back batch]
  F -- Error --> R
  L -- Error --> R
```

Template reuse ends when the call returns or raises. A different
transaction, tenant, owner, domain or template gets a separate lookup.
Objects and links still pass through native ORM writes and database
triggers, including revisions and audit. A nonempty batch requires one
object flush, plus one lineage flush when requested. A flush may issue
multiple SQL statements.

SQLAlchemy flushes unrelated pending work before entering the savepoint.
A batch failure rolls back its objects, links and transactional audit
entries. Earlier caller work remains subject to the outer transaction.
Allocated sequence values may be consumed even after rollback. Keep
batches small enough for the caller to hold both lists in memory and
choose transaction boundaries explicitly. For a reproducible comparison
see the [benchmark kit](../tools/db_loadtest/SETUP.md#compare-growth-writers).
