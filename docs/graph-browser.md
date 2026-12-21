# Explore a loaded TapDB graph

TapDB 20 includes a read-only lineage browser. Open Graph Explorer,
load a graph and choose **Explore loaded lineage**. Use **Back to Graph
Explorer** for administration, querying, JSON download or Mermaid export.
The browser sees the complete **loaded** snapshot, independently of display
filters in the classic explorer. Nothing in this view grants access to another
record or requests another page.

Use this view to inspect the links the owner returned. A visible path
through shared storage or a shared run can have several interpretations.
To establish contribution, request the owner's [semantic explanation](semantic-queries.md)
and inspect its supporting evidence and coverage.

## From an owner response to a selected record

```mermaid
flowchart LR
    A[Authorized DAG response] --> B[In-memory model]
    B --> C[Visible objects and lineage]
    C --> D[Cytoscape or SVG]
    C --> E[Record list and inspector]
    E --> F[Explicit Open]
    F --> G[Owner application]
```

| Intent | What happens |
| --- | --- |
| Load Graph | The management page calls its existing graph API once with start, depth and node and edge limits. A standalone host supplies a previously authorized DAG v2 response or the existing federation v1 projection. |
| Select, find, hide, group, trace, replay or change layout | The browser uses only loaded objects and edges. The record list pages in memory. A collapsed group is a display aid, never a lineage record. |
| Inspect a reference | Inspect the authorized foreign identifier and issuer alongside the local reference and owner. A display link has no lineage identity of its own. Unavailable fields stay unavailable. |
| Request full details | In the classic explorer choose **Load full details**. This calls the existing DAG v2 object API once. A denial leaves the snapshot labeled as such. Responses for an earlier selection are discarded. |
| Open a record | The management page navigates to the local record. An embedded host may provide its own explicitly authorized navigation callback. |
| Edit or export | Return to the original explorer. Existing grants, revision checks and audit behavior still govern edits. Exporting a snapshot does not persist a saved view. |

See the [host contract](graph-host-contract.md) for the supported API behind
each operation and the separate proposals for future owner capabilities.
No new API, grant, database configuration, schema or migration is required
for the browser.

## Use the wheel in another application

Install `daylily-tapdb==20.0.0` or the appropriate extras. The package
includes the following static resources. At asset build time, copy them
into the application's own static asset directory, keeping their versions
together. The read-only browser has no dependency on the admin application.

```python
from importlib.resources import files
from pathlib import Path


def copy_graph_assets(destination: Path) -> None:
    assets = files("daylily_tapdb").joinpath("gui", "static")
    destination.mkdir(parents=True, exist_ok=True)
    for name in (
        "tapdb-graph-model.js",
        "tapdb-graph-renderers.js",
        "tapdb-graph-browser.js",
        "tapdb-graph-browser.css",
    ):
        kind = name.rsplit(".", 1)[1]
        (destination / name).write_bytes(assets.joinpath(kind, name).read_bytes())
```

Load the stylesheet and the three classic scripts in the order shown.
For the default drawing engine, load Cytoscape.js 3.28.1, Dagre 0.8.5 and
cytoscape-dagre 2.5.0 first, as in the shipped explorer. Supply them locally
for offline use. SVG requires none of those three dependencies. Mount into
a visible, sized HTML element after processing the owner's response.
The following function accepts the actual response and element from the host.

```javascript
function displayLineage(container, snapshot, style) {
    const options = {};
    if (style === "themed") {
        options.theme = {
            accent: "#7f2768", foreground: "#202944", background: "#ffffff"
        };
        options.host = {edge_color: "owner", layout: "service"};
        options.edgeStyle = edge => ({width: edge.cross ? 3 : 2});
    } else if (style === "svg") {
        options.renderer = TapDBGraphRenderers.svg;
    } else if (style !== "default") {
        throw new Error("Choose default, themed or svg");
    }
    return TapDBGraphBrowser.mount(container, snapshot, options);
}
```

