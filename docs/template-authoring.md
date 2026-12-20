# TAPDB Template Authoring

TapDB templates define the reusable object model. Instances are concrete rows
created from templates, and lineage is where authoritative relationships live.

The practical rule is simple:

- templates describe what may exist
- instances describe what does exist
- lineage describes how objects are related

## Pack Ownership

TapDB ships only a minimal built-in operational core pack. Domain or product
templates live outside this repository and are seeded explicitly.

Reserved domains also require explicit [governance authorization](governance-authorization.md)
from the canonical config or direct SDK caller. Template seed/import evaluates
the existing Meridian policy before using the database session; prefix ownership
alone does not authorize a reserved domain.

Current built-in core templates are exactly:

- `actor/user/system/1.0`
- `set/generic/generic/1.0`
- `governance/validator/definition/1.0`
- `governance/terminology/set/1.0`
- `governance/relationship/constraint/1.0`
- `governance/position/scheme/1.0`
- `evidence/repair/record/1.0`
- `evidence/repair/scope_assignment/1.0`
- `integration/source/postgresql/1.0`
- `integration/source/sqlite/1.0`
- `integration/source/mongodb/1.0`
- `integration/source/csv/1.0`
- `integration/source/tsv/1.0`
- `integration/source/json/1.0`
- `integration/source/html/1.0`
- `integration/import/record/1.0`
- `integration/import/receipt/1.0`
- `message/webhook/event/1.0`
- `reference/external_identifier/tapdb_object/2.0` for existing references to historical Meridian 1.0.1 targets
- `reference/external_identifier/tapdb_object/3.0` for declared Meridian 2.0.0 targets
- `reference/external_identifier/opaque/1.0`
- `reference/annotation/generic/1.0`
- `governance/correction_receipt/generic/1.0`
- `query/saved/generic/1.0`
- `view/dag/generic/1.0`

There is no passive inheritance of generic client-usable prefixes from TapDB
core.

For each configured owner scope, an authenticated database operator seeds the
exact definitions shipped in TapDB's installed core directory. The
persisted template rows use that configured owner so the owner's NOBYPASSRLS
runtime can create same-owner System User, external-reference, message, and
lineage objects. This is a bounded core operation, not a client prefix claim:
reserved-prefix delegation requires an exact installed source coordinate and
exact bundled content. A client pack cannot gain `SYS`, `XRF`, `MSG`, `GVR`,
`GSE`, `TPX`, `EDG`, or `ADT` merely by copying a path or template shape.

`actor/user/system/1.0` exists for the optional bundled GUI/auth subsystem. It
is not a universal business-domain primitive; future extraction of that
optional subsystem is tracked by issue #12. A cross-service relationship uses
a separate typed reference plus lineage. Use the target owner's declaration
to choose the reference contract. The [2.0 definition](../daylily_tapdb/core_config/system/external_reference.json)
omits `target_euid_spec_version`. The [3.0 definition](../daylily_tapdb/core_config/system/external_reference_base23.json)
requires `target_euid_spec_version` equal to `2.0.0`. The issuing profile of
the local reference itself is an independent choice. Never reuse System User
as an external-reference surrogate.

## Creating instances

Pass the exact template code or EUID. As of TapDB 19.1.0, the database
accepts a new instance only from the highest recorded version within the
template's domain, issuing application, tenant scope, category, type and
subtype. The same rule applies to built-in and application definitions.
Versions use dot-separated numeric components. For example, `1.10` follows
`1.9`. A nonnumeric version or a tie for the numeric maximum makes the
family ineligible for new instances until the owner resolves it.

| Recorded versions | Requested version | Result |
| --- | --- | --- |
| Active 1.9 and 1.10 | 1.9 | Superseded. No implicit substitution. |
| Active 1.9 and 1.10 | 1.10 | Continue with ordinary permissions and validation. |
| Active 1.9 and retired 1.10 | Either | Both are closed for creation. Publish a higher active version. |

The insert trigger enforces this rule before allocating the instance EUID.
It applies to batches, nested layouts, new claims and new singletons. Update
callers and child template codes when adopting a new definition. Reading
existing rows and replaying an already satisfied identity claim keep their
original template UID. An upgrade never converts existing instances.

## JSON Pack Shape

Version ordering governs eligibility for new instances. It conveys no
compatibility guarantee or additional authority. Readers use each record's
exact definition, including when following historical external references.

