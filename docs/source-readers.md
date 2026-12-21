# How do external records reach a TapDB mapping?

An authorized host gives a reader one approved source. The reader emits records with typed keys. A mapping selects the fields it owns and describes relationships to resolve in this import. [Ingestion](ingestion.md) covers `IngestionService.configure`, `preview`, `apply`, `receipt` and the shared `daylily_tapdb.web.ingestion.ingestion_router` API. The reader performs no TapDB writes.

~~~mermaid
flowchart LR
    A[Adapter properties] --> R[Reader]
    H[Host registry] -->|Approved profile| R
    R -->|Typed source record| M[Named mappings]
    M --> C[Product properties]
    M --> P[Price properties]
    P -->|Parent by mapping and key| C
~~~

## Which settings belong in the adapter?

Supply complete nested values in `json_addl.properties`. The host owns file access, credentials, query text, private bind values, database grants and source authorization. Scope the registry to the caller. A reference or a registered connection name grants no rights on its own. Use `source_schema(source_type)` from `daylily_tapdb.ingestion.contracts` for each source template's properties schema.

This example assumes both target templates have been registered in the writer's domain. The two mappings use the same source record.

~~~json
{
  "properties": {
    "source_type": "json",
    "connection_key": "supplier_catalog",
    "read": {
      "items": "$.products[*]",
      "record_key": ["supplier", "sku"],
      "source_revision": "revision"
    },
    "mappings": [
      {
        "name": "product",
        "template_code": "catalog/product/item/1.0",
        "on_change": "update_with_history",
        "fields": {
          "sku": {"from": "sku", "cast": "string"},
          "price": {"from": "price.amount", "cast": "decimal", "unit": "USD"},
          "options": {"from": "options", "cast": "json", "nullable": true, "missing": "null"}
        }
      },
      {
        "name": "price",
        "template_code": "catalog/product/price/1.0",
        "on_change": "append_observation",
        "fields": {
          "amount": {"from": "price.amount", "cast": "decimal", "unit": "USD"}
        },
        "relationships": [
          {
            "relationship_type": "has_price",
            "direction": "parent",
            "target_mapping": "product",
            "target_key": ["supplier", "sku"]
          }
        ]
      }
    ]
  }
}
~~~

For a change from USD 12 to USD 15, the first mapping requests a product update with history. The second requests a linked price observation. The target role `parent` puts the product above the observation. The source key and target key must have the same number of components. A target names a mapping in this import. Persist actual relationships through native lineage.

## How does a host register a source?

~~~python
from daylily_tapdb.ingestion.contracts import SourceSpec
from daylily_tapdb.ingestion.mapping import map_record
from daylily_tapdb.ingestion.readers import FileProfile, SourceRegistry, read_records

def project_catalog(json_addl, open_authorized_catalog):
    source = SourceSpec.from_json_addl(json_addl)
    profiles = SourceRegistry({
        "supplier_catalog": FileProfile("json", open_authorized_catalog)
    })
    return [
        map_record(record, mapping)
        for record in read_records(source, profiles)
        for mapping in source.mappings
    ]
~~~

The callback opens a context-managed binary stream for one approved file or page. Use `FileProfile.local(source_type, absolute_path)` for a local file. A host can supply an authenticated page stream. HTML parsing never follows a URL or runs scripts. Finish reading and mapping before opening the local write transaction. An interrupted read invalidates the unfinished import.

### Which read settings does each type accept?

Include `record_key` on every read. Optional `source_revision` and `continuation` are field paths. The reader emits their values as text plus the UTC observation time. A continuation describes the source's own position. A later query must bind a position explicitly if the host supports resumption.

| Source type | Other read settings | Host profile |
| --- | --- | --- |
| `postgresql` | Named `selector` and scalar `parameters` | `PostgreSQLProfile(connect, queries)` takes a fresh psycopg2 connection factory and uses a read-only transaction. |
| `sqlite` | Named `selector` and scalar `parameters` | `SQLiteProfile(absolute_path, queries)` opens an existing database in read-only mode. |
| `mongodb` | Named `selector` and scalar `parameters` | `MongoDBProfile(database, queries)` takes a host-managed read-only PyMongo database. |
| `csv` | `"delimiter": ","` and the explicit dialect below | `FileProfile("csv", open_binary)` |
| `tsv` | `"delimiter": "\t"` and the explicit dialect below | `FileProfile("tsv", open_binary)` |
| `json` | `items` selects one object, such as `$`, or an array, such as `$.products[*]`. | `FileProfile("json", open_binary)` |
| `html` | `encoding`, CSS `rows` and named `columns` | `FileProfile("html", open_binary)` |