Keep the returned controller for the life of that snapshot. Call
`controller.destroy()` before logout or a caller, tenant, permission, owner
or snapshot change. Mounting in the same container disposes the previous
instance. Do not persist records in a browser cache. Do not construct
endpoints from labels. A combined search result that omits intervening
objects is not a drawable DAG response.

## Navigation and evidence

* Set `root` to the exact loaded node ID to anchor display depth. Use the
  returned global ID for federation, including the owning service. Up and
  Down operate on visible paths. They do not request more rows.
* Use **Parents** and **Children** or hold P or C while double-clicking.
  Hold N and select a node for the immediate neighborhood. Escape cancels a
  trace or playback. Use Tab and Enter on the record list or tap the buttons.
  Reduced motion shows trace levels together. Filtering and stopped branches
  constrain the walk. Every shortest path into a shared child is retained.
* Arrows point from parent to child in new views. Reversing the arrowheads
  changes presentation only. Color by relationship or owner. Dashed lines
  identify cross-service links. Select an individual edge for its owner,
  endpoints and available revision. Inspect warnings for omitted branches.
  A global limit need not identify any one affected node.
* A timeline places older records to the left and groups simultaneous
  events. **Step**, **Back**, **Play** and the slider use supplied creation
  and assertion times. **Current** restores the present snapshot. The
  **Current only** list exposes undated facts outside replay. This is a
  view of available evidence, not a reconstruction of deleted history,
  physical moves or historical authorizations. Geometry supplied by a host
  is a display choice. No location history is inferred.
* Set `organization`, `host` or `saved` to declarative presentation fields.
  Local controls take precedence until reset. Supported fields include
  `layout`, `labels`, `arrow_direction` and `edge_color`. Pass a saved
  presentation with its original direction. Unknown options are reported
  without rewriting the definition.

## Customize the presentation

Use `onSelect(item)` for local presentation and `onOpen(item)` only for
explicit owner navigation. Keep callbacks scoped to the same authorized
snapshot. The default inspector renders plain text. A custom
`inspector(panel, item, model)` must also treat all fields as untrusted data.
The host can provide `toolbar(element, controller)`, `legend(element, frame)`,
`onKey(event, controller)`, `nodeLabel(node, text)`, and `edgeStyle(edge)`.
For preset geometry pass `host: {layout: "preset"}` and a
`positions(node)` function returning numeric x and y for each loaded node.
A missing position is an error. Supply `intervalMs` to change the time in
milliseconds between event groups.

A renderer is a factory receiving a canvas container and options with
`model`, `timeline`, `theme`, `onSelect`, `onTrace` and `onNeighborhood`.
Return `update(frame)`, `select(id)`, `focus(id)`, `pulse(nodes, edges)`
and `destroy()`. Optional `fit()` and `zoom(factor)` expose viewport controls.
A frame contains visible nodes and edges, settings, selection, warning
markers and root. SVG is an independent implementation of this interface.
It uses a layered arrangement for hierarchy. Coordinates can differ from Dagre.
The controller exposes `select(id)`, `trace(id, direction)`, `neighborhood(id)`,
`step(index)`, `pause()`, `now()`, `reset()` and `destroy()`.

## Migrating from earlier examples

Remove eager per-selection lookups, implicit double-click navigation and
client-inferred edges. Use the existing exact lookup only on explicit intent.
Preserve typed external references, lineage identities and diagnostic stops,
including a conflict on different owner projections. Do not infer mutation
rights from a browser admin flag. Existing table, JSON, Mermaid, saved-query
and administrative controls remain in place. If withdrawing the viewer,
unmount the component or restore the previous matching package and assets.
No database rollback is involved.

## Offline development

The source distribution on GitHub contains the model tests, federation
characterization cases and two explicit Playwright tools. The latter take
`--assets` pointing to a local directory with the pinned
`cytoscape.min.js`, `dagre.min.js` and `cytoscape-dagre.js` files.
`exercise.py` uses intercepted responses and accepts `--static` for
installed wheel resources. `compare.py` measures the classic renderer,
default, themed and SVG views with identical fixture graphs. It records
the environment, fixture sizes, browser timings and attempted requests.
These measurements cannot establish database latency or throughput.