Loaded semantic definitions are immutable, including defaults, properties,
validation schemas, names and prefix bindings. Give changed definitions a new
template identity. Additive seeding (`overwrite=False`) preserves existing rows.
`overwrite=True` now rejects changed semantic fields instead of rewriting them;
it never reactivates deleted or retired definitions. Explicit lifecycle or
migration bookkeeping must remain separate from semantic definitions and retain
its audit/receipt evidence. Zero bound instances does not authorize an overwrite.

Schema and allocator migration does not convert application objects. Historical
templates, bound instances, deleted records and lineage retain their identities
and definitions. Application-owned conversion must select exact records and
preserve applicable allocator floors; it is not implied by an upgrade.

For issue #111, the declared TapDB-object definition now has a distinct version
coordinate in the core JSON pack. Historical `1.0` rows are neither overwritten
nor relabeled. Native XRF APIs use the newly declared identity and do not
reinterpret historical payloads. Services already storing references under an
earlier declared identity must plan any object conversion explicitly before
adopting a new pack; no generic compatibility reader is installed.

Template packs are JSON documents with a top-level `templates` array.

Minimal shape:

```json
{
  "templates": [
    {
      "name": "Sample",
      "polymorphic_discriminator": "generic_template",
      "category": "content",
      "type": "specimen",
      "subtype": "sample",
      "version": "1.0",
      "instance_prefix": "SMP",
      "bstatus": "active",
      "is_singleton": false,
      "json_addl": {
        "description": "Client-owned sample template",
        "properties": {
          "display_name": ""
        },
        "action_imports": {},
        "instantiation_layouts": []
      }
    }
  ]
}
```

The loader validates:

- required string fields
- JSON schema shape
- template code uniqueness
- cross-references in action imports and instantiation layouts
- governance-backed prefix ownership

## Template Codes

Template taxonomy remains:

```text
category/type/subtype/version/
```

Examples:

- `actor/user/system/1.0/`
- `message/webhook/event/1.0/`
- `reference/external_identifier/tapdb_object/2.0/`
- `reference/external_identifier/tapdb_object/3.0/`
- `container/plate/96well-generic/1.0/`
- `container/tube/1.5ml-eppi/1.0/`

In TapDB, `category` is the top-level object taxonomy bucket. Domain is
separate and required.
The effective template identity is:

```text
(domain_code, issuer_app_code, category, type, subtype, version)
```

There is no supported lookup path that resolves `category/type/subtype/version`
without both domain and the owner-scoping `issuer_app_code`.

### What changes between tube versions?

For one owner and domain, `container/tube/5ml/1.0/`, `container/tube/5ml/1.1/`
and `container/tube/5ml/2.0/` identify three separate definitions. For example,
an author *could* add an optional cap color in 1.1 and require a different
volume representation in 2.0. The labels alone guarantee neither change.
Compare the actual schemas, defaults and validators and document compatibility
in the owning pack. Select the highest version for new instances. Existing tubes
remain bound to their original templates. A new definition neither upgrades
those tubes nor changes their EUIDs.

## Repository-Owned Packs

`tapdb templates` manages deterministic, source-control-ready template packs.
These are not database backups and are not produced by `tapdb backup`. Use an
explicit absolute `.json` path whose parent directory already exists:

```bash
tapdb --config /abs/path/to/tapdb-config.yaml templates export \
  --repository-pack /abs/path/to/repository-template-pack.json
tapdb --config /abs/path/to/tapdb-config.yaml templates inventory \
  --repository-pack /abs/path/to/repository-template-pack.json
tapdb --config /abs/path/to/tapdb-config.yaml templates import \
  --repository-pack /abs/path/to/repository-template-pack.json --dry-run
tapdb --config /abs/path/to/tapdb-config.yaml templates import \
  --repository-pack /abs/path/to/repository-template-pack.json --apply
```

Export writes the canonical identity-free pack and an adjacent
`repository-template-pack.receipt.json` provenance receipt atomically. It
refuses to overwrite either file and makes the completed receipt read-only
(`0444`). The pack excludes database EUIDs, row timestamps, secrets, and
sequence state. The receipt records the pack basename, content checksum, domain
and owner claims, registry evidence, actor, source row EUIDs, and timestamps.
Commit or move the pack and receipt together without renaming either file:
basename storage makes the pair portable across checkout paths, while import
and inventory verify the basename, checksum, domain, and owner before using it.