Use the `ingestion` extra for MongoDB and HTML. All host profile classes below are exported by `daylily_tapdb.ingestion.readers`.

**Databases.** Bind only approved inputs. The stored read can supply `{"selector":"items","parameters":{"kind":"box"},"record_key":["sku"]}`. The host can register the following queries for independent profiles. The SQL parameters use the corresponding driver syntax. The private region restriction never comes from the adapter.

~~~python
from daylily_tapdb.ingestion.readers import SQLQuery, MongoQuery

postgres_queries = {"items": SQLQuery(
    "SELECT sku, amount FROM products WHERE region = %(region)s AND kind = %(kind)s",
    parameters=frozenset({"kind"}), fixed={"region": authorized_region},
)}
sqlite_queries = {"items": SQLQuery(
    "SELECT sku, amount FROM products WHERE region = :region AND kind = :kind",
    parameters=frozenset({"kind"}), fixed={"region": authorized_region},
)}
mongo_queries = {"items": MongoQuery(
    "products", base_filter={"region": authorized_region},
    equality={"kind": "kind"}, projection={"sku": 1, "amount": 1},
)}
~~~

MongoDB combines host scope and declared equality predicates. Set `object_ids` to a frozenset of parameter names requiring ObjectId conversion. Returned native ObjectId keys remain distinct from text with the same spelling.

**Delimited files.** The first row names each column exactly once. Specify `encoding`, `quotechar`, `doublequote` and `escapechar` for each dialect, for example `{"encoding":"utf-8","quotechar":"\"","doublequote":true,"escapechar":null,"delimiter":",","record_key":["sku"]}`. Mismatched row widths fail.

**HTML.** The read `{"encoding":"utf-8","rows":"table tbody tr","columns":{"sku":{"selector":":scope","attribute":"data-sku"},"amount":{"selector":"td.price"}},"record_key":["sku"]}` selects one record per table row. Use an element selector for cards or lists. Each column requires a single matching element. An explicit attribute selects its scalar value. Otherwise the reader takes the element's text.

## Which values retain their identity?

Keys encode ordered native types and values. Distinct sources with identical key text stay separate through source scope. Row order, query text, mapping revisions and transport details do not participate in the record key. Empty, missing, null and duplicate keys fail. Field paths support dotted names, zero-based indexes and bracket-quoted literal keys such as `["part.id"]`.

- Casts include `string`, `integer`, `boolean`, `decimal`, `float`, `date`, `datetime` and `json`. Decimal results are strings to preserve decimal precision. Datetimes require an offset. Boolean text uses lowercase `true` or `false`.
- A null needs `nullable: true`. Missing paths fail unless the mapping also declares `missing: "null"`. Use `null_values` for explicit string markers such as an empty CSV cell. Incompatible container shapes fail.
- `unit` records a label alongside the field. Supply data in the declared unit. The reader performs no conversion. The JSON cast retains nested objects and arrays when their values are representable.

## When is rclone suitable?

For a single host-configured remote file, pass `RcloneFile(executable, config, remote, key).open_binary` to a file profile. Both paths must be absolute. Use a named read-only remote and one relative file key. [rclone cat](https://rclone.org/commands/rclone_cat/) can concatenate a directory, so the transport supplies one literal name via [raw file filtering](https://rclone.org/filtering/#files-from-raw-read-list-of-source-file-names-without-any-processing) with traversal disabled. The process receives no adapter-supplied command arguments. A failed transfer raises an error before parsing. A missing file can yield empty input, which fails the selected file format.

The transport buffers the file in memory. JSON and HTML also build complete documents. The record reader keeps a set of keys for duplicate detection. Use host-defined bounded queries or files when source size requires partitioning.