Import is validation-only by default; the explicit `--dry-run` spelling is
equivalent and is suitable for operator runbooks. It persists missing templates
only with `--apply`. Inventory is read-only and reports the explicit pack
against the configured database; neither command searches for an alternate
pack.

Authenticated administrators can also choose **Download Canonical Pack** on
the Templates page. That response streams the same canonical, identity-free
JSON bytes as an `application/json` attachment; an optional exact stored
template EUID narrows the pack. Download creates no server-side file and no
provenance receipt. Use the explicit-path server-side export above when the
pack and its immutable receipt are required as a repository backup artifact.

## `instance_prefix`

`instance_prefix` is the prefix used when a template mints instance EUIDs.

Rules:

- It must be an approved Meridian prefix.
- It must be registered for the active domain.
- Its registered owner must match the calling repo name.
- The eight TapDB operational prefixes listed above are reserved and may appear
  only in the operator-authenticated exact bundled core inventory.
- It is independent of template taxonomy. For example, a
  `container/plate/96well-generic/1.0/` template may mint `PAT` instance EUIDs.

There is no placeholder `GX` rewrite behavior and no client-scoped prefix
derivation during seeding.

## Seeding And Validation

Seeding is a loader operation, not ad hoc ORM mutation.

The hard-cut flow is:

1. load template JSON packs
2. validate structure and references
3. require explicit `domain_code`
4. require explicit `owner_repo_name`
5. validate domain and prefix ownership against the shared registries
6. seed TapDB operational templates first
7. seed client/domain packs second

The loader rejects:

- invalid JSON
- missing required fields
- duplicate template keys within the same domain-and-owner-scoped identity
- invalid `action_imports` / `instantiation_layouts`
- unregistered domains
- unregistered prefixes
- prefixes claimed by another repo
- domainless template operations

## Mutation Guard

Templates are protected from direct ORM writes by a session-level guard.

Client code cannot freely insert, update, or delete template rows unless the
execution context explicitly opts into template mutation. The normal path is to
use the JSON loader and seeding flow.

Relevant pieces:

- `TemplateMutationGuardError`
- `allow_template_mutations()`
- the `Session.before_flush` hook on `generic_template`

## Action Imports

Templates may import actions through `json_addl.action_imports`.

Example:

```json
{
  "action_imports": {
    "create_note": "action/core/create-note/1.0"
  }
}
```

At runtime, `materialize_actions()` resolves each imported action template in
the active domain and expands it into an action group named
`{type}_actions`.

## Instantiation Layouts

Instantiation layouts define child object creation from a parent template.

They are validated as structured layout data and may reference child templates
as either strings or small objects with a `template_code` field.

Example:

```json
{
  "instantiation_layouts": [
    {
      "relationship_type": "contains",
      "child_templates": [
        "workflow_step/queue/available/1.0"
      ]
    }
  ]
}
```

The factory uses these layouts to create child instances and lineage rows.
Those lineage rows are authoritative. The JSON layout is only the authoring
input.

## Lineage Is Authoritative

- copied JSON references are lookup metadata
- `generic_instance_lineage` rows are the source of truth for relationships
- traversal helpers read lineage, not template JSON

See [`daylily_tapdb/lineage.py`](../daylily_tapdb/lineage.py) and
[`daylily_tapdb/factory/instance.py`](../daylily_tapdb/factory/instance.py).

```mermaid
flowchart LR
    PACK["JSON template pack"]
    VALIDATE["validate_template_configs()"]
    SEED["seed_templates()"]
    TEMPLATE["generic_template rows"]
    FACTORY["InstanceFactory"]
    INSTANCE["generic_instance rows"]
    LINEAGE["generic_instance_lineage rows"]

    PACK --> VALIDATE --> SEED --> TEMPLATE --> FACTORY --> INSTANCE
    FACTORY --> LINEAGE
```

## Practical Authoring Rules

- Keep the built-in core pack minimal and operational.
- Put domain/business templates in repo-owned packs outside TapDB core.
- Use `template_code` strings for declarative references.
- Register prefixes by domain before seeding.
- Pass domain explicitly in every template lookup and seeding operation.
- Treat lineage as the authoritative relationship graph.
